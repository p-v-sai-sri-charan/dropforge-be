"""Shipping inside India.

Pincodes  - city / district / state / local areas from India Post's public pincode data (api.postalpincode.in),
            cached in the database forever (pincodes rarely change).
NimbusPost - courier aggregator, API v2 (api-v2.nimbuspost.com/v2): rates + serviceability + expected delivery date,
            order + shipment booking from your saved warehouse (AWB), labels, tracking, cancellation. Every call carries
            the x-api-key / x-api-secret headers. Everything is optional: without NIMBUSPOST_* settings the shop works as before.

Delivery estimate shown to customers = the fastest courier's expected date for that pincode (cached 6 h)
+ PRINT_DAYS, because every order is printed after it's placed.
"""
import json
import logging
import os
import re
import time
from datetime import date, datetime, timedelta, timezone
from typing import Optional

import httpx

from core import IST, db

logger = logging.getLogger(__name__)

NP_URL = "https://api-v2.nimbuspost.com/v2/"
PIN_RE = re.compile(r"^[1-9][0-9]{5}$")

# Parcel sizes per product type (grams, cm). Override with NIMBUSPOST_PARCEL_<TYPE>="weight,l,b,h".
PARCELS = {
    "tee": (300, 30, 25, 4), "tee3d": (300, 30, 25, 4), "croptop": (250, 28, 22, 3), "sleeveless": (250, 28, 22, 3),
    "hoodie": (700, 35, 30, 8), "sweatshirt": (600, 35, 30, 7), "tote": (250, 38, 30, 3), "catalog": (400, 32, 26, 5),
}

# GST place-of-supply codes
STATE_CODES = {
    "jammu and kashmir": "01", "himachal pradesh": "02", "punjab": "03", "chandigarh": "04", "uttarakhand": "05", "haryana": "06",
    "delhi": "07", "rajasthan": "08", "uttar pradesh": "09", "bihar": "10", "sikkim": "11", "arunachal pradesh": "12", "nagaland": "13",
    "manipur": "14", "mizoram": "15", "tripura": "16", "meghalaya": "17", "assam": "18", "west bengal": "19", "jharkhand": "20",
    "odisha": "21", "chhattisgarh": "22", "madhya pradesh": "23", "gujarat": "24", "dadra and nagar haveli and daman and diu": "26",
    "maharashtra": "27", "karnataka": "29", "goa": "30", "lakshadweep": "31", "kerala": "32", "tamil nadu": "33", "puducherry": "34",
    "andaman and nicobar islands": "35", "telangana": "36", "andhra pradesh": "37", "ladakh": "38",
}


# State abbreviations NimbusPost wants in addresses (ISO 3166-2:IN, e.g. "KA")
STATE_ABBR = {
    "andaman and nicobar islands": "AN", "andhra pradesh": "AP", "arunachal pradesh": "AR", "assam": "AS", "bihar": "BR", "chandigarh": "CH",
    "chhattisgarh": "CT", "dadra and nagar haveli and daman and diu": "DH", "delhi": "DL", "goa": "GA", "gujarat": "GJ", "haryana": "HR",
    "himachal pradesh": "HP", "jammu and kashmir": "JK", "jharkhand": "JH", "karnataka": "KA", "kerala": "KL", "ladakh": "LA",
    "lakshadweep": "LD", "madhya pradesh": "MP", "maharashtra": "MH", "manipur": "MN", "meghalaya": "ML", "mizoram": "MZ", "nagaland": "NL",
    "odisha": "OD", "puducherry": "PY", "punjab": "PB", "rajasthan": "RJ", "sikkim": "SK", "tamil nadu": "TN", "telangana": "TG",
    "tripura": "TR", "uttar pradesh": "UP", "uttarakhand": "UT", "west bengal": "WB",
}


def _state_key(state: Optional[str]) -> str:
    s = re.sub(r"\s+", " ", (state or "").lower().replace("&", "and")).strip()
    return {"orissa": "odisha", "pondicherry": "puducherry", "nct of delhi": "delhi", "the dadra and nagar haveli and daman and diu": "dadra and nagar haveli and daman and diu"}.get(s, s)


def state_abbr(state: Optional[str]) -> str:
    """"Karnataka" -> "KA". Overrides: NIMBUSPOST_STATE_<ABBR>=<what NimbusPost wants>. Unknown names are sent as written."""
    ab = STATE_ABBR.get(_state_key(state))
    if not ab:
        return (state or "").strip()
    return os.environ.get(f"NIMBUSPOST_STATE_{ab}", ab)


