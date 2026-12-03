#!/usr/bin/env python3
"""Monitor de ofertas QUSD/CUP de QvaPay. Solo lectura: nunca opera con fondos."""

from __future__ import annotations
import base64
import html
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

REPOSITORY = os.getenv("GITHUB_REPOSITORY", "TiendaElCastillo/qvapay-monitor")
BRANCH = os.getenv("GITHUB_REF_NAME", "main")
STATE_PATH = "data/seen_offers.json"
QVA_API = "https://api.qvapay.com/p2p"
RESEND_API = "https://api.resend.com/emails"
PRICE_LIMIT = Decimal(os.getenv("QUSD_PRICE_LIMIT", "1125"))


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def request_json(url: str, headers: dict[str, str], method: str = "GET",
                 body: dict[str, Any] | None = None) -> dict[str, Any]:
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=25) as response:
            raw = response.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"HTTP {exc.code}: {detail}") from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f"No se pudo conectar: {exc.reason}") from None
    except json.JSONDecodeError:
        raise RuntimeError("El servicio devolvió una respuesta JSON inválida.") from None


def number(value: Any) -> Decimal | None:
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None


def get_offers(token: str) -> list[dict[str, Any]]:
    query = urllib.parse.urlencode({
        "take": 100, "page": 1, "type": "sell", "coin": "BANK_CUP",
        "orderBy": "best_rate", "orderType": "desc",
    })
    data = request_json(
        f"{QVA_API}?{query}",
        {"Authorization": f"Bearer {token}", "Accept": "application/json"},
    ).get("data")
    if not isinstance(data, list):
        raise RuntimeError("QvaPay no devolvió la lista esperada de ofertas.")
    return [row for row in data if isinstance(row, dict)]


def normalize(row: dict[str, Any]) -> dict[str, Any] | None:
    if row.get("type") != "sell" or row.get("coin") != "BANK_CUP":
        return None
    if row.get("status") not in (None, "open"):
        return None
    total = number(row.get("amount"))
    cup_total = number(row.get("receive"))
    if total is None or cup_total is None or total <= 0 or cup_total <= 0:
        return None
    available = number(row.get("available_amount"))
    if available is None:
        available = total
    if available <= 0:
        return None
    user = row.get("User") if isinstance(row.get("User"), dict) else {}
    return {
        "uuid": str(row.get("uuid") or ""),
        "price": cup_total / total,
        "available": available,
        "kind": str(row.get("offer_kind") or "fixed"),
        "username": str(user.get("username") or user.get("name") or "No indicado"),
        "rating": str(user.get("rating_avg") or "No disponible"),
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
    cheaper = offer["price"] <= old_price - Decimal("1")
    larger = offer["available"] >= max(old_qty + Decimal("5"), old_qty * Decimal("1.25"))
    return cheaper or larger


def money(value: Decimal) -> str:
    return f"{value:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def build_message(offers: list[dict[str, Any]]) -> tuple[str, str, str]:
    subject = f"QvaPay: {len(offers)} oferta(s) QUSD a {money(PRICE_LIMIT)} CUP o menos"
    text = [
        "Se encontraron ofertas de venta de QUSD en QvaPay que cumplen tu límite.",
        f"Límite: {money(PRICE_LIMIT)} CUP por QUSD.",
        "Meta de reserva para Central One: 100 QUSD.",
        "",
        "OFERTAS (más baratas primero):",
    ]
    rows = []
    for offer in offers:
        price = offer["price"]
        qty = offer["available"]
        cost = price * qty
        margin_1220 = (Decimal("1220") - price) * qty
        margin_1250 = (Decimal("1250") - price) * qty
        text += [
            "",
            f"UUID: {offer['uuid']}",
            f"Precio: {money(price)} CUP/QUSD",
            f"Disponible: {money(qty)} QUSD ({offer['kind']})",
            f"Coste de toda la cantidad: {money(cost)} CUP",
            f"Vendedor: {offer['username']} | valoración: {offer['rating']}",
            f"Margen bruto a 1.220 CUP: {money(margin_1220)} CUP",
            f"Margen bruto a 1.250 CUP: {money(margin_1250)} CUP",
        ]
        rows.append(
            "<tr>"
            f"<td>{html.escape(offer['uuid'])}</td>"
            f"<td>{money(price)}</td><td>{money(qty)}</td><td>{money(cost)}</td>"
            f"<td>{html.escape(offer['username'])} ({html.escape(offer['rating'])})</td>"
            f"<td>{money(margin_1220)} / {money(margin_1250)} CUP</td></tr>"
        )
    text += [
        "",
        "Los márgenes son brutos: no descuentan comisiones, retiro ni otros gastos y no garantizan que puedas vender a esos precios.",
        "Este monitor solo consulta y avisa. No compra, vende, retira ni mueve fondos.",
        "La meta de 100 QUSD no se actualiza automáticamente con compras hechas manualmente.",
        "Comprueba la oferta, el importe, el vendedor y las condiciones en QvaPay antes de decidir.",
    ]
    html_body = (
        "<h2>Ofertas QUSD/CUP encontradas</h2>"
        f"<p>Límite: <b>{money(PRICE_LIMIT)} CUP/QUSD</b>. Meta para Central One: <b>100 QUSD</b>.</p>"
        "<table border='1' cellpadding='7' cellspacing='0'><thead><tr>"
        "<th>UUID</th><th>CUP/QUSD</th><th>Disponible</th><th>Coste CUP</th>"
        "<th>Vendedor / valoración</th><th>Margen bruto a 1.220 / 1.250</th>"
        "</tr></thead><tbody>" + "".join(rows) + "</tbody></table>"
        "<p>Los márgenes son antes de comisiones y otros gastos. No garantizan una venta.</p>"
        "<p>El monitor es solo de lectura; no compra, vende, retira ni mueve fondos. "
        "La meta de 100 QUSD no se actualiza con compras manuales.</p>"
        "<p>Comprueba los datos directamente en QvaPay antes de decidir.</p>"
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

    raw = get_offers(qva_token)
    offers = [o for o in (normalize(x) for x in raw) if o and o["uuid"] and o["price"] <= PRICE_LIMIT]
    offers.sort(key=lambda o: (o["price"], -o["available"]))

    state, sha = load_state(github_token)
    known = state.setdefault("offers", {})
    alerts = [o for o in offers if should_alert(o, known.get(o["uuid"]))]
    print(f"Revisadas: {len(raw)} | bajo el límite: {len(offers)} | nuevas alertas: {len(alerts)}")
    if not alerts:
        return

    subject, text_body, html_body = build_message(alerts)
    send_email(resend_key, recipient, subject, text_body, html_body)

    stamp = now_utc()
    for offer in alerts:
        known[offer["uuid"]] = {
            "price": str(offer["price"].quantize(Decimal("0.01"))),
            "available": str(offer["available"].quantize(Decimal("0.01"))),
            "alerted_at": stamp,
        }
    if len(known) > 1000:
        ordered = sorted(known.items(), key=lambda x: x[1].get("alerted_at", ""), reverse=True)
        state["offers"] = dict(ordered[:1000])
    state["last_alert_at"] = stamp
    save_state(github_token, state, sha)
    print(f"Enviado un correo con {len(alerts)} oferta(s).")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
