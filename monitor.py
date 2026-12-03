#!/usr/bin/env python3
"""Monitor de ofertas QUSD/CUP de QvaPay. Solo lectura: nunca opera con fondos."""

from __future__ import annotations

import base64
import html
import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

REPOSITORY = os.getenv("GITHUB_REPOSITORY", "TiendaElCastillo/qvapay-monitor")
BRANCH = os.getenv("GITHUB_REF_NAME", "main")
STATE_PATH = "data/seen_offers.json"
QVA_API = "https://api.qvapay.com/p2p"
RESEND_API = "https://api.resend.com/emails"
PRICE_LIMIT = Decimal(os.getenv("QUSD_PRICE_LIMIT", "1125"))
MIN_AVAILABLE = Decimal(os.getenv("QUSD_MIN_AVAILABLE", "5"))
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


def get_all_offers(token: str) -> list[dict[str, Any]]:
    """Lee todas las páginas del mercado público sell/BANK_CUP."""
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    all_rows: list[dict[str, Any]] = []
    page = 1
    expected_pages: int | None = None

    while True:
        query = urllib.parse.urlencode({
            "take": PAGE_SIZE,
            "page": page,
            "type": "sell",
            "coin": "BANK_CUP",
            "orderBy": "best_rate",
            "orderType": "desc",
        })
        result = request_json(f"{QVA_API}?{query}", headers)
        rows = result.get("data")
        if not isinstance(rows, list):
            raise RuntimeError("QvaPay no devolvió la lista paginada de ofertas esperada.")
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
                f"El mercado supera {MAX_PAGES_PER_SCAN * PAGE_SIZE} ofertas. "
                "Se detuvo la lectura para no superar el límite de consultas de QvaPay; "
                "no se enviará un resumen parcial como si fuera completo."
            )
        time.sleep(2.5)  # QvaPay recomienda espaciar consultas y limita 25/min

    return all_rows


def normalize(row: dict[str, Any]) -> dict[str, Any] | None:
    if row.get("type") != "sell" or row.get("coin") != "BANK_CUP":
        return None
    if row.get("status") not in (None, "open"):
        return None

    total = number(row.get("amount"))
    cup_total = number(row.get("receive"))
    if total is None or cup_total is None or total <= 0 or cup_total <= 0:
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
        "price": cup_total / total,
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


def meets_buy_filter(offer: dict[str, Any]) -> bool:
    if offer["price"] > PRICE_LIMIT or offer["available"] < MIN_AVAILABLE:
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


def market_statistics(offers: list[dict[str, Any]]) -> dict[str, Any]:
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
        band = round_to(offer["price"], Decimal("25"))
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
        "mean_rounded": round_to(mean, Decimal("10")),
        "median_rounded": round_to(median, Decimal("10")),
        "weighted_rounded": round_to(weighted, Decimal("10")),
        "buckets": top_buckets,
    }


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