def state_code(state: Optional[str]) -> Optional[str]:
    return STATE_CODES.get(_state_key(state))


# ---------------------------------------------------------------- pincodes (India Post)
async def pincode_info(pin: str) -> Optional[dict]:
    """{"pincode", "city", "district", "state", "areas": [...]} or None if the pincode doesn't exist."""
    if not PIN_RE.match(pin or ""):
        return None
    hit = await db.pincodes.find_one({"pincode": pin}, {"_id": 0})
    if hit:
        return hit if hit.get("found") else None
    try:
        async with httpx.AsyncClient(timeout=8) as http:
            r = await http.get(f"https://api.postalpincode.in/pincode/{pin}")
            data = r.json()
    except Exception as e:  # India Post down: don't cache, try again next time
        logger.info("pincode lookup %s failed: %s", pin, e)
        return None
    offices = (data[0].get("PostOffice") or []) if isinstance(data, list) and data else []
    if not offices:
        await db.pincodes.update_one({"pincode": pin}, {"$set": {"pincode": pin, "found": False, "at": datetime.now(timezone.utc)}}, upsert=True)
        return None
    first = offices[0]
    city = first.get("Block") if first.get("Block") and first.get("Block") != "NA" else first.get("District")
    info = {
        "pincode": pin,
        "found": True,
        "city": first.get("District") or city,
        "district": first.get("District"),
        "state": first.get("State"),
        "areas": sorted({o.get("Name") for o in offices if o.get("Name")}),
    }
    await db.pincodes.update_one({"pincode": pin}, {"$set": info}, upsert=True)
    return info


# ---------------------------------------------------------------- NimbusPost client (API v2)
def _creds() -> tuple:
    e = os.environ
    return e.get("NIMBUSPOST_API_KEY", "").strip(), e.get("NIMBUSPOST_API_SECRET", "").strip()


def warehouse_id() -> str:
    return os.environ.get("NIMBUSPOST_WAREHOUSE_ID", "").strip()


def nimbus_ready() -> bool:
    """Enough for delivery dates and courier rates. Booking also needs NIMBUSPOST_WAREHOUSE_ID."""
    key, secret = _creds()
    return bool(key and secret and os.environ.get("NIMBUSPOST_PICKUP_PINCODE", "").strip())


def _base() -> str:
    return (os.environ.get("NIMBUSPOST_API_URL", "").strip() or NP_URL).rstrip("/") + "/"


def _error_text(body, status: int) -> str:
    msg = ""
    if isinstance(body, dict):
        err = body.get("error")
        msg = body.get("message") or (err.get("message") if isinstance(err, dict) else err) or body.get("msg") or ""
        details = body.get("errors") or (err.get("details") if isinstance(err, dict) else None) or (body.get("data") if body.get("status") is False else None)
        extra = []
        if isinstance(details, dict):
            extra = [f"{k}: {v[0] if isinstance(v, list) and v else v}" for k, v in details.items()]
        elif isinstance(details, list):
            extra = [(f"{d.get('field') or d.get('path') or ''}: " if isinstance(d, dict) and (d.get("field") or d.get("path")) else "")
                     + str(d.get("message") if isinstance(d, dict) else d) for d in details]
        if extra:
            msg = f"{msg or 'Invalid request'}: {'; '.join(extra[:5])}"
    if status == 401 and not msg:
        msg = "the API key / secret was refused"
    return str(msg or f"HTTP {status}")[:400]


async def np_call(method: str, path: str, payload: Optional[dict] = None) -> dict:
    """One NimbusPost call. Returns the parsed body; raises RuntimeError with NimbusPost's own message on failure."""
    key, secret = _creds()
    if not (key and secret):
        raise RuntimeError("NIMBUSPOST_API_KEY / NIMBUSPOST_API_SECRET are missing")
    headers = {"x-api-key": key, "x-api-secret": secret, "Accept": "application/json"}
    async with httpx.AsyncClient(timeout=30) as http:
        r = await http.request(method, _base() + path, json=payload, headers=headers)
    try:
        body = r.json()
    except Exception:
        body = None
    if r.status_code >= 400 or not isinstance(body, dict) or body.get("success") is False or body.get("status") is False:
        raise RuntimeError(_error_text(body, r.status_code))
    return body


def _data(body: dict):
    return body.get("data", body) if isinstance(body, dict) else body


