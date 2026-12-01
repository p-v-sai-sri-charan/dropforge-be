"""Shipping inside India.

Pincodes  - city / district / state / local areas from India Post's public pincode data (api.postalpincode.in),
            cached in the database forever (pincodes rarely change).
NimbusPost - courier aggregator (api.nimbuspost.com/v1): serviceability + courier rates + expected delivery date,
            shipment booking (AWB + label), tracking, cancellation. Login with the NimbusPost account email/password;
            the token is cached. Everything is optional: without NIMBUSPOST_* settings the shop works as before.

Delivery estimate shown to customers = the fastest courier's expected date for that pincode (cached 6 h)
+ PRINT_DAYS, because every order is printed after it's placed.
"""
import logging
import os
import re
import time
from datetime import date, datetime, timedelta, timezone
from typing import Optional

import httpx

from core import IST, db

logger = logging.getLogger(__name__)

NP_URL = "https://api.nimbuspost.com/v1/"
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


def state_code(state: Optional[str]) -> Optional[str]:
    s = re.sub(r"\s+", " ", (state or "").lower().replace("&", "and")).strip()
    s = {"orissa": "odisha", "pondicherry": "puducherry", "nct of delhi": "delhi", "the dadra and nagar haveli and daman and diu": "dadra and nagar haveli and daman and diu"}.get(s, s)
    return STATE_CODES.get(s)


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


# ---------------------------------------------------------------- NimbusPost client
def _creds() -> tuple:
    """(login, password, api_key). NimbusPost hands out either an API user (email + password, used to log in) or an
    API key + secret; NIMBUSPOST_API_KEY / NIMBUSPOST_API_SECRET are accepted as well as NIMBUSPOST_EMAIL / _PASSWORD."""
    e = os.environ
    key, secret = e.get("NIMBUSPOST_API_KEY", "").strip(), e.get("NIMBUSPOST_API_SECRET", "").strip()
    login = e.get("NIMBUSPOST_EMAIL", "").strip() or key
    password = e.get("NIMBUSPOST_PASSWORD", "").strip() or secret
    return (login if password else ""), password, key


def nimbus_ready() -> bool:
    login, password, key = _creds()
    return bool((login and password) or key) and bool(os.environ.get("NIMBUSPOST_PICKUP_PINCODE"))


_token: dict = {"value": None, "at": 0.0}
_mode: dict = {"value": None}  # "login" (Bearer token) or "key" (NP-API-KEY header), whichever NimbusPost accepted


async def _login(http: httpx.AsyncClient) -> str:
    if _token["value"] and time.time() - _token["at"] < 50 * 60:
        return _token["value"]
    login, password, _ = _creds()
    r = await http.post(NP_URL + "users/login", json={"email": login, "password": password})
    try:
        body = r.json()
    except Exception:
        body = {}
    if not body.get("status"):
        raise RuntimeError(f"NimbusPost login failed: {body.get('message', r.status_code)}")
    tok = body["data"]["token"] if isinstance(body.get("data"), dict) else body.get("data")
    _token.update(value=tok, at=time.time())
    return tok


async def _auth_headers(http: httpx.AsyncClient) -> dict:
    login, password, key = _creds()
    if _mode["value"] != "key" and login and password:
        try:
            tok = await _login(http)
            _mode["value"] = "login"
            return {"Authorization": f"Bearer {tok}"}
        except RuntimeError:
            if not key:
                raise
    if not key:
        raise RuntimeError("NimbusPost credentials are missing")
    _mode["value"] = "key"  # API key accounts: the key goes in a header on every call, no login step
    return {"NP-API-KEY": key}


async def np_call(method: str, path: str, payload: Optional[dict] = None) -> dict:
    """One NimbusPost API call. Returns the parsed body; raises RuntimeError with NimbusPost's own message on failure."""
    async with httpx.AsyncClient(timeout=30) as http:
        for attempt in (1, 2):
            auth = await _auth_headers(http)
            r = await http.request(method, NP_URL + path, json=payload, headers={**auth, "Content-Type": "application/json"})
            if r.status_code == 401 and attempt == 1:  # expired token (or the other kind of credentials): try again once
                _token["value"] = None
                _mode["value"] = "key" if _mode["value"] == "login" and _creds()[2] else None
                continue
            try:
                body = r.json()
            except Exception:
                raise RuntimeError(f"NimbusPost HTTP {r.status_code}")
            if not body.get("status"):
                msg = body.get("message") or body.get("msg") or f"HTTP {r.status_code}"
                if isinstance(body.get("data"), dict):  # field-level validation errors
                    extra = [str(v[0] if isinstance(v, list) else v) for v in body["data"].values()]
                    msg = f"{msg}: {'; '.join(extra)}" if extra else msg
                raise RuntimeError(str(msg))
            return body
    raise RuntimeError("NimbusPost login failed")


def parcel(product: str, qty: int = 1) -> dict:
    custom = os.environ.get(f"NIMBUSPOST_PARCEL_{product.upper()}")
    w, l, b, h = [int(x) for x in custom.split(",")] if custom else PARCELS.get(product, PARCELS["catalog"])
    return {"weight": w * max(1, qty), "length": l, "breadth": b, "height": h * max(1, min(qty, 4))}


