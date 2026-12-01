"""Qikink (print-on-demand partner): API client, SKU catalogue and order format.

Only this file knows Qikink's API. The rest of the shop talks to fulfilment.py, so another print partner can be added
(or Qikink dropped) without touching orders, admin screens or the status updates.

API (Qikink docs 08-25): POST api/token (form ClientId + client_secret -> Accesstoken, 1 h); every other call sends
the ClientId + Accesstoken headers. POST api/order/create; GET api/order/list?order_reference_no=... (10 per page).
60 calls a minute. Sandbox and live share paths; the client secret differs. Cancelling is done in Qikink's dashboard.
"""
import asyncio
import io
import logging
import os
import re
import time
from datetime import datetime, timezone
from typing import Optional

import httpx

from core import db

logger = logging.getLogger(__name__)

LIVE, SANDBOX = "https://api.qikink.com/", "https://sandbox.qikink.com/"
PRINT_TYPES = {1, 2, 3, 5, 6, 7, 12, 13, 14, 15, 17, 23}
PLACEMENTS = {"fr": "Front", "bk": "Back", "lp": "Left pocket", "rp": "Right pocket", "rs": "Right shoulder", "ls": "Left shoulder"}

# Qikink status -> our order status (None = no change). Cancelled / returns are flagged for the admin instead.
PRINTED = {"printed", "s-printed", "partially printed", "stitched/qc", "dispatch ready", "manifested"}
SHIPPED = {"picked up", "in-transit", "out for delivery", "delivery rescheduled", "not attempted", "consignee unavailable",
           "ofd", "misrouted", "oda", "otp not shared", "residence / office closed", "maximum attempts reached"}
RETURNED = {"rto initiated", "returned", "partially returned", "refused to accept", "open delivery refused", "reverse pickup initiated"}


def _env(k: str, d: str = "") -> str:
    return os.environ.get(k, d).strip()


def configured() -> bool:
    return bool(_env("QIKINK_CLIENT_ID") and _env("QIKINK_CLIENT_SECRET"))


def base() -> str:
    return SANDBOX if _env("QIKINK_SANDBOX", "1") not in ("0", "false", "no") else LIVE


def print_type() -> int:
    t = int(_env("QIKINK_PRINT_TYPE", "17") or 17)
    return t if t in PRINT_TYPES else 17


# ---------------------------------------------------------------- API client
_tok: dict = {"value": None, "until": 0.0, "base": None}
_gate = asyncio.Lock()
_last = {"at": 0.0}


async def _pace():
    """At most ~55 calls a minute (Qikink allows 60): one call every 1.1 s across the whole process."""
    async with _gate:
        wait = _last["at"] + 1.1 - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        _last["at"] = time.monotonic()


async def _token(http, fresh: bool = False) -> str:
    if not fresh and _tok["value"] and _tok["base"] == base() and time.time() < _tok["until"]:
        return _tok["value"]
    await _pace()
    r = await http.post(base() + "api/token", data={"ClientId": _env("QIKINK_CLIENT_ID"), "client_secret": _env("QIKINK_CLIENT_SECRET")})
    try:
        body = r.json()
    except Exception:
        body = {}
    tok = body.get("Accesstoken") if isinstance(body, dict) else None
    if not tok:
        raise RuntimeError(f"Qikink sign-in failed: {(body or {}).get('error') or (body or {}).get('message') or r.status_code}")
    _tok.update(value=tok, until=time.time() + max(60, int(body.get("expires_in") or 3600) - 120), base=base())
    return tok


def _err(body, status: int) -> str:
    if isinstance(body, dict):
        msg = body.get("error") or body.get("message")
        if isinstance(msg, str) and msg.strip():
            return msg.strip()[:300]
    return f"HTTP {status}"