def _find(obj, *keys, depth: int = 0):
    """First non-empty value under any of these keys, searching nested objects (NimbusPost wraps some answers)."""
    if depth > 4:
        return None
    if isinstance(obj, dict):
        for k in keys:
            v = obj.get(k)
            if v not in (None, "", [], {}) and not isinstance(v, (dict, list)):
                return v
        for v in obj.values():
            if isinstance(v, (dict, list)):
                hit = _find(v, *keys, depth=depth + 1)
                if hit not in (None, ""):
                    return hit
    elif isinstance(obj, list):
        for v in obj[:5]:
            hit = _find(v, *keys, depth=depth + 1)
            if hit not in (None, ""):
                return hit
    return None


def parcel(product: str, qty: int = 1) -> dict:
    """Weight in grams, sides in cm."""
    custom = os.environ.get(f"NIMBUSPOST_PARCEL_{product.upper()}")
    w, l, b, h = [int(x) for x in custom.split(",")] if custom else PARCELS.get(product, PARCELS["catalog"])
    return {"weight": w * max(1, qty), "length": l, "width": b, "height": h * max(1, min(qty, 4))}


def _date(v) -> Optional[str]:
    """Courier dates come as '2026-12-03', '2026-12-03 18:00:00', '2026-12-03T18:00:00Z', '03-12-2026', 'Dec 03, 2026'... -> 'YYYY-MM-DD'."""
    if not v:
        return None
    s = str(v).strip().replace("T", " ")
    for cand in (s, s[:19], s[:10]):
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%b %d, %Y", "%d %b %Y", "%d %B %Y", "%B %d, %Y"):
            try:
                return datetime.strptime(cand, fmt).date().isoformat()
            except ValueError:
                continue
    return None


def _rupees(v) -> Optional[float]:
    """A price that may be a number, a string, or an object like {"total": 70} / {"totalPaise": 7000}."""
    if isinstance(v, dict):
        for k in ("total", "totalAmount", "total_charges", "amount", "grandTotal"):
            if v.get(k) not in (None, ""):
                return _rupees(v[k])
        for k in ("totalPaise", "amountPaise", "total_paise"):
            if v.get(k) not in (None, ""):
                return float(v[k]) / 100
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _rate(raw: dict) -> Optional[dict]:
    if not isinstance(raw, dict):
        return None
    cour = raw.get("courier") if isinstance(raw.get("courier"), dict) else {}
    cid = str(raw.get("courierId") or raw.get("courier_id") or cour.get("id") or raw.get("id") or "").strip()
    if not cid:
        return None
    name = raw.get("courierName") or raw.get("courier_name") or cour.get("name") or (raw.get("courier") if isinstance(raw.get("courier"), str) else None) or raw.get("name")
    total = None
    for k in ("price", "totalPrice", "total_charges", "totalCharges", "total", "charges", "rate"):
        total = _rupees(raw.get(k))
        if total is not None:
            break
    if total is None and raw.get("pricePaise") is not None:
        total = float(raw["pricePaise"]) / 100
    edd = _date(raw.get("edd") or raw.get("estimatedDeliveryDate") or raw.get("expectedDeliveryDate") or raw.get("etd") or raw.get("expected_delivery_date"))
    if not edd:
        days = raw.get("deliveryDays") or raw.get("estimatedDeliveryDays") or raw.get("estimated_delivery_days") or raw.get("tat") or raw.get("deliveryTime")
        m = re.search(r"\d+", str(days or ""))
        if m:
            edd = (datetime.now(IST).date() + timedelta(days=int(m.group()))).isoformat()
    return {"id": cid, "name": str(name or "Courier"), "total": round(total or 0.0, 2), "edd": edd}


async def courier_rates(pin: str, product: str = "catalog", qty: int = 1, amount_rupees: float = 999, cod: bool = False) -> list:
    """Couriers that can take this parcel to the pincode, cheapest first."""
    body = await np_call("POST", "serviceability", {
        "pickupPincode": int(os.environ["NIMBUSPOST_PICKUP_PINCODE"].strip()), "deliveryPincode": int(pin), "paymentMode": "cod" if cod else "prepaid",
        "packages": [parcel(product, qty)], "orderValuePaise": int(round(amount_rupees * 100)),
    })
    data = _data(body)
    raw = data if isinstance(data, list) else (data or {}).get("available") or (data or {}).get("couriers") or []
    rates = [r for r in (_rate(x) for x in raw) if r]
    return sorted(rates, key=lambda r: (r["total"], r["edd"] or "9999"))


def print_days() -> int:
    return int(os.environ.get("PRINT_DAYS", "2"))