def _date(v) -> Optional[str]:
    """Courier dates come as '2026-12-03', '2026-12-03 18:00:00', '03-12-2026', 'Dec 03, 2026'... -> 'YYYY-MM-DD'."""
    if not v:
        return None
    s = str(v).strip()
    for cand in (s, s[:19], s[:10]):
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%b %d, %Y", "%d %b %Y", "%d %B %Y", "%B %d, %Y"):
            try:
                return datetime.strptime(cand, fmt).date().isoformat()
            except ValueError:
                continue
    return None


def _rate(raw: dict) -> Optional[dict]:
    cid = str(raw.get("id") or raw.get("courier_id") or "").strip()
    if not cid:
        return None
    freight = float(raw.get("freight_charges") or 0)
    cod = float(raw.get("cod_charges") or 0)
    edd = _date(raw.get("edd") or raw.get("etd") or raw.get("expected_delivery_date"))
    if not edd and str(raw.get("estimated_delivery_days") or "").isdigit():
        edd = (datetime.now(IST).date() + timedelta(days=int(raw["estimated_delivery_days"]))).isoformat()
    return {"id": cid, "name": str(raw.get("name") or raw.get("courier_name") or "Courier"), "total": float(raw.get("total_charges") or freight + cod),
            "edd": edd}


async def courier_rates(pin: str, product: str = "catalog", qty: int = 1, amount_rupees: float = 999) -> list:
    body = await np_call("POST", "courier/serviceability", {
        "origin": os.environ["NIMBUSPOST_PICKUP_PINCODE"], "destination": pin, "payment_type": "prepaid", "order_amount": round(amount_rupees, 2),
        **parcel(product, qty),
    })
    data = body.get("data")
    rates = [r for r in (_rate(x) for x in (data if isinstance(data, list) else (data or {}).get("couriers", []) or [])) if r]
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


def _pickup() -> dict:
    e = os.environ
    return {
        "warehouse_name": e.get("NIMBUSPOST_PICKUP_WAREHOUSE") or e.get("NIMBUSPOST_PICKUP_NAME", "DropForge"),
        "name": e.get("NIMBUSPOST_PICKUP_NAME", "DropForge"),
        "address": e.get("NIMBUSPOST_PICKUP_ADDRESS", ""),
        "address_2": e.get("NIMBUSPOST_PICKUP_ADDRESS2", ""),
        "city": e.get("NIMBUSPOST_PICKUP_CITY", ""),
        "state": e.get("NIMBUSPOST_PICKUP_STATE", ""),
        "pincode": e.get("NIMBUSPOST_PICKUP_PINCODE", ""),
        "phone": re.sub(r"\D", "", e.get("NIMBUSPOST_PICKUP_PHONE", ""))[-10:],
    }


def _pickup_fields() -> dict:
    """Where the courier collects the parcel: the warehouse saved in NimbusPost (NIMBUSPOST_WAREHOUSE_ID), or the
    full pickup address from the NIMBUSPOST_PICKUP_* variables. With a warehouse ID the address isn't sent."""
    wid = os.environ.get("NIMBUSPOST_WAREHOUSE_ID", "").strip()
    if wid:
        return {"warehouse_id": wid}
    return {"pickup": _pickup()}


async def book_shipment(order: dict, courier_id: Optional[str] = None) -> dict:
    """Creates the NimbusPost shipment for a paid order. Returns {awb, courier, courier_id, label, shipment_id}."""
    sh = order.get("shipping") or {}
    info = await pincode_info(str(sh.get("postal", "")).strip())
    rupees = round(order["amount"] / 100, 2)
    payload = {
        "order_number": order["id"][:20],
        "shipping_charges": 0, "discount": 0, "cod_charges": 0,
        "payment_type": "prepaid",
        "order_amount": rupees,
        **{f"package_{k}": v for k, v in parcel(order.get("product", "catalog"), order.get("qty", 1)).items()},
        "consignee": {
            "name": sh.get("name", "")[:50],
            "address": sh.get("line1", "")[:200],
            "address_2": sh.get("line2", "")[:200],
            "city": sh.get("city") or (info or {}).get("city", ""),
            "state": sh.get("state") or (info or {}).get("state", ""),
            "pincode": sh.get("postal", ""),
            "phone": re.sub(r"\D", "", sh.get("phone") or order.get("phone", ""))[-10:],
        },
        **_pickup_fields(),
        "order_items": [{"name": f"{order.get('design_name', 'Apparel')} ({order.get('size', '')})"[:100], "qty": str(order.get("qty", 1)),
                         "price": str(round(rupees / max(1, order.get("qty", 1)), 2)), "sku": (order.get("product_id") or order.get("product") or "custom")[:40]}],
    }
    if courier_id:
        payload["courier_id"] = str(courier_id)
    d = (await np_call("POST", "shipments", payload)).get("data") or {}
    return {"awb": str(d.get("awb_number") or d.get("awb") or ""), "courier": d.get("courier_name") or "", "courier_id": str(d.get("courier_id") or ""),
            "label": d.get("label") or "", "shipment_id": str(d.get("shipment_id") or "")}


async def track(awb: str) -> dict:
    d = (await np_call("GET", f"shipments/track/{awb}")).get("data") or {}
    hist = d.get("history") or d.get("shipment_track") or []
    return {"status": str(d.get("status") or (hist[0].get("status") if hist else "") or "").lower(), "edd": _date(d.get("edd") or d.get("etd")),
            "history": [{"status": h.get("status") or h.get("message"), "location": h.get("location"), "at": h.get("event_time") or h.get("date")} for h in hist][:30]}


async def cancel(awb: str):
    await np_call("POST", "shipments/cancel", {"awb": awb})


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
