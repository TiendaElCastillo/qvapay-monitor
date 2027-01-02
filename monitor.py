#!/usr/bin/env python3
"""Monitor de ofertas QUSD/CUP y QUSD/ETECSA de QvaPay. Solo lectura."""

from __future__ import annotations

import base64
import html
import json
import math
import os
import smtplib
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from email.message import EmailMessage
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

REPOSITORY = os.getenv("GITHUB_REPOSITORY", "TiendaElCastillo/qvapay-monitor")
BRANCH = os.getenv("GITHUB_REF_NAME", "main")
STATE_PATH = "data/seen_offers.json"
QVA_API = "https://api.qvapay.com/p2p"
GMAIL_USER = os.getenv("GMAIL_USER", "tiendaelcastillo.recargas@gmail.com").strip()
DAILY_DIGEST_TIMEZONE = os.getenv("DAILY_DIGEST_TIMEZONE", "America/Havana")
PRICE_LIMIT = Decimal(os.getenv("QUSD_PRICE_LIMIT", "1125"))
MIN_AVAILABLE = Decimal(os.getenv("QUSD_MIN_AVAILABLE", "5"))
QUSD_PURCHASE_TARGET = Decimal(os.getenv("QUSD_PURCHASE_TARGET", "100"))
QUSD_WITHDRAWAL_FEE = Decimal(os.getenv("QUSD_WITHDRAWAL_FEE", "1"))
# Estimación de fee P2P descontado antes de acreditar QUSD al comprador.
# Configura 0 si la cuenta que recibe el QUSD está exenta (Golden Check).
# En las operaciones reales siempre prevalecen gross_amount, fee y amount de QvaPay.
QUSD_P2P_FEE_RATE = Decimal(os.getenv("QUSD_P2P_FEE_RATE", "0.002"))
# Tarifas manuales de compra directa de USDT al proveedor.
DIRECT_USDT_CUP_RATE = Decimal(os.getenv("DIRECT_USDT_CUP_RATE", "1200"))
DIRECT_USDT_ETECSA_RATE = Decimal(os.getenv("DIRECT_USDT_ETECSA_RATE", "255"))
# Umbral ETECSA de equilibrio tras fee P2P estimado y fee de retiro.
ETECSA_PRICE_LIMIT = Decimal(os.getenv(
    "QUSD_ETECSA_PRICE_LIMIT",
    str(DIRECT_USDT_ETECSA_RATE * (
        QUSD_PURCHASE_TARGET
        - QUSD_PURCHASE_TARGET * QUSD_P2P_FEE_RATE
        - QUSD_WITHDRAWAL_FEE
    ) / QUSD_PURCHASE_TARGET),
))
PAGE_SIZE = 100
MAX_PAGES_PER_SCAN = 20  # deja margen bajo el límite de 25 consultas/min de QvaPay


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def request_json(url: str, headers: dict[str, str], method: str = "GET",
                 body: dict[str, Any] | None = None, retries: int = 3) -> dict[str, Any]:
    data = None if body is None else json.dumps(body).encode("utf-8")
    request_headers = {
        "User-Agent": "TiendaElCastillo-QvaPay-Monitor/1.0 (+https://github.com/TiendaElCastillo/qvapay-monitor)",
        **headers,
    }
    req = urllib.request.Request(url, data=data, headers=request_headers, method=method)
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=30) as response:
                raw = response.read().decode("utf-8")
                parsed = json.loads(raw) if raw else {}
                if not isinstance(parsed, dict):
                    raise RuntimeError("El servicio devolvió una respuesta JSON inesperada.")
                return parsed
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            if exc.code == 429 and attempt < retries:
                time.sleep(2 ** (attempt + 1))
                continue
            raise RuntimeError(f"HTTP {exc.code}: {detail}") from None
        except urllib.error.URLError as exc:
            if attempt < retries:
                time.sleep(2 ** attempt)
                continue
            raise RuntimeError(f"No se pudo conectar: {exc.reason}") from None
        except json.JSONDecodeError:
            raise RuntimeError("El servicio devolvió una respuesta JSON inválida.") from None
    raise RuntimeError("No se pudo completar la consulta tras varios intentos.")


def number(value: Any) -> Decimal | None:
    try:
        if value is None or value == "":
            return None
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None



def get_all_offers(token: str, coin: str = "BANK_CUP") -> list[dict[str, Any]]:
    """Lee todas las páginas públicas de ofertas de venta QUSD para la moneda indicada."""
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    all_rows: list[dict[str, Any]] = []
    page = 1
    expected_pages: int | None = None

    while True:
        query = urllib.parse.urlencode({
            "take": PAGE_SIZE,
            "page": page,
            "type": "sell",
            "coin": coin,
            "orderBy": "best_rate",
            "orderType": "desc",
        })
        result = request_json(f"{QVA_API}?{query}", headers)
        rows = result.get("data")
        if not isinstance(rows, list):
            raise RuntimeError(f"QvaPay no devolvió la lista paginada de ofertas esperada para {coin}.")
        all_rows.extend(row for row in rows if isinstance(row, dict))

        total = number(result.get("total"))
        per_page = number(result.get("per_page")) or Decimal(PAGE_SIZE)
        if total is not None and per_page > 0:
            expected_pages = max(1, math.ceil(float(total / per_page)))
        if expected_pages is not None and page >= expected_pages:
            break
        if expected_pages is None and len(rows) < PAGE_SIZE:
            break
        page += 1
        if page > MAX_PAGES_PER_SCAN:
            raise RuntimeError(
                f"El mercado {coin} supera {MAX_PAGES_PER_SCAN * PAGE_SIZE} ofertas. "
                "Se detuvo la lectura para no enviar un informe parcial como si fuera completo."
            )
        time.sleep(2.5)  # Mantiene el ritmo por debajo del límite de 25 consultas/min
    return all_rows



def normalize(row: dict[str, Any], expected_coin: str = "BANK_CUP") -> dict[str, Any] | None:
    if row.get("type") != "sell" or row.get("coin") != expected_coin:
        return None
    if row.get("status") not in (None, "open"):
        return None

    total = number(row.get("amount"))
    receive_total = number(row.get("receive"))
    if total is None or receive_total is None or total <= 0 or receive_total <= 0:
        return None

    kind = str(row.get("offer_kind") or "fixed").lower()
    available = number(row.get("available_amount"))
    if available is None:
        available = total
    if available <= 0:
        return None

    user = row.get("User") if isinstance(row.get("User"), dict) else {}
    counts = user.get("_count") if isinstance(user.get("_count"), dict) else {}
    trades_owner = number(counts.get("P2P")) or Decimal("0")
    trades_peer = number(counts.get("P2P_Peer")) or Decimal("0")

    return {
        "uuid": str(row.get("uuid") or ""),
        "coin": expected_coin,
        "price": receive_total / total,
        "amount": total,
        "available": available,
        "kind": kind,
        "order_min": number(row.get("order_min")),
        "order_max": number(row.get("order_max")),
        "username": str(user.get("username") or user.get("name") or "No indicado"),
        "rating": number(user.get("rating_avg")),
        "rating_count": number(user.get("rating_count")) or Decimal("0"),
        "completed_trades": trades_owner + trades_peer,
        "kyc": user.get("kyc") is True,
        "phone_verified": user.get("phone_verified") is True,
        "telegram_verified": user.get("telegram_verified") is True,
        "vip": user.get("vip") is True,
        "gold": user.get("golden_check") is True,
    }



def meets_buy_filter(
    offer: dict[str, Any],
    price_limit: Decimal = PRICE_LIMIT,
    min_available: Decimal = MIN_AVAILABLE,
) -> bool:
    if offer["price"] > price_limit or offer["available"] < min_available:
        return False
    if offer["kind"] == "flexible":
        minimum_order = offer.get("order_min")
        if minimum_order is not None and minimum_order > offer["available"]:
            return False
    return True