def build_message(alerts: list[dict[str, Any]], stats: dict[str, Any]) -> tuple[str, str, str]:
    if alerts:
        subject = f"Alerta QUSD: {len(alerts)} oferta(s) ≤ {money(PRICE_LIMIT, 0)} CUP"
        heading = "ALERTAS DE COMPRA QUSD/CUP"
    else:
        subject = "Resumen diario del mercado QUSD/CUP"
        heading = "RESUMEN DIARIO DEL MERCADO QUSD/CUP"
    text = [
        heading,
        f"Filtro de alertas: máximo {money(PRICE_LIMIT, 0)} CUP por QUSD y mínimo {money(MIN_AVAILABLE, 0)} QUSD disponibles en una oferta.",
        "",
        "RESUMEN DE TODO EL MERCADO DE VENTA QUSD EN CUP",
    ]
    if stats["count"]:
        text += [
            f"Ofertas abiertas revisadas: {stats['count']}",
            f"Precio más bajo / más alto: {money(stats['min'])} / {money(stats['max'])} CUP/QUSD",
            f"Promedio simple: {money(stats['mean'])} (aprox. {money(stats['mean_rounded'], 0)}) CUP/QUSD",
            f"Mediana: {money(stats['median'])} (aprox. {money(stats['median_rounded'], 0)}) CUP/QUSD",
            f"Promedio ponderado por QUSD disponible: {money(stats['weighted'])} (aprox. {money(stats['weighted_rounded'], 0)}) CUP/QUSD",
            "Todos los tramos (redondeados a 25 CUP):",
        ]
        for band in stats["buckets"]:
            text.append(
                f"  {money(band['price'], 0)} CUP: {band['count']} ofertas, "
                f"{money(band['available'])} QUSD disponibles"
            )
    else:
        text.append("No se encontraron ofertas públicas abiertas de venta QUSD por transferencia CUP.")
    text += ["", "OFERTAS QUE CUMPLEN TUS CONDICIONES:"]
    if not alerts:
        text.append(
            f"No hay ofertas que cumplan simultáneamente el límite de {money(PRICE_LIMIT, 0)} CUP/QUSD "
            f"y la disponibilidad mínima de {money(MIN_AVAILABLE, 0)} QUSD."
        )

    html_rows = []
    for offer in alerts:
        price = offer["price"]
        qty = offer["available"]
        cost = price * qty
        label, trust_detail = seller_assessment(offer)
        gross_1220 = (Decimal("1220") - price) * qty
        gross_1250 = (Decimal("1250") - price) * qty
        min_max = ""
        if offer["kind"] == "flexible":
            min_max = (
                f"; mínimo por orden: {money(offer['order_min'] or Decimal('0'))} QUSD"
                f"; máximo: {money(offer['order_max'] or Decimal('0'))} QUSD"
            )
        text += [
            "",
            f"Vendedor: {offer['username']}",
            f"Precio: {money(price)} CUP/QUSD | Disponible: {money(qty)} QUSD ({offer['kind']}{min_max})",
            f"Coste de toda la cantidad: {money(cost)} CUP",
            f"Evaluación orientativa: {label}",
            f"Datos públicos: {trust_detail}",
            f"Margen bruto hipotético a 1.220 / 1.250 CUP: {money(gross_1220)} / {money(gross_1250)} CUP",
            f"UUID: {offer['uuid']}",
        ]
        html_rows.append(
            "<tr>"
            f"<td>{html.escape(offer['username'])}</td>"
            f"<td>{money(price)}</td><td>{money(qty)}</td><td>{money(cost)}</td>"
            f"<td><b>{html.escape(label)}</b><br>{html.escape(trust_detail)}</td>"
            f"<td>{money(gross_1220)} / {money(gross_1250)} CUP</td>"
            f"<td>{html.escape(offer['uuid'])}</td></tr>"
        )

    text += [
        "",
        "La evaluación del vendedor es una orientación basada en KYC, verificaciones, valoraciones y operaciones visibles en QvaPay; no garantiza honestidad ni que la operación vaya a completarse.",
        "El margen de reventa es bruto, no descuenta comisiones ni otros gastos y no garantiza que exista comprador a esos precios.",
        "El monitor solo consulta y avisa. No compra, vende, toma ofertas, retira ni mueve fondos.",
        "Comprueba siempre que la oferta siga abierta y verifica el pago directamente en tu cuenta antes de entregar o liberar dinero.",
    ]

    market_html = "<p>No hay ofertas visibles.</p>"
    if stats["count"]:
        bucket_html = "".join(
            f"<li>{money(b['price'], 0)} CUP: {b['count']} ofertas; {money(b['available'])} QUSD disponibles</li>"
            for b in stats["buckets"]
        )
        market_html = (
            f"<p><b>{stats['count']}</b> ofertas abiertas revisadas.<br>"
            f"Mínimo/máximo: {money(stats['min'])}/{money(stats['max'])} CUP/QUSD.<br>"
            f"Promedio simple: {money(stats['mean'])} (redondeado: <b>{money(stats['mean_rounded'], 0)}</b>).<br>"
            f"Mediana: {money(stats['median'])} (redondeada: <b>{money(stats['median_rounded'], 0)}</b>).<br>"
            f"Promedio ponderado: {money(stats['weighted'])} (redondeado: <b>{money(stats['weighted_rounded'], 0)}</b>).</p>"
            f"<p>Todos los tramos (redondeados a 25 CUP):</p><ul>{bucket_html}</ul>"
        )
    html_body = (
        f"<h2>{html.escape(heading)}</h2>"
        f"<p>Filtro: hasta <b>{money(PRICE_LIMIT, 0)} CUP/QUSD</b> y al menos "
        f"<b>{money(MIN_AVAILABLE, 0)} QUSD disponibles</b> por oferta.</p>"
        "<h3>Resumen de todas las ofertas abiertas de venta QUSD en CUP</h3>"
        f"{market_html}"
        "<h3>Ofertas que cumplen las condiciones</h3>"
        "<table border='1' cellpadding='7' cellspacing='0'><thead><tr>"
        "<th>Vendedor</th><th>CUP/QUSD</th><th>QUSD disponibles</th><th>Coste total</th>"
        "<th>Señales públicas del vendedor</th><th>Margen bruto hipotético 1.220/1.250</th><th>UUID</th>"
        "</tr></thead><tbody>" + (
            "".join(html_rows) if html_rows else
            "<tr><td colspan='7'>No hay ofertas que cumplan simultáneamente los dos filtros actuales.</td></tr>"
        ) + "</tbody></table>"
        "<p>La evaluación del vendedor es orientativa; no garantiza honestidad ni resultado. "
        "El margen es bruto y no descuenta comisiones ni garantiza comprador.</p>"
        "<p>Este monitor solo consulta y avisa. No compra, vende, toma ofertas ni mueve fondos. "
        "Verifica siempre la oferta directamente en QvaPay.</p>"
    )
    return subject, "\n".join(text), html_body