async def call(method: str, path: str, payload: Optional[dict] = None, params: Optional[dict] = None) -> dict:
    if not configured():
        raise RuntimeError("QIKINK_CLIENT_ID / QIKINK_CLIENT_SECRET are missing")
    async with httpx.AsyncClient(timeout=40) as http:
        for attempt in (1, 2):
            tok = await _token(http, fresh=attempt == 2)
            await _pace()
            r = await http.request(method, base() + path, json=payload, params=params,
                                   headers={"ClientId": _env("QIKINK_CLIENT_ID"), "Accesstoken": tok, "Accept": "application/json"})
            if r.status_code == 401 and attempt == 1:
                continue
            try:
                body = r.json()
            except Exception:
                body = None
            if r.status_code == 429:
                raise RuntimeError("Qikink rate limit reached, try again in a minute")
            if r.status_code >= 400 or not isinstance(body, dict) or body.get("success") is False or (isinstance(body.get("error"), str) and body["error"]):
                raise RuntimeError(_err(body, r.status_code))
            return body
    raise RuntimeError("Qikink refused the sign-in")


# ---------------------------------------------------------------- SKU catalogue (dashboard -> SKU Descriptions, Excel)
SIZE_ALIASES = {"2XL": "XXL", "XXXL": "3XL"}


def sku_size(size: str) -> str:
    s = (size or "").strip().upper()
    return SIZE_ALIASES.get(s, s)


def _grams(v) -> Optional[int]:
    m = re.search(r"[\d.]+", str(v or ""))
    return int(float(m.group())) if m else None


def parse_catalogue(data: bytes) -> list:
    """Rows of Qikink's "sku_descriptions" Excel -> [{sku, prefix, color, color_code, size, gender, category, price, weight_g}]."""
    import openpyxl

    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    ws = wb.worksheets[0]
    head, out, seen = None, [], set()
    for row in ws.iter_rows(values_only=True):
        cells = [str(c).strip() if c is not None else "" for c in row]
        if head is None:
            low = [c.lower() for c in cells]
            if "sku" in low and "color name" in low:
                head = {name: low.index(name) for name in low if name}
            continue
        get = lambda k: cells[head[k]] if k in head and head[k] < len(cells) else ""
        sku = get("sku")
        parts = sku.split("-")
        if len(parts) < 3 or len(sku) > 50 or sku in seen:  # Qikink's sheet repeats a few SKUs
            continue
        seen.add(sku)
        try:
            price = float(get("base price") or 0)
        except ValueError:
            price = 0.0
        out.append({"sku": sku, "prefix": parts[0], "color_code": parts[1], "size": parts[-1].upper(), "color": get("color name"),
                    "gender": get("gender name"), "category": get("category name"), "price": price,
                    "weight_g": _grams(get("shipping weight")), "tax": get("tax rate %")})
        if len(out) > 20000:
            break
    wb.close()
    if not out:
        raise ValueError("This doesn't look like Qikink's SKU sheet (needs the SKU and Color Name columns)")
    return out


async def save_catalogue(rows: list) -> dict:
    now = datetime.now(timezone.utc)
    await db.qikink_skus.delete_many({})
    for i in range(0, len(rows), 1000):
        await db.qikink_skus.insert_many([{**r, "at": now} for r in rows[i:i + 1000]])
    return {"skus": len(rows), "garments": len({r["prefix"] for r in rows})}


async def garments() -> list:
    """One entry per Qikink garment: {prefix, name, colors: [{code, name, sizes}], price_from, price_to}."""
    out: dict = {}
    async for r in db.qikink_skus.find({}, {"_id": 0}):
        g = out.setdefault(r["prefix"], {"prefix": r["prefix"], "name": f"{r['gender']} {r['category']}".strip(), "colors": {}, "prices": []})
        c = g["colors"].setdefault(r["color_code"], {"code": r["color_code"], "name": r["color"], "sizes": []})
        c["sizes"].append(r["size"])
        g["prices"].append(r["price"])
    res = []
    for g in out.values():
        prices = g.pop("prices")
        res.append({**g, "colors": list(g["colors"].values()), "price_from": min(prices), "price_to": max(prices)})
    return sorted(res, key=lambda g: g["name"])


