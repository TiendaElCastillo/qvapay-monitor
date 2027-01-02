import importlib.util
import unittest
from datetime import datetime
from decimal import Decimal
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location("monitor", "monitor.py")
monitor = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(monitor)


def sample_offer(amount="5", receive="5600", available="5", coin="BANK_CUP", **user_fields):
    user = {
        "username": "seller_demo",
        "kyc": True,
        "phone_verified": True,
        "telegram_verified": True,
        "rating_avg": 4.9,
        "rating_count": 12,
        "_count": {"P2P": 12, "P2P_Peer": 10},
    }
    user.update(user_fields)
    return {
        "uuid": "offer-demo",
        "type": "sell",
        "coin": coin,
        "amount": amount,
        "receive": receive,
        "available_amount": available,
        "offer_kind": "fixed",
        "status": "open",
        "User": user,
    }


class MonitorTests(unittest.TestCase):
    def test_normalize_uses_cup_per_qusd_ratio_and_public_seller_signals(self):
        item = monitor.normalize(sample_offer())
        self.assertEqual(item["price"], Decimal("1120"))
        self.assertEqual(item["amount"], Decimal("5"))
        self.assertEqual(item["available"], Decimal("5"))
        self.assertEqual(item["completed_trades"], Decimal("22"))
        self.assertEqual(monitor.seller_assessment(item)[0], "BUENAS SEÑALES PÚBLICAS")


    def test_normalize_reads_etecsa_mobile_balance_rate(self):
        item = monitor.normalize(
            sample_offer(amount="1.17", receive="270", available="1.17", coin="ETECSA"),
            expected_coin="ETECSA",
        )
        self.assertEqual(item["coin"], "ETECSA")
        self.assertEqual(item["price"], Decimal("270") / Decimal("1.17"))
        self.assertEqual(item["available"], Decimal("1.17"))

    def test_etecsa_break_even_filter_uses_provider_rate_and_withdrawal_fee(self):
        limit = monitor.ETECSA_PRICE_LIMIT
        at_limit = monitor.normalize(sample_offer(
            amount="100", receive=str(limit * Decimal("100")),
            available="100", coin="ETECSA"
        ), expected_coin="ETECSA")
        above_limit = monitor.normalize(sample_offer(
            amount="100", receive=str(limit * Decimal("100") + Decimal("0.01")),
            available="100", coin="ETECSA"
        ), expected_coin="ETECSA")
        self.assertTrue(monitor.meets_buy_filter(at_limit, limit, Decimal("5")))
        self.assertFalse(monitor.meets_buy_filter(above_limit, limit, Decimal("5")))

    def test_cross_market_comparison_uses_supplier_implied_cup_to_mobile_rate(self):
        cup = monitor.normalize(sample_offer(
            amount="100", receive="110000", available="100"
        ))
        mobile = monitor.normalize(sample_offer(
            amount="100", receive="23000", available="100", coin="ETECSA"
        ), expected_coin="ETECSA")
        for offer in (cup, mobile):
            offer["kind"] = "flexible"
            offer["order_min"] = Decimal("1")
            offer["order_max"] = Decimal("100")
        cup_estimate = monitor.estimate_wallet_purchase(
            [cup], direct_rate=monitor.DIRECT_USDT_CUP_RATE
        )
        mobile_estimate = monitor.estimate_wallet_purchase(
            [mobile], direct_rate=monitor.DIRECT_USDT_ETECSA_RATE,
            currency="saldo ETECSA"
        )
        lines = monitor.cross_market_comparison_lines(cup_estimate, mobile_estimate)
        self.assertTrue(any("MEJOR FORMA DE PAGAR QUSD: saldo móvil ETECSA" in line for line in lines))

    def test_email_places_etecsa_market_summary_below_cup_summary(self):
        cup = monitor.normalize(sample_offer(
            amount="100", receive="110000", available="100"
        ))
        mobile = monitor.normalize(sample_offer(
            amount="100", receive="23000", available="100", coin="ETECSA"
        ), expected_coin="ETECSA")
        for offer in (cup, mobile):
            offer["kind"] = "flexible"
            offer["order_min"] = Decimal("1")
            offer["order_max"] = Decimal("100")
        cup_stats = monitor.market_statistics([cup])
        mobile_stats = monitor.market_statistics(
            [mobile], bucket_step=Decimal("10"), rounding_step=Decimal("5")
        )
        _, plain, html_body = monitor.build_message(
            [], cup_stats, [cup], include_purchase_analysis=True,
            etecsa_stats=mobile_stats, etecsa_offers=[mobile], etecsa_alerts=[]
        )
        self.assertLess(
            plain.index("COSTE PARA RECIBIR USDT EN TU WALLET"),
            plain.index("RESUMEN DEL MERCADO QUSD / SALDO MÓVIL ETECSA")
        )
        self.assertIn("USDT netos estimados en tu wallet: 98,80 USDT", plain)
        self.assertIn("Compra directa del proveedor", plain)
        self.assertIn("COMPARACIÓN GENERAL: PAGAR EN CUP O CON SALDO MÓVIL", plain)
        self.assertIn("Resumen del mercado QUSD pagando con saldo móvil ETECSA", html_body)

    def test_alert_requires_at_least_five_qusd(self):
        item = monitor.normalize(sample_offer(available="4.99"))
        self.assertFalse(monitor.meets_buy_filter(item))
        item = monitor.normalize(sample_offer(available="5"))
        self.assertTrue(monitor.meets_buy_filter(item))

    def test_alert_requires_price_at_or_below_limit(self):
        item = monitor.normalize(sample_offer(receive="5625"))
        self.assertTrue(monitor.meets_buy_filter(item))
        item = monitor.normalize(sample_offer(receive="5625.01"))
        self.assertFalse(monitor.meets_buy_filter(item))

    def test_flexible_offer_with_unreachable_minimum_is_rejected(self):
        row = sample_offer(available="5")
        row["offer_kind"] = "flexible"
        row["order_min"] = "6"
        item = monitor.normalize(row)
        self.assertFalse(monitor.meets_buy_filter(item))

    def test_daily_digest_is_not_due_before_six_pm_in_havana(self):
        local_tz = monitor.ZoneInfo(monitor.DAILY_DIGEST_TIMEZONE)
        before_six = datetime(2026, 12, 4, 17, 59, tzinfo=local_tz)
        self.assertFalse(monitor.daily_digest_due({}, before_six))

    def test_daily_digest_is_due_at_six_pm_in_havana(self):
        local_tz = monitor.ZoneInfo(monitor.DAILY_DIGEST_TIMEZONE)
        at_six = datetime(2026, 12, 4, 18, 0, tzinfo=local_tz)
        self.assertTrue(monitor.daily_digest_due({}, at_six))

    def test_daily_digest_is_not_repeated_on_the_same_local_date(self):
        local_tz = monitor.ZoneInfo(monitor.DAILY_DIGEST_TIMEZONE)
        later = datetime(2026, 12, 4, 19, 0, tzinfo=local_tz)
        state = {"last_market_digest_local_date": "2026-12-04"}
        self.assertFalse(monitor.daily_digest_due(state, later))

    def test_daily_digest_becomes_due_again_the_next_local_day(self):
        local_tz = monitor.ZoneInfo(monitor.DAILY_DIGEST_TIMEZONE)
        next_day = datetime(2026, 12, 5, 18, 0, tzinfo=local_tz)
        state = {"last_market_digest_local_date": "2026-12-04"}
        self.assertTrue(monitor.daily_digest_due(state, next_day))

    def test_daily_snapshot_is_recorded_only_once_after_six_pm(self):
        local_tz = monitor.ZoneInfo(monitor.DAILY_DIGEST_TIMEZONE)
        before_six = datetime(2026, 12, 4, 17, 59, tzinfo=local_tz)
        after_six = datetime(2026, 12, 4, 18, 2, tzinfo=local_tz)
        state = {}
        stats = {"count": 2, "min": Decimal("1100"), "median": Decimal("1120"),
                 "weighted": Decimal("1115")}
        self.assertFalse(monitor.record_daily_market_snapshot(state, stats, 1, before_six))
        self.assertTrue(monitor.record_daily_market_snapshot(state, stats, 1, after_six))
        self.assertFalse(monitor.record_daily_market_snapshot(state, stats, 1, after_six))
        self.assertEqual(len(state["market_price_history"]), 1)
        self.assertEqual(state["market_price_history"][0]["date"], "2026-12-04")

    def test_price_trend_waits_five_days_and_compares_last_report_anchor(self):
        state = {"market_price_history": [
            {"date": "2026-12-04", "count": 10, "min": "1100", "median": "1120", "weighted": "1125"},
            {"date": "2026-12-05", "count": 10, "min": "1110", "median": "1130", "weighted": "1135"},
            {"date": "2026-12-06", "count": 10, "min": "1120", "median": "1140", "weighted": "1145"},
            {"date": "2026-12-07", "count": 10, "min": "1130", "median": "1150", "weighted": "1155"},
            {"date": "2026-12-08", "count": 10, "min": "1140", "median": "1160", "weighted": "1165"},
        ]}
        self.assertIsNone(monitor.due_price_trend_period(state))
        state["market_price_history"].append(
            {"date": "2026-12-09", "count": 10, "min": "1150", "median": "1170", "weighted": "1175"}
        )
        baseline, latest = monitor.due_price_trend_period(state)
        self.assertEqual(baseline["date"], "2026-12-04")
        self.assertEqual(latest["date"], "2026-12-09")

        state["last_market_trend_report_local_date"] = "2026-12-09"
        state["market_price_history"].append(
            {"date": "2026-12-14", "count": 10, "min": "1160", "median": "1180", "weighted": "1185"}
        )
        baseline, latest = monitor.due_price_trend_period(state)
        self.assertEqual(baseline["date"], "2026-12-09")
        self.assertEqual(latest["date"], "2026-12-14")

    def test_price_change_reports_increase_decrease_and_percentage(self):
        self.assertIn("aumentó 20,00 CUP/QUSD (+1.79%)",
                      monitor.price_change_text("1120", "1140"))
        self.assertIn("disminuyó 20,00 CUP/QUSD (-1.79%)",
                      monitor.price_change_text("1120", "1100"))

    def test_price_trend_recommends_review_when_market_exceeds_limit_without_eligible_offers(self):
        baseline = {"date": "2026-12-04", "count": 12, "eligible_count": 1,
                    "min": "1120", "median": "1130", "weighted": "1130"}
        current = {"date": "2026-12-09", "count": 20, "eligible_count": 0,
                   "min": "1140", "median": "1160", "weighted": "1155"}
        subject, plain, html_body = monitor.build_price_trend_message(baseline, current)
        self.assertIn("QUSD: movimiento del precio en 5 días", subject)
        self.assertIn("aumentó 30,00 CUP/QUSD (+2.65%)", plain)
        self.assertIn("REVISAR SI CONVIENE SUBIR EL LÍMITE", plain)
        self.assertIn("REVISAR SI CONVIENE SUBIR EL LÍMITE", html_body)

    def test_price_trend_preserves_limit_when_eligible_offers_exist(self):
        baseline = {"date": "2026-12-04", "count": 12, "eligible_count": 1,
                    "min": "1120", "median": "1130", "weighted": "1130"}
        current = {"date": "2026-12-09", "count": 20, "eligible_count": 2,
                   "min": "1100", "median": "1135", "weighted": "1130"}
        _, plain, _ = monitor.build_price_trend_message(baseline, current)
        self.assertIn("MANTENER EL LÍMITE POR AHORA", plain)

    def test_market_statistics_include_all_prices_and_rounded_summary(self):
        offers = [
            monitor.normalize(sample_offer(amount="5", receive="5600", available="5")),
            monitor.normalize(sample_offer(amount="10", receive="11500", available="10")),
        ]
        stats = monitor.market_statistics(offers)
        self.assertEqual(stats["count"], 2)
        self.assertEqual(stats["min"], Decimal("1120"))
        self.assertEqual(stats["max"], Decimal("1150"))
        self.assertEqual(stats["median"], Decimal("1135"))
        self.assertEqual(stats["mean_rounded"], Decimal("1140"))

    def test_mobile_summary_has_clear_status_and_no_wide_table(self):
        offers = [
            monitor.normalize(sample_offer(amount="5", receive="5675", available="5")),
            monitor.normalize(sample_offer(amount="10", receive="11500", available="10")),
        ]
        stats = monitor.market_statistics(offers)
        subject, plain, body = monitor.build_message([], stats, offers)
        self.assertEqual(subject, "QUSD/CUP: resumen diario del mercado")
        self.assertIn("Por ahora, toca esperar", plain)
        self.assertIn("La más barata está en 1.135 CUP/QUSD", plain)
        self.assertIn("Precio central (mediana): 1.140 CUP/QUSD", plain)
        self.assertIn("Informe rápido QUSD/CUP", body)
        self.assertIn("PRECIO CENTRAL (MEDIANA)", body)
        self.assertIn("Las tres más baratas", body)
        self.assertNotIn("100 QUSD", body)

    def test_opportunity_email_shows_seller_signal_and_total_cost(self):
        offer = monitor.normalize(sample_offer())
        stats = monitor.market_statistics([offer])
        subject, plain, body = monitor.build_message([offer], stats, [offer])
        self.assertIn("oferta(s) dentro de tu límite", subject)
        self.assertIn("Buenas señales públicas", plain)
        self.assertIn("Coste aproximado para comprar toda la cantidad", plain)
        self.assertIn("Buenas señales públicas", body)


    def test_wallet_estimate_computes_net_usdt_and_compares_direct_purchase(self):
        first = monitor.normalize(sample_offer(
            amount="60", receive="70800", available="60"
        ))
        first["offer_kind"] = "flexible"
        first["kind"] = "flexible"
        first["order_min"] = Decimal("1")
        first["order_max"] = Decimal("60")

        second = monitor.normalize(sample_offer(
            amount="40", receive="48800", available="40"
        ))
        second["offer_kind"] = "flexible"
        second["kind"] = "flexible"
        second["order_min"] = Decimal("1")
        second["order_max"] = Decimal("40")

        estimate = monitor.estimate_wallet_purchase(
            [second, first], direct_rate=Decimal("1200")
        )

        self.assertTrue(estimate["complete"])
        self.assertEqual(estimate["filled"], Decimal("100"))
        self.assertEqual(estimate["p2p_fee"], Decimal("0.200"))
        self.assertEqual(estimate["net_qusd"], Decimal("99.800"))
        self.assertEqual(estimate["net_usdt"], Decimal("98.800"))
        self.assertEqual(estimate["total_cost"], Decimal("119600"))
        self.assertEqual(estimate["effective_rate"], Decimal("119600") / Decimal("98.8"))
        self.assertEqual(estimate["direct_cost"], Decimal("118560.000"))
        self.assertEqual(estimate["difference"], Decimal("1040.000"))
        lines = monitor.wallet_purchase_summary_lines(estimate)
        self.assertTrue(any("comprar USDT directamente" in line for line in lines))

    def test_golden_check_exemption_can_be_configured_as_zero_p2p_fee(self):
        offer = monitor.normalize(sample_offer(
            amount="100", receive="120000", available="100"
        ))
        offer["kind"] = "flexible"
        offer["order_min"] = Decimal("1")
        offer["order_max"] = Decimal("100")
        estimate = monitor.estimate_wallet_purchase(
            [offer], direct_rate=Decimal("1200"), p2p_fee_rate=Decimal("0")
        )
        self.assertEqual(estimate["p2p_fee"], Decimal("0"))
        self.assertEqual(estimate["net_qusd"], Decimal("100"))
        self.assertEqual(estimate["net_usdt"], Decimal("99"))

    def test_p2p_fee_rate_rejects_invalid_values(self):
        with self.assertRaises(ValueError):
            monitor.estimate_wallet_purchase([], p2p_fee_rate=Decimal("-0.01"))
        with self.assertRaises(ValueError):
            monitor.estimate_wallet_purchase([], p2p_fee_rate=Decimal("1"))

    def test_wallet_estimate_does_not_assume_fixed_offers_can_be_split(self):
        fixed = monitor.normalize(sample_offer(
            amount="50", receive="59000", available="50"
        ))
        fixed["kind"] = "fixed"
        estimate = monitor.estimate_wallet_purchase(
            [fixed], direct_rate=Decimal("1200")
        )
        self.assertFalse(estimate["complete"])
        self.assertEqual(estimate["filled"], Decimal("50"))
        self.assertIsNone(estimate["effective_rate"])
        lines = monitor.wallet_purchase_summary_lines(estimate)
        self.assertTrue(any("No hay ofertas compatibles suficientes" in line for line in lines))

    def test_daily_email_includes_wallet_cost_estimate_when_requested(self):
        offer = monitor.normalize(sample_offer(
            amount="100", receive="118000", available="100"
        ))
        offer["kind"] = "flexible"
        offer["order_min"] = Decimal("1")
        offer["order_max"] = Decimal("100")
        stats = monitor.market_statistics([offer])
        _, plain, body = monitor.build_message(
            [], stats, [offer], include_purchase_analysis=True
        )
        self.assertIn("COSTE PARA RECIBIR USDT EN TU WALLET", plain)
        self.assertIn("USDT netos estimados en tu wallet: 98,80 USDT", plain)
        self.assertIn("Precio efectivo en tu wallet", plain)
        self.assertIn("Coste estimado para recibir USDT en tu wallet", body)
        self.assertIn("MEJOR OPCIÓN", plain)

    @patch.object(monitor.time, "sleep")
    @patch.object(monitor, "request_json")
    def test_reads_every_pagination_page(self, mock_request, _sleep):
        first = {"data": [{"n": n} for n in range(100)], "current_page": 1,
                 "per_page": 100, "total": 150}
        second = {"data": [{"n": n} for n in range(50)], "current_page": 2,
                  "per_page": 100, "total": 150}
        mock_request.side_effect = [first, second]
        rows = monitor.get_all_offers("read-only-token", "ETECSA")
        self.assertEqual(len(rows), 150)
        self.assertEqual(mock_request.call_count, 2)
        self.assertIn("coin=ETECSA", mock_request.call_args_list[0].args[0])


if __name__ == "__main__":
    unittest.main()