def send_email(api_key: str, recipient: str, subject: str, text: str, html_body: str) -> None:
    request_json(RESEND_API, {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }, method="POST", body={
        "from": os.getenv("RESEND_FROM_EMAIL", "Alertas QUSD <onboarding@resend.dev>"),
        "to": [recipient],
        "subject": subject,
        "text": text,
        "html": html_body,
    })


def daily_digest_due(state: dict[str, Any]) -> bool:
    last_sent = state.get("last_market_digest_at")
    if not last_sent:
        return True
    try:
        last_dt = datetime.fromisoformat(str(last_sent).replace("Z", "+00:00"))
        if last_dt.tzinfo is None:
            last_dt = last_dt.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) - last_dt >= timedelta(hours=24)
    except (TypeError, ValueError):
        return True


def main() -> None:
    resend_key = os.getenv("RESEND_API_KEY", "").strip()
    recipient = os.getenv("ALERT_EMAIL", "").strip()
    if not resend_key or not recipient:
        raise RuntimeError("Faltan RESEND_API_KEY o ALERT_EMAIL en los secretos de GitHub.")

    if "--test-email" in sys.argv:
        send_email(resend_key, recipient, "Prueba del monitor QUSD de QvaPay",
                   "El correo del monitor funciona. Este mensaje no es una alerta de compra.",
                   "<p>El correo del monitor funciona.</p><p>Este mensaje no es una alerta de compra.</p>")
        print("Correo de prueba enviado.")
        return

    qva_token = os.getenv("QVAPAY_API_TOKEN", "").strip()
    github_token = os.getenv("GH_STATE_TOKEN", "").strip()
    if not qva_token or not github_token:
        raise RuntimeError("Falta QVAPAY_API_TOKEN o el token interno del workflow.")

    raw_rows = get_all_offers(qva_token)
    all_offers = [o for o in (normalize(row) for row in raw_rows) if o and o["uuid"]]
    stats = market_statistics(all_offers)

    price_matches = [offer for offer in all_offers if offer["price"] <= PRICE_LIMIT]
    quantity_matches = [offer for offer in all_offers if offer["available"] >= MIN_AVAILABLE]
    eligible = [offer for offer in all_offers if meets_buy_filter(offer)]
    eligible.sort(key=lambda offer: (offer["price"], -offer["available"]))

    state, sha = load_state(github_token)
    known = state.setdefault("offers", {})
    alerts = [offer for offer in eligible if should_alert(offer, known.get(offer["uuid"]))]
    send_daily_digest = daily_digest_due(state)

    print(
        f"Ofertas leídas: {len(all_offers)} | "
        f"precio ≤ {money(PRICE_LIMIT, 0)}: {len(price_matches)} | "
        f"disponibilidad ≥ {money(MIN_AVAILABLE, 0)}: {len(quantity_matches)} | "
        f"cumplen ambos filtros: {len(eligible)} | "
        f"alertas nuevas/actualizadas: {len(alerts)} | "
        f"resumen diario debido: {send_daily_digest}"
    )
    if not alerts and not send_daily_digest:
        return

    subject, text_body, html_body = build_message(alerts, stats)
    send_email(resend_key, recipient, subject, text_body, html_body)

    stamp = now_utc()
    state["last_market_digest_at"] = stamp
    for offer in alerts:
        known[offer["uuid"]] = {
            "price": str(offer["price"].quantize(Decimal("0.01"))),
            "available": str(offer["available"].quantize(Decimal("0.01"))),
            "alerted_at": stamp,
        }
    if len(known) > 2000:
        ordered = sorted(known.items(), key=lambda item: item[1].get("alerted_at", ""), reverse=True)
        state["offers"] = dict(ordered[:2000])
    state["last_alert_at"] = stamp
    state["last_market_count"] = stats["count"]
    save_state(github_token, state, sha)
    print(f"Enviado un correo con {len(alerts)} oferta(s).")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