def _add_working_days(d: date, n: int) -> date:
    while n > 0:
        d += timedelta(days=1)
        if d.weekday() != 6:  # Sundays off
            n -= 1
    return d


async def delivery_estimate(pin: str) -> dict:
    """{"serviceable": bool|None, "by": "YYYY-MM-DD"|None, "days": int|None} for the checkout. Cached 6 hours per pincode."""
    if not nimbus_ready():
        return {"serviceable": None, "by": None, "days": None}
    cached = await db.edd_cache.find_one({"pincode": pin})
    if cached and cached["at"].replace(tzinfo=timezone.utc) > datetime.now(timezone.utc) - timedelta(hours=6):
        return cached["result"]
    try:
        rates = await courier_rates(pin)
    except Exception as e:
        logger.info("serviceability %s failed: %s", pin, e)
        return {"serviceable": None, "by": None, "days": None}
    today = datetime.now(IST).date()
    dates = sorted(r["edd"] for r in rates if r["edd"])
    if dates:
        transit = max(1, (date.fromisoformat(dates[0]) - today).days)
    else:
        transit = 5 if rates else None
    by = _add_working_days(today, print_days() + transit).isoformat() if transit else None
    result = {"serviceable": bool(rates), "by": by, "days": (date.fromisoformat(by) - today).days if by else None}
    await db.edd_cache.update_one({"pincode": pin}, {"$set": {"pincode": pin, "result": result, "at": datetime.now(timezone.utc)}}, upsert=True)
    return result


def order_number(order: dict) -> str:
    """Our order number at NimbusPost (one per booking attempt: a cancelled booking can't reuse its number)."""
    n = int(order.get("np_attempts") or 0) + 1
    base = order["id"].replace("-", "")[:16].upper()
    return base if n == 1 else f"{base}-{n}"


def _digits_int(v, n: int) -> Optional[int]:
    d = re.sub(r"\D", "", str(v or ""))[-n:]
    return int(d) if len(d) == n else None


async def shipment_payload(order: dict, courier_id: Optional[str] = None) -> dict:
    import invoices  # (invoices imports this module)

    sh = order.get("shipping") or {}
    pin = str(sh.get("postal", "")).strip()
    info = await pincode_info(pin)
    product = order.get("product", "catalog")
    qty = max(1, int(order.get("qty", 1)))
    total = round(order["amount"] / 100, 2)
    price = round(order.get("unit_amount", order["amount"] / qty) / 100, 2)
    p = parcel(product, qty)
    user = await db.users.find_one({"id": order.get("user_id")}, {"email": 1}) if order.get("user_id") else None
    addr = {
        "name": (sh.get("name") or "")[:50],
        "address": (sh.get("line1") or "")[:200],
        "address_opt": (sh.get("line2") or "")[:200],
        "pincode": int(pin) if PIN_RE.match(pin) else pin,
        "city": sh.get("city") or (info or {}).get("city", ""),
        "state": state_abbr(sh.get("state") or (info or {}).get("state", "")),
        "country": "India",
        "phone": _digits_int(sh.get("phone") or order.get("phone"), 10),
    }
    email = (user or {}).get("email") or order.get("email")
    if email:
        addr["email"] = email
    payload = {
        "order_number": order_number(order),
        "order_type": "b2c",
        "payment_mode": "cod" if order.get("payment_method") == "cod" else "prepaid",
        "order_collectable_amount": total if order.get("payment_method") == "cod" else 0,
        "warehouse_id": warehouse_id(),
        "shipping_address": addr,
        "items": [{
            "name": f"{order.get('design_name', 'Apparel')} - {invoices.LABEL.get(product, 'Apparel')} ({order.get('size', '')})"[:100],
            "qty": qty, "price": price,
            "sku": (order.get("product_id") or product or "custom")[:40],
            "hsn": invoices._env(f"GST_HSN_{product.upper()}") or invoices.HSN.get(product, "6109"),
            "tax_rate": invoices.gst_rate(product, total / qty) if invoices._env("GSTIN") else 0,
            "discount_amount": max(0.0, round(price * qty - total, 2)),
        }],
        "package": {"weight": round(p["weight"] / 1000, 3), "length": p["length"], "width": p["width"], "height": p["height"]},
    }
    if courier_id:
        payload["courier_id"] = str(courier_id)
    return payload