def seller_assessment(offer: dict[str, Any]) -> tuple[str, str]:
    """Heurística prudente basada únicamente en señales visibles de QvaPay."""
    rating = offer.get("rating")
    rating_count = offer["rating_count"]
    trades = offer["completed_trades"]
    kyc = offer["kyc"]
    phone = offer["phone_verified"]
    telegram = offer["telegram_verified"]

    if (kyc and phone and telegram and rating is not None and rating >= Decimal("4.8")
            and rating_count >= 10 and trades >= 20):
        label = "BUENAS SEÑALES PÚBLICAS"
    elif (kyc and (phone or telegram) and rating is not None and rating >= Decimal("4.5")
          and rating_count >= 3 and trades >= 5):
        label = "SEÑALES INTERMEDIAS"
    else:
        label = "HISTORIAL LIMITADO: EXTREMA PRECAUCIÓN"

    rating_text = "sin valoraciones" if rating is None or rating_count == 0 else (
        f"{rating.quantize(Decimal('0.01'))}/5 ({int(rating_count)} valoraciones)"
    )
    checks = (
        f"KYC {'sí' if kyc else 'no/no confirmado'}; "
        f"teléfono {'verificado' if phone else 'no verificado/no confirmado'}; "
        f"Telegram {'verificado' if telegram else 'no verificado/no confirmado'}; "
        f"{int(trades)} operaciones completadas reportadas"
    )
    return label, f"{rating_text}; {checks}"


def round_to(value: Decimal, step: Decimal) -> Decimal:
    return (value / step).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * step


def money(value: Decimal, decimals: int = 2) -> str:
    q = Decimal("1") if decimals == 0 else Decimal("1").scaleb(-decimals)
    rounded = value.quantize(q, rounding=ROUND_HALF_UP)
    return f"{rounded:,.{decimals}f}".replace(",", "X").replace(".", ",").replace("X", ".")