async def has_sku(sku: str) -> bool:
    return bool(await db.qikink_skus.find_one({"sku": sku}, {"_id": 1}))


# ---------------------------------------------------------------- orders
def order_number(order_id: str, attempt: int = 1) -> str:
    """Qikink: max 15 characters, a-z 0-9 _ only, never reused."""
    base_ = "df" + re.sub(r"[^a-z0-9]", "", order_id.lower())[:10]
    return base_ if attempt <= 1 else f"{base_}_{attempt}"[:15]


def _address(order: dict, email: str, state: str) -> dict:
    sh = order.get("shipping") or {}
    first, _, last = (sh.get("name") or "Customer").strip().partition(" ")
    line = " ".join(x for x in (sh.get("line1", ""), sh.get("line2", "")) if x).strip()
    a1, a2 = line[:90], line[90:180]
    if len(line) > 90 and " " in a1:  # break on a space, not mid-word
        cut = a1.rfind(" ")
        a1, a2 = line[:cut], line[cut + 1:cut + 91]
    phone = re.sub(r"\D", "", sh.get("phone") or order.get("phone") or "")[-10:]
    addr = {"first_name": first[:50], "last_name": last[:50], "address1": a1, "phone": phone, "email": email,
            "city": sh.get("city", ""), "zip": int(sh["postal"]) if str(sh.get("postal", "")).isdigit() else sh.get("postal", ""),
            "province": state, "country_code": "IN"}
    if a2:
        addr["address2"] = a2
    return addr


def build_order(order: dict, number: str, sku: str, designs: list, email: str, state: str) -> dict:
    """designs: [{"code", "placement"} for existing Qikink design codes, or with "link", "mockup", "width", "height" for new ones]."""
    qty = max(1, int(order.get("qty", 1)))
    total = round(order["amount"] / 100, 2)
    item = {"search_from_my_products": 0, "print_type_id": str(print_type()), "quantity": str(qty),
            "price": str(round(total / qty, 2)), "sku": sku, "designs": []}
    for d in designs:
        new = bool(d.get("link"))
        item["designs"].append({
            "design_code": d["code"][:20 if new else 50],
            "width_inches": str(d["width"]) if new else "",
            "height_inches": str(d["height"]) if new else "",
            "placement_sku": d.get("placement", "fr"),
            "design_link": d.get("link", ""),
            "mockup_link": d["mockup"],
        })
    gateway = "COD" if order.get("payment_method") == "cod" else "Prepaid"  # COD: Qikink's courier collects the cash
    return {"order_number": number, "qikink_shipping": "1", "gateway": gateway, "total_order_value": str(total),
            "line_items": [item], "shipping_address": _address(order, email, state)}


async def create_order(payload: dict) -> str:
    body = await call("POST", "api/order/create", payload)
    oid = body.get("order_id") or body.get("order id")
    if not oid:
        raise RuntimeError(_err(body, 200) if body.get("error") else "Qikink didn't return an order ID")
    return str(oid)


async def find_order(number: str) -> Optional[dict]:
    body = await call("GET", "api/order/list", params={"order_reference_no": number})
    data = body.get("data") or []
    return data[0] if data else None


def read_status(q: dict) -> dict:
    """A Qikink order -> {partner_status, ours ("printed"/"shipped"/"delivered"/None), returned, cancelled, awb, courier, tracking_url}."""
    st = str(q.get("status") or "").strip()
    low = st.lower()
    sh = q.get("shipping") or {}
    ours = "delivered" if low == "delivered" else "shipped" if low in SHIPPED else "printed" if low in PRINTED else None
    return {"partner_status": st, "ours": ours, "returned": low in RETURNED, "cancelled": low == "cancelled",
            "awb": str(sh.get("awb") or "").strip(), "courier": str(sh.get("courier_provider_name") or "").strip(),
            "tracking_url": str(sh.get("tracking_link") or "").strip(), "delivered_on": q.get("delivered_on")}