def _courier(obj, depth: int = 0):
    """The "courier" entry wherever NimbusPost put it: a name, or an object like {"id", "name"}."""
    if depth > 4:
        return None
    if isinstance(obj, dict):
        if obj.get("courier"):
            return obj["courier"]
        for v in obj.values():
            hit = _courier(v, depth + 1) if isinstance(v, (dict, list)) else None
            if hit:
                return hit
    elif isinstance(obj, list):
        for v in obj[:5]:
            hit = _courier(v, depth + 1)
            if hit:
                return hit
    return None


async def book_shipment(order: dict, courier_id: Optional[str] = None) -> dict:
    """Creates the order at NimbusPost and books a courier in one call (POST /v2/shipments).
    Returns {awb, courier, courier_id, label, order_id, order_number, edd, tracking_url}."""
    if not warehouse_id():
        raise RuntimeError("set NIMBUSPOST_WAREHOUSE_ID (NimbusPost -> Warehouses) to book shipments")
    payload = await shipment_payload(order, courier_id)
    d = _data(await np_call("POST", "shipments", payload))
    c = _courier(d)
    courier = _find(d, "courier_name", "courierName") or (c if isinstance(c, str) else (c or {}).get("name") if isinstance(c, dict) else None)
    cid = _find(d, "courier_id", "courierId") or ((c or {}).get("id") if isinstance(c, dict) else None)
    return {
        "awb": str(_find(d, "awb", "awb_number", "awbNumber") or ""),
        "courier": str(courier or ""),
        "courier_id": str(cid or ""),
        "label": str(_find(d, "label", "label_url", "labelUrl") or ""),
        "order_id": str(_find(d, "order_id", "orderId") or ""),
        "order_number": payload["order_number"],
        "edd": _date(_find(d, "edd", "expectedDeliveryDate", "estimatedDeliveryDate")),
        "tracking_url": str(_find(d, "tracking_url", "trackingUrl", "tracking_link", "trackingLink", "buyer_tracking_link") or ""),
    }


async def label_url(order: dict) -> str:
    """A fresh link to the shipping label PDF (NimbusPost's links expire, so this is fetched when it's needed)."""
    tried = []
    for ident in (order.get("np_awb"), order.get("np_order_id")):
        if not ident or ident in tried:
            continue
        tried.append(ident)
        try:
            d = _data(await np_call("POST", "shipments/labels", {"ids": [str(ident)]}))
        except RuntimeError:
            continue
        url = _find(d, "url", "label", "labelUrl")
        if url:
            return str(url)
    raise RuntimeError("couldn't get the label")


def _scan(s: dict) -> dict:
    return {"status": s.get("status") or s.get("message") or s.get("remark"), "location": s.get("location") or s.get("city"),
            "at": s.get("event_time") or s.get("eventTime") or s.get("time") or s.get("date") or s.get("created") or s.get("timestamp")}


async def track(awb: str) -> dict:
    d = _data(await np_call("GET", f"tracking/{awb}")) or {}
    if isinstance(d, list):
        d = d[0] if d else {}
    latest = d.get("latest") if isinstance(d.get("latest"), dict) else {}
    scans = [s for s in (d.get("scans") or d.get("history") or d.get("shipment_track") or []) if isinstance(s, dict)]
    hist = [_scan(s) for s in scans]
    if all(h["at"] for h in hist):
        hist.sort(key=lambda h: str(h["at"]), reverse=True)  # newest first
    status = latest.get("shipStatus") or latest.get("status") or d.get("status") or (hist[0]["status"] if hist else "")
    edd = _date(d.get("edd") or latest.get("edd") or d.get("expectedDeliveryDate") or d.get("etd"))
    return {"status": str(status or "").lower(), "status_code": str(latest.get("statusCode") or d.get("status_code") or ""), "edd": edd, "history": hist[:30]}


async def cancel(awb: str):
    try:
        body = await np_call("POST", "shipments/cancel", {"awbs": [awb]})
    except RuntimeError as first:
        try:  # older single-AWB form
            body = await np_call("POST", "shipments/cancel", {"awb": awb})
        except RuntimeError:
            raise first
    if "CANCEL_FAILED" in json.dumps(body):
        raise RuntimeError(str(_find(body, "message", "reason") or "NimbusPost couldn't cancel this shipment"))


def our_status(np_status: str) -> Optional[str]:
    """NimbusPost / courier status words -> our order status (None = no change)."""
    s = (np_status or "").lower()
    if "rto" in s or "return" in s:
        return "rto"
    if "deliver" in s and "out for" not in s and "undeliver" not in s:
        return "delivered"
    if any(k in s for k in ("transit", "picked", "out for delivery", "shipped", "dispatch", "reached")):
        return "shipped"
    return None