def market_statistics(
    offers: list[dict[str, Any]],
    bucket_step: Decimal = Decimal("25"),
    rounding_step: Decimal = Decimal("10"),
) -> dict[str, Any]:
    if not offers:
        return {"count": 0, "buckets": []}

    prices = sorted(item["price"] for item in offers)
    count = len(prices)
    median = (prices[count // 2] if count % 2 else
              (prices[count // 2 - 1] + prices[count // 2]) / 2)
    mean = sum(prices, Decimal("0")) / Decimal(count)
    total_weight = sum((o["available"] for o in offers), Decimal("0"))
    weighted = (sum((o["price"] * o["available"] for o in offers), Decimal("0")) / total_weight
                if total_weight else mean)

    buckets: dict[Decimal, dict[str, Any]] = {}
    for offer in offers:
        band = round_to(offer["price"], bucket_step)
        item = buckets.setdefault(band, {"count": 0, "available": Decimal("0")})
        item["count"] += 1
        item["available"] += offer["available"]
    top_buckets = sorted(
        ({"price": price, **data} for price, data in buckets.items()),
        key=lambda row: row["price"]
    )

    return {
        "count": count,
        "min": prices[0],
        "max": prices[-1],
        "mean": mean,
        "median": median,
        "weighted": weighted,
        "weighted_available": total_weight,
        "mean_rounded": round_to(mean, rounding_step),
        "median_rounded": round_to(median, rounding_step),
        "weighted_rounded": round_to(weighted, rounding_step),
        "buckets": top_buckets,
    }



def estimate_wallet_purchase(
    offers: list[dict[str, Any]],
    target: Decimal = QUSD_PURCHASE_TARGET,
    withdrawal_fee: Decimal = QUSD_WITHDRAWAL_FEE,
    direct_rate: Decimal | None = DIRECT_USDT_CUP_RATE,
    currency: str = "CUP",
    p2p_fee_rate: Decimal = QUSD_P2P_FEE_RATE,
) -> dict[str, Any]:
    """
    Estima reunir una cantidad BRUTA de QUSD con las ofertas visibles más baratas.
    El fee P2P se descuenta antes de acreditar el QUSD al comprador y el fee
    de retiro después. La tasa P2P es configurable y solo una aproximación:
    para contabilidad real prevalecen los importes devueltos por QvaPay.
    """
    if target <= 0:
        raise ValueError("El objetivo de compra debe ser mayor que cero.")
    if withdrawal_fee < 0:
        raise ValueError("La comisión de retiro no puede ser negativa.")
    if p2p_fee_rate < 0 or p2p_fee_rate >= 1:
        raise ValueError("La comisión P2P debe estar entre cero y menos del 100%.")
    if direct_rate is not None and direct_rate <= 0:
        raise ValueError("La referencia directa de USDT debe ser mayor que cero.")

    remaining = target
    total_cost = Decimal("0")
    p2p_fee = Decimal("0")
    allocations: list[dict[str, Any]] = []

    ordered = sorted(offers, key=lambda item: (item["price"], -item["available"]))
    for offer in ordered:
        price = offer.get("price")
        available = offer.get("available")
        if price is None or available is None or price <= 0 or available <= 0:
            continue

        if offer.get("kind") == "flexible":
            capacity = available
            order_max = offer.get("order_max")
            if order_max is not None:
                capacity = min(capacity, order_max)
            quantity = min(remaining, capacity)
            order_min = offer.get("order_min")
            if quantity <= 0 or (order_min is not None and quantity < order_min):
                continue
        else:
            quantity = offer.get("amount") or available
            if quantity <= 0 or quantity > available or quantity > remaining:
                continue

        cost = quantity * price
        fee = quantity * p2p_fee_rate
        credited = quantity - fee
        total_cost += cost
        p2p_fee += fee
        remaining -= quantity
        allocations.append({
            "username": offer.get("username", "Vendedor"),
            "quantity": quantity,
            "p2p_fee": fee,
            "credited": credited,
            "price": price,
            "cost": cost,
        })
        if remaining == 0:
            break

    filled = target - remaining
    complete = remaining == 0
    net_qusd = filled - p2p_fee
    net_usdt = max(Decimal("0"), net_qusd - withdrawal_fee)
    effective_rate = total_cost / net_usdt if complete and net_usdt > 0 else None
    direct_cost = net_usdt * direct_rate if complete and direct_rate is not None and net_usdt > 0 else None
    difference = total_cost - direct_cost if direct_cost is not None else None

    return {
        "complete": complete,
        "target": target,
        "filled": filled,
        "remaining": remaining,
        "p2p_fee_rate": p2p_fee_rate,
        "p2p_fee": p2p_fee,
        "net_qusd": net_qusd,
        "fee": withdrawal_fee,
        "net_usdt": net_usdt,
        "total_cost": total_cost,
        "effective_rate": effective_rate,
        "direct_rate": direct_rate,
        "direct_cost": direct_cost,
        "difference": difference,
        "currency": currency,
        "allocations": allocations,
    }


def wallet_purchase_summary_lines(
    estimate: dict[str, Any],
    currency: str = "CUP",
) -> list[str]:
    unit = currency
    rate_unit = f"{currency}/USDT"
    lines = [
        f"Compra bruta prevista: {money(estimate['target'], 2)} QUSD.",
        f"Comisión P2P estimada ({money(estimate['p2p_fee_rate'] * Decimal('100'), 2)}%): "
        f"{money(estimate['p2p_fee'], 2)} QUSD.",
        f"QUSD netos acreditados estimados: {money(estimate['net_qusd'], 2)} QUSD.",
        f"Comisión de retiro: {money(estimate['fee'], 2)} QUSD.",
        f"USDT netos estimados en tu wallet: {money(estimate['net_usdt'], 2)} USDT.",
    ]

    if not estimate["complete"]:
        lines += [
            f"Cantidad bruta compatible encontrada: {money(estimate['filled'], 2)} de "
            f"{money(estimate['target'], 2)} QUSD.",
            f"Coste estimado de esa cantidad: {money(estimate['total_cost'])} {unit}.",
            f"No hay ofertas compatibles suficientes para completar los {money(estimate['target'], 2)} QUSD brutos; "
            "no se calcula un precio final por USDT.",
        ]
        return lines

    lines += [
        f"Coste total estimado por los {money(estimate['target'], 2)} QUSD brutos: {money(estimate['total_cost'])} {unit}.",
        f"Precio efectivo en tu wallet: {money(estimate['effective_rate'])} {rate_unit} por cada USDT neto.",
    ]

    if estimate.get("direct_rate") is None or estimate.get("direct_cost") is None:
        lines.append("No hay una referencia configurada para comparar con la compra directa de USDT.")
        return lines

    lines.append(
        f"Compra directa del proveedor: {money(estimate['net_usdt'], 2)} USDT a "
        f"{money(estimate['direct_rate'])} {rate_unit}: {money(estimate['direct_cost'])} {unit}."
    )

    difference = estimate["difference"]
    per_usdt = abs(difference) / estimate["net_usdt"]
    if difference < 0:
        lines.append(
            f"MEJOR OPCIÓN: QUSD + retiro. Ahorrarías {money(abs(difference))} {unit} "
            f"en total ({money(per_usdt)} {rate_unit})."
        )
    elif difference > 0:
        lines.append(
            f"MEJOR OPCIÓN: comprar USDT directamente al proveedor. Ahorrarías "
            f"{money(difference)} {unit} en total ({money(per_usdt)} {rate_unit})."
        )
    else:
        lines.append("AMBAS OPCIONES COSTARÍAN LO MISMO con las tarifas usadas.")
    return lines


def cross_market_comparison_lines(
    cup_estimate: dict[str, Any] | None,
    etecsa_estimate: dict[str, Any] | None,
) -> list[str]:
    lines = [
        "COMPARACIÓN GENERAL: PAGAR EN CUP O CON SALDO MÓVIL",
        f"Tu proveedor cobra {money(DIRECT_USDT_CUP_RATE)} CUP o "
        f"{money(DIRECT_USDT_ETECSA_RATE)} de saldo ETECSA por cada USDT.",
    ]
    if DIRECT_USDT_ETECSA_RATE > 0:
        cup_per_mobile = DIRECT_USDT_CUP_RATE / DIRECT_USDT_ETECSA_RATE
        lines.append(
            f"Equivalencia usada para comparar ambas monedas: "
            f"1 unidad de saldo ETECSA = {money(cup_per_mobile, 4)} CUP, "
            "según las dos tarifas de tu proveedor."
        )

    cup_complete = bool(cup_estimate and cup_estimate.get("complete"))
    etecsa_complete = bool(etecsa_estimate and etecsa_estimate.get("complete"))
    if not cup_complete or not etecsa_complete:
        lines.append(
            "No se puede decidir todavía cuál mercado P2P es más barato: "
            "hace falta completar la estimación de 100 QUSD en ambos mercados."
        )
        return lines

    cup_rate = cup_estimate["effective_rate"]
    etecsa_rate_as_cup = etecsa_estimate["effective_rate"] * cup_per_mobile
    lines.append(
        f"CUP por QvaPay: {money(cup_rate)} CUP por USDT neto. "
        f"ETEcsa por QvaPay, convertido: {money(etecsa_rate_as_cup)} CUP equivalentes por USDT neto."
    )
    difference_total = (cup_rate - etecsa_rate_as_cup) * cup_estimate["net_usdt"]
    if difference_total > 0:
        lines.append(
            f"MEJOR FORMA DE PAGAR QUSD: saldo móvil ETECSA. "
            f"Equivale a ahorrar {money(difference_total)} CUP frente a pagar en CUP."
        )
    elif difference_total < 0:
        lines.append(
            f"MEJOR FORMA DE PAGAR QUSD: CUP. "
            f"Ahorrarías {money(abs(difference_total))} CUP equivalentes frente a pagar con saldo móvil."
        )
    else:
        lines.append("CUP y saldo móvil cuestan lo mismo con la equivalencia de tu proveedor.")
    return lines


def load_state(token: str) -> tuple[dict[str, Any], str | None]:
    url = (f"https://api.github.com/repos/{REPOSITORY}/contents/"
           f"{STATE_PATH}?ref={urllib.parse.quote(BRANCH)}")
    req = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    })
    try:
        with urllib.request.urlopen(req, timeout=20) as response:
            item = json.loads(response.read().decode("utf-8"))
        content = base64.b64decode(item.get("content", "")).decode("utf-8")
        state = json.loads(content) if content.strip() else {"offers": {}}
        if not isinstance(state.get("offers"), dict):
            state = {"offers": {}}
        return state, item.get("sha")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return {"offers": {}}, None
        detail = exc.read().decode("utf-8", errors="replace")[:400]
        raise RuntimeError(f"No se pudo leer el registro: HTTP {exc.code}: {detail}") from None


def save_state(token: str, state: dict[str, Any], sha: str | None) -> None:
    content = base64.b64encode(
        json.dumps(state, ensure_ascii=False, indent=2).encode("utf-8")
    ).decode("ascii")
    body: dict[str, Any] = {
        "message": "Guardar ofertas QUSD ya notificadas",
        "content": content,
        "branch": BRANCH,
    }
    if sha:
        body["sha"] = sha
    url = f"https://api.github.com/repos/{REPOSITORY}/contents/{STATE_PATH}"
    request_json(url, {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "Content-Type": "application/json",
    }, method="PUT", body=body)


def should_alert(offer: dict[str, Any], old: dict[str, Any] | None) -> bool:
    if old is None:
        return True
    old_price = number(old.get("price"))
    old_qty = number(old.get("available"))
    if old_price is None or old_qty is None:
        return True
    price_better = offer["price"] <= old_price - Decimal("1")
    quantity_increased = offer["available"] >= max(
        old_qty + Decimal("5"), old_qty * Decimal("1.25")
    )
    return price_better or quantity_increased


def short_trust_label(offer: dict[str, Any]) -> str:
    label, _ = seller_assessment(offer)
    if label == "BUENAS SEÑALES PÚBLICAS":
        return "Buenas señales públicas"
    if label == "SEÑALES INTERMEDIAS":
        return "Señales parciales"
    return "Historial insuficiente: precaución"


def seller_line(offer: dict[str, Any]) -> str:
    rating = offer.get("rating")
    rating_count = int(offer.get("rating_count") or 0)
    rating_part = (
        f"{rating.quantize(Decimal('0.1'))}/5 · {rating_count} valoraciones"
        if rating is not None and rating_count else "Sin valoraciones públicas"
    )
    checks = []
    if offer.get("kyc"):
        checks.append("KYC")
    if offer.get("phone_verified"):
        checks.append("teléfono")
    if offer.get("telegram_verified"):
        checks.append("Telegram")
    check_part = "Verificados: " + ", ".join(checks) if checks else "Verificaciones no confirmadas"
    return f"{rating_part} · {int(offer.get('completed_trades') or 0)} operaciones · {check_part}"



def offer_details_text(offer: dict[str, Any], currency: str = "CUP") -> list[str]:
    label = short_trust_label(offer)
    price = offer["price"]
    available = offer["available"]
    cost_all = price * available
    decimals = 0 if currency == "CUP" else 2
    lines = [
        f"Vendedor: {offer['username']}",
        f"Precio: {money(price, decimals)} {currency}/QUSD · Disponible: {money(available, 2)} QUSD",
        f"Coste aproximado para comprar toda la cantidad: {money(cost_all)} {currency}",
        f"Perfil: {label} · {seller_line(offer)}",
    ]
    if offer["kind"] == "flexible" and offer.get("order_min") is not None:
        lines.append(f"Pedido mínimo indicado: {money(offer['order_min'], 2)} QUSD")
    return lines


def build_message(
    alerts: list[dict[str, Any]],
    stats: dict[str, Any],
    market_offers: list[dict[str, Any]],
    include_purchase_analysis: bool = False,
    etecsa_stats: dict[str, Any] | None = None,
    etecsa_offers: list[dict[str, Any]] | None = None,
    etecsa_alerts: list[dict[str, Any]] | None = None,
) -> tuple[str, str, str]:
    etecsa_offers = etecsa_offers or []
    etecsa_alerts = etecsa_alerts or []
    preview_mode = os.getenv("FORCE_MARKET_PREVIEW", "").lower() == "true"
    if alerts:
        subject = f"QUSD: {len(alerts)} oferta(s) dentro de tu límite de compra"
        status_title = "¡Hay ofertas para revisar!"
        status_text = (
            f"Encontré {len(alerts)} oferta(s) nuevas o mejoradas a "
            f"{money(PRICE_LIMIT, 0)} CUP/QUSD o menos, con al menos "
            f"{money(MIN_AVAILABLE, 0)} QUSD disponibles."
        )
        status_color = "#e8f5ed"
        status_ink = "#175b35"
    elif etecsa_alerts:
        subject = f"QUSD/ETECSA: {len(etecsa_alerts)} oferta(s) a buen precio"
        status_title = "¡Hay ofertas para pagar con saldo móvil!"
        status_text = (
            f"Encontré {len(etecsa_alerts)} oferta(s) ETECSA por debajo de "
            f"{money(ETECSA_PRICE_LIMIT, 2)} unidades de saldo por QUSD, "
            f"con al menos {money(MIN_AVAILABLE, 0)} QUSD disponibles."
        )
        status_color = "#e8f5ed"
        status_ink = "#175b35"
    elif stats.get("count"):
        lowest = stats["min"]
        gap = max(Decimal("0"), lowest - PRICE_LIMIT)
        subject = "QUSD/CUP: resumen diario del mercado"
        status_title = "Por ahora, toca esperar"
        status_text = (
            f"No hay ofertas que cumplan tus dos condiciones. "
            f"La más barata está en {money(lowest, 0)} CUP/QUSD, "
            f"{money(gap, 0)} CUP por encima de tu límite."
        )
        status_color = "#fff5df"
        status_ink = "#76500c"
    else:
        subject = "QUSD/CUP: resumen diario del mercado"
        status_title = "No hay ofertas visibles"
        status_text = "QvaPay no devolvió ofertas abiertas de venta QUSD en CUP en esta revisión."
        status_color = "#fff5df"
        status_ink = "#76500c"

    if preview_mode:
        subject = "Prueba de formato · datos actuales del mercado QUSD/CUP"
    text = [
        "MUESTRA DEL CORREO · DATOS REALES DEL MERCADO" if preview_mode else "INFORME RÁPIDO · MERCADOS QUSD/CUP Y ETECSA",
        "",
        status_title,
        status_text,
        "",
    ]

    if stats.get("count"):
        text += [
            "EL MERCADO EN 4 DATOS",
            f"Ofertas abiertas: {stats['count']}",
            f"Más barata: {money(stats['min'], 0)} CUP/QUSD",
            f"Precio central (mediana): {money(stats['median_rounded'], 0)} CUP/QUSD",
            f"Precio ponderado por cantidad: {money(stats['weighted_rounded'], 0)} CUP/QUSD",
            "",
            "PRECIOS PUBLICADOS (REDONDEADOS A 25 CUP)",
        ]
        for band in stats["buckets"]:
            text.append(
                f"{money(band['price'], 0)} CUP · {band['count']} ofertas · "
                f"{money(band['available'], 0)} QUSD"
            )
    else:
        text.append("No hay datos suficientes para calcular los precios del mercado.")

    purchase_estimate = estimate_wallet_purchase(market_offers) if include_purchase_analysis else None
    if purchase_estimate is not None:
        text += ["", "COSTE PARA RECIBIR USDT EN TU WALLET"]
        text += wallet_purchase_summary_lines(purchase_estimate)
        if purchase_estimate["complete"]:
            text += [
                "Desglose de ofertas usadas:",
                *[
                    f"- {money(item['quantity'], 2)} QUSD a {money(item['price'], 2)} CUP/QUSD "
                    f"({item['username']}): {money(item['cost'])} CUP"
                    for item in purchase_estimate["allocations"]
                ],
            ]

    # Las tres ofertas más baratas sirven como referencia, aunque no cumplan el filtro de compra.
    cheapest = sorted(market_offers, key=lambda offer: (offer["price"], -offer["available"]))[:3]
    if cheapest:
        text += ["", "LAS 3 OFERTAS MÁS BARATAS (SOLO REFERENCIA)"]
        for offer in cheapest:
            text += ["", *offer_details_text(offer)]

    if alerts:
        text += ["", "OPORTUNIDADES QUE CUMPLEN TUS CONDICIONES"]
        for index, offer in enumerate(alerts, start=1):
            text += ["", f"OPORTUNIDAD {index}", *offer_details_text(offer)]
            gross_1220 = (Decimal("1220") - offer["price"]) * offer["available"]
            gross_1250 = (Decimal("1250") - offer["price"]) * offer["available"]
            text.append(
                f"Margen bruto hipotético al vender todo a 1.220/1.250: "
                f"{money(gross_1220)} / {money(gross_1250)} CUP"
            )
    else:
        text += [
            "",
            "¿QUÉ SIGNIFICA?",
            f"Tu filtro sigue en máximo {money(PRICE_LIMIT, 0)} CUP por QUSD "
            f"y mínimo {money(MIN_AVAILABLE, 0)} QUSD disponibles por oferta.",
            "No necesitas hacer nada ahora; espera a que aparezca una oferta que cumpla ambas condiciones.",
        ]

    etecsa_estimate = None
    if etecsa_stats is not None:
        text += [
            "",
            "RESUMEN DEL MERCADO QUSD / SALDO MÓVIL ETECSA",
        ]
        if etecsa_stats.get("count"):
            text += [
                f"Ofertas abiertas: {etecsa_stats['count']}",
                f"Más barata: {money(etecsa_stats['min'], 2)} saldo ETECSA/QUSD",
                f"Precio central (mediana): {money(etecsa_stats['median_rounded'], 2)} saldo ETECSA/QUSD",
                f"Precio ponderado por cantidad: {money(etecsa_stats['weighted_rounded'], 2)} saldo ETECSA/QUSD",
                "",
                "PRECIOS PUBLICADOS (REDONDEADOS A 10 UNIDADES DE SALDO)",
            ]
            for band in etecsa_stats["buckets"]:
                text.append(
                    f"{money(band['price'], 0)} saldo ETECSA · {band['count']} ofertas · "
                    f"{money(band['available'], 2)} QUSD"
                )
        else:
            text.append("QvaPay no devolvió ofertas abiertas de venta QUSD pagaderas con saldo ETECSA.")

        text += [
            "",
            "REFERENCIA PARA SABER SI SUPERA A TU PROVEEDOR",
            f"Precio máximo de equilibrio: {money(ETECSA_PRICE_LIMIT, 2)} saldo ETECSA/QUSD. "
            "Por debajo de ese valor, la compra puede competir con tu proveedor al retirar 1 QUSD de comisión.",
        ]

        if include_purchase_analysis:
            etecsa_estimate = estimate_wallet_purchase(
                etecsa_offers,
                direct_rate=DIRECT_USDT_ETECSA_RATE,
                currency="saldo ETECSA",
            )
            text += ["", "COSTE PARA RECIBIR USDT EN TU WALLET PAGANDO CON ETECSA"]
            text += wallet_purchase_summary_lines(etecsa_estimate, "saldo ETECSA")
            if etecsa_estimate["complete"]:
                text += [
                    "Desglose de ofertas usadas:",
                    *[
                        f"- {money(item['quantity'], 2)} QUSD a {money(item['price'], 2)} saldo ETECSA/QUSD "
                        f"({item['username']}): {money(item['cost'])} saldo ETECSA"
                        for item in etecsa_estimate["allocations"]
                    ],
                ]

        etecsa_cheapest = sorted(
            etecsa_offers, key=lambda offer: (offer["price"], -offer["available"])
        )[:3]
        if etecsa_cheapest:
            text += ["", "LAS 3 OFERTAS ETECSA MÁS BARATAS (SOLO REFERENCIA)"]
            for offer in etecsa_cheapest:
                text += ["", *offer_details_text(offer, "saldo ETECSA")]
        if etecsa_alerts:
            text += ["", "OFERTAS ETECSA POR DEBAJO DEL PRECIO DE REFERENCIA"]
            for index, offer in enumerate(etecsa_alerts, start=1):
                text += ["", f"OPORTUNIDAD ETECSA {index}", *offer_details_text(offer, "saldo ETECSA")]

        if include_purchase_analysis:
            cup_estimate_for_comparison = purchase_estimate
            text += ["", *cross_market_comparison_lines(cup_estimate_for_comparison, etecsa_estimate)]

    text += [
        "",
        "SEGURIDAD",
        "La valoración del vendedor es orientativa y usa solo datos públicos de QvaPay; no garantiza honestidad ni que complete la operación.",
        "Los márgenes son brutos: no descuentan comisiones ni garantizan que puedas revender a esos precios.",
        "Este monitor solo consulta y avisa. No compra, paga, vende ni mueve fondos.",
        "Comprueba siempre que la oferta siga abierta y revisa las condiciones directamente en QvaPay.",
    ]

    # Tabla compacta de precios, diseñada para leerse bien en la pantalla del móvil.
    bucket_rows = "".join(
        "<tr>"
        f"<td style='padding:7px 5px;border-bottom:1px solid #e5eaf0;font-weight:700;'>{money(b['price'], 0)} CUP</td>"
        f"<td style='padding:7px 5px;border-bottom:1px solid #e5eaf0;text-align:center;'>{b['count']}</td>"
        f"<td style='padding:7px 5px;border-bottom:1px solid #e5eaf0;text-align:right;'>{money(b['available'], 0)} QUSD</td>"
        "</tr>"
        for b in stats.get("buckets", [])
    ) or "<tr><td colspan='3' style='padding:8px;'>Sin datos</td></tr>"

    def offer_card(offer: dict[str, Any], number_label: str, opportunity: bool = False) -> str:
        trust = short_trust_label(offer)
        trust_color = "#17633b" if trust == "Buenas señales públicas" else (
            "#80560a" if trust == "Señales parciales" else "#9a3d28"
        )
        min_line = ""
        if offer["kind"] == "flexible" and offer.get("order_min") is not None:
            min_line = f"<br>Pedido mínimo: {money(offer['order_min'], 2)} QUSD"
        gross = ""
        if opportunity:
            gross_1220 = (Decimal("1220") - offer["price"]) * offer["available"]
            gross_1250 = (Decimal("1250") - offer["price"]) * offer["available"]
            gross = (
                f"<br><span style='color:#526174;'>Margen bruto vendiendo todo a 1.220/1.250: "
                f"{money(gross_1220)} / {money(gross_1250)} CUP</span>"
            )
        return (
            "<tr><td style='padding:11px 12px;border-bottom:1px solid #e5eaf0;'>"
            f"<div style='font-size:14px;color:#1b2d45;font-weight:700;'>{html.escape(number_label)} · {html.escape(offer['username'])}</div>"
            f"<div style='font-size:18px;color:#153b68;font-weight:800;margin:5px 0;'>{money(offer['price'], 0)} CUP/QUSD</div>"
            f"<div style='font-size:13px;color:#40516a;'>Disponible: <b>{money(offer['available'], 2)} QUSD</b> · "
            f"Coste por toda la cantidad: <b>{money(offer['price'] * offer['available'])} CUP</b>{min_line}</div>"
            f"<div style='font-size:12px;color:{trust_color};font-weight:700;margin-top:6px;'>{html.escape(trust)}</div>"
            f"<div style='font-size:12px;color:#5b6879;'>{html.escape(seller_line(offer))}{gross}</div>"
            "</td></tr>"
        )

    cheapest_html = "".join(
        offer_card(offer, f"#{idx}")
        for idx, offer in enumerate(cheapest, start=1)
    ) or "<tr><td style='padding:8px;'>No hay ofertas de referencia.</td></tr>"

    alert_html = "".join(
        offer_card(offer, f"Oportunidad {idx}", opportunity=True)
        for idx, offer in enumerate(alerts, start=1)
    )
    if not alert_html:
        alert_html = (
            "<tr><td style='padding:12px;color:#76500c;'>"
            "No hay ofertas que cumplan al mismo tiempo el precio máximo y la cantidad mínima."
            "</td></tr>"
        )

    purchase_html = ""
    if purchase_estimate is not None:
        purchase_lines = wallet_purchase_summary_lines(purchase_estimate)
        purchase_html = (
            "<div style='margin-top:18px;padding:13px 14px;background:#edf4fb;border:1px solid #d9e6f3;border-radius:10px;'>"
            "<div style='font-size:15px;font-weight:800;color:#183b63;margin-bottom:8px;'>Coste estimado para recibir USDT en tu wallet</div>"
            + "".join(
                f"<div style='font-size:13px;line-height:1.5;color:#35465d;margin:4px 0;'>{html.escape(line)}</div>"
                for line in purchase_lines
            )
            + "<div style='font-size:11px;line-height:1.45;color:#64748b;margin-top:8px;'>"
            "La compra directa se compara con una referencia manual configurable. "
            "La estimación depende de las ofertas públicas disponibles cuando se genera el informe."
            "</div></div>"
        )

    etecsa_html = ""
    if etecsa_stats is not None:
        etecsa_count = etecsa_stats.get("count", 0)
        etecsa_buckets = "".join(
            "<tr>"
            f"<td style='padding:7px 5px;border-bottom:1px solid #e5eaf0;font-weight:700;'>{money(b['price'], 0)} saldo</td>"
            f"<td style='padding:7px 5px;border-bottom:1px solid #e5eaf0;text-align:center;'>{b['count']}</td>"
            f"<td style='padding:7px 5px;border-bottom:1px solid #e5eaf0;text-align:right;'>{money(b['available'], 2)} QUSD</td>"
            "</tr>"
            for b in etecsa_stats.get("buckets", [])
        ) or "<tr><td colspan='3' style='padding:8px;'>Sin datos</td></tr>"
        etecsa_metrics = (
            "<table role='presentation' width='100%' cellpadding='0' cellspacing='0'><tr>"
            "<td width='50%' style='padding:9px;background:#f2f6fb;border-radius:9px;'>"
            f"<div style='font-size:11px;color:#617187;'>MÁS BARATA</div><div style='font-size:20px;font-weight:800;color:#173b65;'>{money(etecsa_stats['min'], 2) if etecsa_count else '—'}</div>"
            "</td><td width='8'></td><td width='50%' style='padding:9px;background:#f2f6fb;border-radius:9px;'>"
            f"<div style='font-size:11px;color:#617187;'>MEDIANA</div><div style='font-size:20px;font-weight:800;color:#173b65;'>{money(etecsa_stats['median_rounded'], 2) if etecsa_count else '—'}</div>"
            "</td></tr><tr><td height='8'></td></tr><tr>"
            "<td width='50%' style='padding:9px;background:#f2f6fb;border-radius:9px;'>"
            f"<div style='font-size:11px;color:#617187;'>PRECIO POR CANTIDAD</div><div style='font-size:20px;font-weight:800;color:#173b65;'>{money(etecsa_stats['weighted_rounded'], 2) if etecsa_count else '—'}</div>"
            "</td><td width='8'></td><td width='50%' style='padding:9px;background:#f2f6fb;border-radius:9px;'>"
            f"<div style='font-size:11px;color:#617187;'>OFERTAS ABIERTAS</div><div style='font-size:20px;font-weight:800;color:#173b65;'>{etecsa_count}</div>"
            "</td></tr></table>"
        )
        etecsa_best = sorted(etecsa_offers, key=lambda offer: (offer["price"], -offer["available"]))[:3]
        etecsa_offer_html = "".join(
            "<tr><td style='padding:10px 12px;border-bottom:1px solid #e5eaf0;'>"
            f"<div style='font-size:13px;font-weight:700;color:#1b2d45;'>{html.escape(offer['username'])}</div>"
            f"<div style='font-size:16px;font-weight:800;color:#153b68;margin:4px 0;'>{money(offer['price'], 2)} saldo ETECSA/QUSD</div>"
            f"<div style='font-size:12px;color:#40516a;'>Disponible: {money(offer['available'], 2)} QUSD · Coste de toda la cantidad: {money(offer['price'] * offer['available'])} saldo</div>"
            f"<div style='font-size:12px;color:#5b6879;margin-top:5px;'>{html.escape(short_trust_label(offer))} · {html.escape(seller_line(offer))}</div>"
            "</td></tr>"
            for offer in etecsa_best
        ) or "<tr><td style='padding:8px;'>No hay ofertas de referencia.</td></tr>"
        etecsa_alert_html = "".join(
            "<tr><td style='padding:10px 12px;border-bottom:1px solid #e5eaf0;'>"
            f"<div style='font-size:13px;font-weight:700;color:#1b2d45;'>{html.escape(offer['username'])}</div>"
            f"<div style='font-size:16px;font-weight:800;color:#153b68;margin:4px 0;'>{money(offer['price'], 2)} saldo ETECSA/QUSD</div>"
            f"<div style='font-size:12px;color:#40516a;'>Disponible: {money(offer['available'], 2)} QUSD · Coste de toda la cantidad: {money(offer['price'] * offer['available'])} saldo</div>"
            f"<div style='font-size:12px;color:#5b6879;margin-top:5px;'>{html.escape(short_trust_label(offer))} · {html.escape(seller_line(offer))}</div>"
            "</td></tr>"
            for offer in etecsa_alerts
        ) or "<tr><td style='padding:8px;'>No hay ofertas nuevas o mejoradas por debajo del umbral.</td></tr>"
        etecsa_purchase_html = ""
        if etecsa_estimate is not None:
            etecsa_purchase_lines = wallet_purchase_summary_lines(etecsa_estimate, "saldo ETECSA")
            etecsa_purchase_html = (
                "<div style='margin-top:12px;padding:12px;background:#edf4fb;border-radius:9px;'>"
                "<div style='font-size:14px;font-weight:800;color:#183b63;margin-bottom:7px;'>Coste estimado en tu wallet pagando con saldo móvil</div>"
                + "".join(
                    f"<div style='font-size:12px;line-height:1.5;color:#35465d;margin:4px 0;'>{html.escape(line)}</div>"
                    for line in etecsa_purchase_lines
                )
                + "</div>"
            )
        etecsa_alert_note = (
            f"<div style='font-size:12px;color:#17633b;font-weight:700;margin:10px 0;'>"
            f"{len(etecsa_alerts)} oferta(s) por debajo del umbral de equilibrio de "
            f"{money(ETECSA_PRICE_LIMIT, 2)} saldo/QUSD.</div>"
            if etecsa_alerts else
            f"<div style='font-size:12px;color:#617187;margin:10px 0;'>"
            f"Umbral para competir con el proveedor: {money(ETECSA_PRICE_LIMIT, 2)} saldo/QUSD.</div>"
        )
        etecsa_html = (
            "<div style='margin-top:22px;padding-top:15px;border-top:2px solid #dbe5ef;'>"
            "<h3 style='font-size:16px;color:#183b63;margin:0 0 9px;'>Resumen del mercado QUSD pagando con saldo móvil ETECSA</h3>"
            "<div style='font-size:12px;color:#617187;margin-bottom:8px;'>Importes expresados en unidades de saldo móvil, no en CUP.</div>"
            + etecsa_metrics
            + etecsa_purchase_html
            + etecsa_alert_note
            + "<h4 style='font-size:14px;color:#183b63;margin:16px 0 7px;'>Ofertas nuevas o mejoradas por debajo del umbral</h4>"
            + "<table role='presentation' width='100%' cellpadding='0' cellspacing='0' style='border:1px solid #e5eaf0;border-radius:9px;'>"
            + etecsa_alert_html
            + "</table>"
            + "<h4 style='font-size:14px;color:#183b63;margin:16px 0 7px;'>Precios publicados (tramos de 10 unidades)</h4>"
            + "<table role='presentation' width='100%' cellpadding='0' cellspacing='0' style='font-size:12px;color:#35465d;'>"
            + "<tr style='background:#eaf1f8;'><th align='left' style='padding:7px 5px;'>Precio</th><th align='center'>Ofertas</th><th align='right'>Disponible</th></tr>"
            + etecsa_buckets
            + "</table>"
            + "<h4 style='font-size:14px;color:#183b63;margin:16px 0 7px;'>Las tres ofertas ETECSA más baratas</h4>"
            + "<table role='presentation' width='100%' cellpadding='0' cellspacing='0' style='border:1px solid #e5eaf0;border-radius:9px;'>"
            + etecsa_offer_html
            + "</table></div>"
        )

    count = stats.get("count", 0)
    metrics_html = (
        "<table role='presentation' width='100%' cellpadding='0' cellspacing='0'><tr>"
        "<td width='50%' style='padding:9px;background:#f2f6fb;border-radius:9px;'>"
        f"<div style='font-size:11px;color:#617187;'>MÁS BARATA</div><div style='font-size:21px;font-weight:800;color:#173b65;'>{money(stats['min'], 0) if count else '—'}</div>"
        "</td><td width='8'></td>"
        "<td width='50%' style='padding:9px;background:#f2f6fb;border-radius:9px;'>"
        f"<div style='font-size:11px;color:#617187;'>PRECIO CENTRAL (MEDIANA)</div><div style='font-size:21px;font-weight:800;color:#173b65;'>{money(stats['median_rounded'], 0) if count else '—'}</div>"
        "</td></tr><tr><td height='8'></td></tr><tr>"
        "<td width='50%' style='padding:9px;background:#f2f6fb;border-radius:9px;'>"
        f"<div style='font-size:11px;color:#617187;'>PRECIO POR CANTIDAD</div><div style='font-size:21px;font-weight:800;color:#173b65;'>{money(stats['weighted_rounded'], 0) if count else '—'}</div>"
        "</td><td width='8'></td><td width='50%' style='padding:9px;background:#f2f6fb;border-radius:9px;'>"
        f"<div style='font-size:11px;color:#617187;'>OFERTAS ABIERTAS</div><div style='font-size:21px;font-weight:800;color:#173b65;'>{count}</div>"
        "</td></tr></table>"
    )

    html_body = (
        "<!doctype html><html><body style='margin:0;padding:14px 8px;background:#eef3f8;font-family:Arial,Helvetica,sans-serif;color:#1b2d45;'>"
        "<table role='presentation' align='center' width='100%' cellpadding='0' cellspacing='0' style='max-width:620px;background:#ffffff;border:1px solid #e0e7ef;border-radius:14px;'>"
        "<tr><td style='padding:20px 18px 10px;'>"
        "<div style='font-size:11px;letter-spacing:1px;color:#55708d;font-weight:700;'>TIENDA EL CASTILLO · ALERTAS DE MERCADO</div>"
        "<h2 style='margin:7px 0 15px;font-size:22px;line-height:1.25;color:#183b63;'>Informe rápido QUSD/CUP + ETECSA</h2>"
        + (
            "<div style='margin:0 0 12px;padding:8px 10px;background:#eaf1f8;color:#315475;border-radius:8px;font-size:12px;font-weight:700;'>MUESTRA · Datos consultados ahora mismo; no es una alerta de compra.</div>"
            if preview_mode else ""
        )
        + f"<table role='presentation' width='100%' cellpadding='0' cellspacing='0' style='background:{status_color};border-radius:10px;'><tr><td style='padding:13px 14px;'>"
        f"<div style='font-size:16px;font-weight:800;color:{status_ink};'>{html.escape(status_title)}</div>"
        f"<div style='font-size:14px;line-height:1.45;color:{status_ink};margin-top:5px;'>{html.escape(status_text)}</div>"
        "</td></tr></table>"
        "<h3 style='font-size:15px;color:#183b63;margin:20px 0 9px;'>El mercado en cuatro datos</h3>"
        f"{metrics_html}"
        f"{purchase_html}"
        "<h3 style='font-size:15px;color:#183b63;margin:20px 0 8px;'>Precios publicados</h3>"
        "<div style='font-size:12px;color:#617187;margin-bottom:7px;'>Redondeo por tramos de 25 CUP · QUSD disponible en cada tramo</div>"
        "<table role='presentation' width='100%' cellpadding='0' cellspacing='0' style='font-size:13px;color:#35465d;'>"
        "<tr style='background:#eaf1f8;'><th align='left' style='padding:7px 5px;'>Precio</th><th align='center'>Ofertas</th><th align='right'>Disponible</th></tr>"
        f"{bucket_rows}</table>"
        "<h3 style='font-size:15px;color:#183b63;margin:20px 0 8px;'>Las tres más baratas</h3>"
        "<div style='font-size:12px;color:#617187;margin-bottom:6px;'>Solo para comparar; no significa que cumplan tu límite.</div>"
        f"<table role='presentation' width='100%' cellpadding='0' cellspacing='0' style='border:1px solid #e5eaf0;border-radius:9px;'>{cheapest_html}</table>"
        "<h3 style='font-size:15px;color:#183b63;margin:20px 0 8px;'>Ofertas que sí cumplen tus condiciones</h3>"
        f"<table role='presentation' width='100%' cellpadding='0' cellspacing='0' style='border:1px solid #e5eaf0;border-radius:9px;'>{alert_html}</table>"
        + etecsa_html
        + "<div style='padding:15px 0 3px;font-size:12px;line-height:1.5;color:#64748b;'>"
        "<b>Cómo leer la confianza:</b> son señales públicas (valoraciones, operaciones y verificaciones), no una garantía de honestidad ni de entrega.<br>"
        "<b>Importante:</b> los márgenes son brutos, sin comisiones. El monitor solo observa: no compra, paga, vende ni mueve dinero. Verifica siempre la oferta en QvaPay."
        "</div></td></tr></table></body></html>"
    )
    return subject, "\n".join(text), html_body

def send_email(app_password: str, recipient: str, subject: str, text: str, html_body: str) -> None:
    """Envía el correo mediante Gmail SMTP con contraseña de aplicación."""
    if not GMAIL_USER or not app_password or not recipient:
        raise RuntimeError("Falta GMAIL_USER, GMAIL_APP_PASSWORD o ALERT_EMAIL.")
    message = EmailMessage()
    message["From"] = f"Tienda El Castillo <{GMAIL_USER}>"
    message["To"] = recipient
    message["Subject"] = subject
    message.set_content(text)
    message.add_alternative(html_body, subtype="html")
    try:
        with smtplib.SMTP("smtp.gmail.com", 587, timeout=30) as smtp:
            smtp.ehlo()
            smtp.starttls()
            smtp.ehlo()
            smtp.login(GMAIL_USER, app_password)
            smtp.send_message(message)
    except (smtplib.SMTPException, OSError) as exc:
        raise RuntimeError(f"No se pudo enviar el correo por Gmail: {exc}") from None


def daily_digest_due(state: dict[str, Any], now: datetime | None = None) -> bool:
    """Envía el resumen una vez al día, desde las 18:00 de la zona horaria configurada."""
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    local_now = current.astimezone(ZoneInfo(DAILY_DIGEST_TIMEZONE))
    if local_now.hour < 18:
        return False
    return state.get("last_market_digest_local_date") != local_now.date().isoformat()

def record_daily_market_snapshot(
    state: dict[str, Any],
    stats: dict[str, Any],
    eligible_count: int,
    now: datetime | None = None,
) -> bool:
    """Guarda una fotografía diaria del mercado desde las 18:00 de Cuba."""
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    local_now = current.astimezone(ZoneInfo(DAILY_DIGEST_TIMEZONE))
    if local_now.hour < 18:
        return False

    local_date = local_now.date().isoformat()
    history = state.setdefault("market_price_history", [])
    if history and history[-1].get("date") == local_date:
        return False

    snapshot: dict[str, Any] = {
        "date": local_date,
        "count": int(stats.get("count") or 0),
        "eligible_count": int(eligible_count),
    }
    for key in ("min", "median", "weighted"):
        value = stats.get(key)
        snapshot[key] = str(value) if value is not None else None

    history.append(snapshot)
    state["market_price_history"] = history[-90:]
    return True


def due_price_trend_period(
    state: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Devuelve el periodo de comparación cuando han transcurrido al menos cinco días."""
    history = state.get("market_price_history", [])
    if len(history) < 2:
        return None

    latest = history[-1]
    latest_date = datetime.fromisoformat(latest["date"]).date()
    last_report_date_text = state.get("last_market_trend_report_local_date")

    if last_report_date_text:
        anchor_date = datetime.fromisoformat(last_report_date_text).date()
        candidates = [
            item for item in history
            if datetime.fromisoformat(item["date"]).date() <= anchor_date
        ]
        baseline = candidates[-1] if candidates else history[0]
    else:
        baseline = history[0]
        anchor_date = datetime.fromisoformat(baseline["date"]).date()

    if (latest_date - anchor_date).days < 5 or latest["date"] == baseline["date"]:
        return None
    return baseline, latest


def price_change_text(before: Any, after: Any) -> str:
    previous = number(before)
    current = number(after)
    if previous is None or current is None:
        return "Sin datos suficientes para comparar"

    difference = current - previous
    if previous == 0:
        percent_text = "porcentaje no calculable"
    else:
        percent = difference / previous * Decimal("100")
        percent_text = f"{percent:+.2f}%"

    if difference > 0:
        movement = f"aumentó {money(difference, 2)} CUP/QUSD"
    elif difference < 0:
        movement = f"disminuyó {money(abs(difference), 2)} CUP/QUSD"
    else:
        movement = "se mantuvo sin cambios"
    return (
        f"{money(previous, 2)} → {money(current, 2)} CUP/QUSD; "
        f"{movement} ({percent_text})"
    )


def build_price_trend_message(
    baseline: dict[str, Any],
    current: dict[str, Any],
    price_limit: Decimal = PRICE_LIMIT,
) -> tuple[str, str, str]:
    start_date = baseline["date"]
    end_date = current["date"]
    try:
        days = (datetime.fromisoformat(end_date).date()
                - datetime.fromisoformat(start_date).date()).days
    except (TypeError, ValueError):
        days = 5

    subject = f"QUSD: movimiento del precio en {days} días"
    eligible_count = int(current.get("eligible_count") or 0)
    median_now = number(current.get("median"))
    weighted_now = number(current.get("weighted"))

    if eligible_count > 0:
        decision = (
            f"MANTENER EL LÍMITE POR AHORA: todavía hay {eligible_count} oferta(s) "
            f"que cumplen el máximo de {money(price_limit, 0)} CUP/QUSD "
            f"y el mínimo de {money(MIN_AVAILABLE, 0)} QUSD."
        )
    elif (median_now is not None and weighted_now is not None
          and median_now > price_limit and weighted_now > price_limit):
        decision = (
            "REVISAR SI CONVIENE SUBIR EL LÍMITE: tanto la mediana como el precio "
            "ponderado están por encima del máximo actual y no hay ofertas que "
            "cumplan los dos filtros. No lo subas sin comprobar primero el margen "
            "de reventa y las comisiones."
        )
    elif median_now is not None and weighted_now is not None:
        decision = (
            "MANTENER Y OBSERVAR: los indicadores generales no muestran todavía "
            "una razón suficiente para subir el máximo actual."
        )
    else:
        decision = (
            "SIN CONCLUSIÓN: faltan precios comparables en el mercado para decidir "
            "si conviene modificar el límite."
        )

    lines = [
        "TIENDA EL CASTILLO · SEGUIMIENTO DE PRECIO QUSD/CUP",
        "",
        f"Periodo comparado: {start_date} → {end_date} ({days} días).",
        "",
        "MOVIMIENTO DEL MERCADO",
        f"Mediana del mercado: {price_change_text(baseline.get('median'), current.get('median'))}",
        f"Precio ponderado por cantidad: {price_change_text(baseline.get('weighted'), current.get('weighted'))}",
        f"Oferta más barata: {price_change_text(baseline.get('min'), current.get('min'))}",
        "",
        "SITUACIÓN ACTUAL",
        f"Ofertas abiertas encontradas: {current.get('count', 0)}",
        f"Ofertas que cumplen tus filtros: {eligible_count}",
        f"Límite de compra configurado: {money(price_limit, 0)} CUP/QUSD",
        f"Cantidad mínima por oferta: {money(MIN_AVAILABLE, 0)} QUSD",
        "",
        "ORIENTACIÓN SOBRE EL LÍMITE",
        decision,
        "",
        "Este informe compara precios publicados en QvaPay; no garantiza que una oferta siga disponible ni que un vendedor complete la operación. El límite de alertas no se modifica automáticamente.",
    ]
    text_body = "\n".join(lines)

    metric_rows = []
    for label, key in (
        ("Mediana del mercado", "median"),
        ("Precio ponderado por cantidad", "weighted"),
        ("Oferta más barata", "min"),
    ):
        metric_rows.append(
            "<tr>"
            f"<td style='padding:9px 7px;border-bottom:1px solid #e5eaf0;'>{html.escape(label)}</td>"
            f"<td style='padding:9px 7px;border-bottom:1px solid #e5eaf0;text-align:right;'>{html.escape(price_change_text(baseline.get(key), current.get(key)))}</td>"
            "</tr>"
        )

    html_body = (
        "<!doctype html><html><body style='margin:0;padding:14px 8px;background:#eef3f8;font-family:Arial,Helvetica,sans-serif;color:#1b2d45;'>"
        "<table role='presentation' align='center' width='100%' cellpadding='0' cellspacing='0' style='max-width:620px;background:#ffffff;border:1px solid #e0e7ef;border-radius:14px;'>"
        "<tr><td style='padding:20px 18px;'>"
        "<div style='font-size:11px;letter-spacing:1px;color:#55708d;font-weight:700;'>TIENDA EL CASTILLO · SEGUIMIENTO DE MERCADO</div>"
        "<h2 style='margin:7px 0 8px;font-size:22px;color:#183b63;'>Movimiento del precio QUSD/CUP</h2>"
        f"<div style='font-size:13px;color:#617187;margin-bottom:16px;'>Periodo: {html.escape(start_date)} → {html.escape(end_date)} · {days} días</div>"
        "<h3 style='font-size:15px;color:#183b63;margin:16px 0 8px;'>Variación de precios</h3>"
        "<table role='presentation' width='100%' cellpadding='0' cellspacing='0' style='font-size:13px;color:#35465d;'>"
        + "".join(metric_rows) +
        "</table>"
        "<h3 style='font-size:15px;color:#183b63;margin:20px 0 8px;'>Situación actual</h3>"
        "<table role='presentation' width='100%' cellpadding='0' cellspacing='0' style='font-size:13px;color:#35465d;'>"
        f"<tr><td style='padding:5px 0;'>Ofertas abiertas</td><td align='right'><b>{int(current.get('count') or 0)}</b></td></tr>"
        f"<tr><td style='padding:5px 0;'>Ofertas dentro de tus filtros</td><td align='right'><b>{eligible_count}</b></td></tr>"
        f"<tr><td style='padding:5px 0;'>Límite actual</td><td align='right'><b>{money(price_limit, 0)} CUP/QUSD</b></td></tr>"
        "</table>"
        "<div style='margin-top:18px;padding:13px 14px;background:#edf4fb;border-radius:10px;'>"
        "<div style='font-size:13px;font-weight:800;color:#183b63;margin-bottom:6px;'>Orientación sobre el límite</div>"
        f"<div style='font-size:13px;line-height:1.5;color:#35465d;'>{html.escape(decision)}</div>"
        "</div>"
        "<div style='padding:15px 0 0;font-size:12px;line-height:1.5;color:#64748b;'>Comparación de precios publicados; no garantiza disponibilidad ni entrega. El límite de alertas no se modifica automáticamente. Antes de subirlo, comprueba margen de reventa y comisiones.</div>"
        "</td></tr></table></body></html>"
    )
    return subject, text_body, html_body




def main() -> None:
    gmail_password = os.getenv("GMAIL_APP_PASSWORD", "").strip()
    recipient = os.getenv("ALERT_EMAIL", "").strip()
    if not gmail_password or not recipient:
        raise RuntimeError("Faltan GMAIL_APP_PASSWORD o ALERT_EMAIL en los secretos de GitHub.")

    if "--test-email" in sys.argv:
        send_email(gmail_password, recipient, "Prueba del monitor QUSD de QvaPay",
                   "El correo del monitor funciona. Este mensaje no es una alerta de compra.",
                   "<p>El correo del monitor funciona.</p><p>Este mensaje no es una alerta de compra.</p>")
        print("Correo de prueba enviado.")
        return

    qva_token = os.getenv("QVAPAY_API_TOKEN", "").strip()
    github_token = os.getenv("GH_STATE_TOKEN", "").strip()
    if not qva_token or not github_token:
        raise RuntimeError("Falta QVAPAY_API_TOKEN o el token interno del workflow.")

    # Se consultan ambos mercados por separado. La pausa entre ellos mantiene
    # el ritmo conjunto por debajo del límite público de QvaPay.
    raw_cup_rows = get_all_offers(qva_token, "BANK_CUP")
    cup_offers = [o for o in (normalize(row, "BANK_CUP") for row in raw_cup_rows) if o and o["uuid"]]
    time.sleep(2.5)
    raw_etecsa_rows = get_all_offers(qva_token, "ETECSA")
    etecsa_offers = [o for o in (normalize(row, "ETECSA") for row in raw_etecsa_rows) if o and o["uuid"]]

    cup_stats = market_statistics(cup_offers)
    etecsa_stats = market_statistics(
        etecsa_offers, bucket_step=Decimal("10"), rounding_step=Decimal("5")
    )

    eligible_cup = [offer for offer in cup_offers if meets_buy_filter(offer, PRICE_LIMIT, MIN_AVAILABLE)]
    eligible_cup.sort(key=lambda offer: (offer["price"], -offer["available"]))
    eligible_etecsa = [
        offer for offer in etecsa_offers
        if meets_buy_filter(offer, ETECSA_PRICE_LIMIT, MIN_AVAILABLE)
    ]
    eligible_etecsa.sort(key=lambda offer: (offer["price"], -offer["available"]))

    state, sha = load_state(github_token)
    known_cup = state.setdefault("offers", {})
    known_etecsa = state.setdefault("etecsa_offers", {})
    cup_alerts = [offer for offer in eligible_cup if should_alert(offer, known_cup.get(offer["uuid"]))]
    etecsa_alerts = [
        offer for offer in eligible_etecsa
        if should_alert(offer, known_etecsa.get(offer["uuid"]))
    ]
    force_market_report = os.getenv("FORCE_MARKET_REPORT", "").lower() == "true"
    daily_digest_is_due = daily_digest_due(state)
    send_daily_digest = daily_digest_is_due or force_market_report

    snapshot_added = record_daily_market_snapshot(state, cup_stats, len(eligible_cup))
    trend_period = due_price_trend_period(state)

    print(
        f"Ofertas CUP: {len(cup_offers)} | elegibles: {len(eligible_cup)} | alertas: {len(cup_alerts)} | "
        f"ofertas ETECSA: {len(etecsa_offers)} | elegibles: {len(eligible_etecsa)} | alertas: {len(etecsa_alerts)} | "
        f"resumen diario debido: {send_daily_digest} | tendencia CUP: {trend_period is not None}"
    )

    stamp = now_utc()
    if cup_alerts or etecsa_alerts or send_daily_digest:
        subject, text_body, html_body = build_message(
            cup_alerts,
            cup_stats,
            cup_offers,
            include_purchase_analysis=True,
            etecsa_stats=etecsa_stats,
            etecsa_offers=etecsa_offers,
            etecsa_alerts=etecsa_alerts,
        )
        send_email(gmail_password, recipient, subject, text_body, html_body)
        if daily_digest_is_due:
            state["last_market_digest_at"] = stamp
            state["last_market_digest_local_date"] = datetime.now(
                ZoneInfo(DAILY_DIGEST_TIMEZONE)
            ).date().isoformat()

        for offer in cup_alerts:
            known_cup[offer["uuid"]] = {
                "price": str(offer["price"].quantize(Decimal("0.01"))),
                "available": str(offer["available"].quantize(Decimal("0.01"))),
                "alerted_at": stamp,
            }
        for offer in etecsa_alerts:
            known_etecsa[offer["uuid"]] = {
                "price": str(offer["price"].quantize(Decimal("0.01"))),
                "available": str(offer["available"].quantize(Decimal("0.01"))),
                "alerted_at": stamp,
            }
        if len(known_cup) > 2000:
            ordered = sorted(known_cup.items(), key=lambda item: item[1].get("alerted_at", ""), reverse=True)
            state["offers"] = dict(ordered[:2000])
        if len(known_etecsa) > 2000:
            ordered = sorted(known_etecsa.items(), key=lambda item: item[1].get("alerted_at", ""), reverse=True)
            state["etecsa_offers"] = dict(ordered[:2000])
        if cup_alerts or etecsa_alerts:
            state["last_alert_at"] = stamp
        state["last_market_count"] = cup_stats["count"]
        state["last_etecsa_count"] = etecsa_stats["count"]

    if trend_period is not None:
        baseline, current_snapshot = trend_period
        trend_subject, trend_text, trend_html = build_price_trend_message(
            baseline, current_snapshot
        )
        send_email(gmail_password, recipient, trend_subject, trend_text, trend_html)
        state["last_market_trend_report_local_date"] = current_snapshot["date"]

    if snapshot_added or cup_alerts or etecsa_alerts or send_daily_digest or trend_period is not None:
        save_state(github_token, state, sha)
    if cup_alerts or etecsa_alerts or send_daily_digest or trend_period is not None:
        print(
            f"Envío completado: {len(cup_alerts)} alerta(s) CUP, "
            f"{len(etecsa_alerts)} alerta(s) ETECSA, "
            f"resumen diario={send_daily_digest}, "
            f"informe de tendencia={trend_period is not None}."
        )


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
