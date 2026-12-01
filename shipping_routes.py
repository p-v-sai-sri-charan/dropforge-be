"""Shipping endpoints: pincode lookup + delivery estimate for the checkout, NimbusPost shipment booking for the admin,
tracking for customers, and NimbusPost's status webhook (with a periodic check as a backup)."""
import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from pydantic import BaseModel, Field

import shipping
from core import check_pin, client_ip, current_user, db, is_admin_phone

router = APIRouter(prefix="/api")
logger = logging.getLogger(__name__)
SYNC_EVERY = 2 * 3600  # seconds between tracking checks for open shipments


@router.get("/shipping/pincode/{pin}")
async def pincode(pin: str):
    """Area names, city and state for an Indian pincode, plus when an order placed now would arrive."""
    pin = pin.strip()
    if not shipping.PIN_RE.match(pin):
        raise HTTPException(400, "Enter a 6-digit pincode")
    info = await shipping.pincode_info(pin)
    if not info:
        raise HTTPException(404, "We couldn't find that pincode")
    eta = await shipping.delivery_estimate(pin)
    return {k: info.get(k) for k in ("pincode", "city", "district", "state", "areas")} | eta


# ---------------------------------------------------------------- admin
def _ready():
    if not shipping.nimbus_ready():
        raise HTTPException(503, "NimbusPost isn't set up: add NIMBUSPOST_API_KEY, NIMBUSPOST_API_SECRET, NIMBUSPOST_WAREHOUSE_ID and NIMBUSPOST_PICKUP_PINCODE")


async def _order(oid: str) -> dict:
    o = await db.orders.find_one({"id": oid})
    if not o:
        raise HTTPException(404, "Order not found")
    return o


@router.get("/admin/orders/{oid}/couriers")
async def couriers(oid: str, request: Request, x_admin_pin: Optional[str] = Header(None)):
    """Courier options for this parcel, cheapest first, with each one's expected delivery date."""
    check_pin(x_admin_pin, client_ip(request))
    _ready()
    o = await _order(oid)
    pin = str((o.get("shipping") or {}).get("postal", "")).strip()
    try:
        return await shipping.courier_rates(pin, o.get("product", "catalog"), o.get("qty", 1), o["amount"] / 100, cod=o.get("payment_method") == "cod")
    except RuntimeError as e:
        raise HTTPException(502, f"NimbusPost: {e}")


class ShipIn(BaseModel):
    courier_id: Optional[str] = Field(default=None, max_length=20)  # empty = NimbusPost picks the best courier


@router.post("/admin/orders/{oid}/ship")
async def book(oid: str, body: ShipIn, request: Request, x_admin_pin: Optional[str] = Header(None)):
    """Books the courier on NimbusPost: gets the AWB and the shipping label. The order moves to "shipped" (and the
    customer is told) once the courier picks it up."""
    check_pin(x_admin_pin, client_ip(request))
    _ready()
    o = await _order(oid)
    if o["status"] not in ("paid", "printed"):
        raise HTTPException(400, "Only paid or printed orders can be booked")
    if o.get("np_awb"):
        raise HTTPException(409, "This order already has a shipment. Cancel it first to book again")
    try:
        s = await shipping.book_shipment(o, body.courier_id)
    except RuntimeError as e:
        raise HTTPException(502, f"NimbusPost: {e}")
    if not s["awb"]:
        raise HTTPException(502, "NimbusPost didn't return an AWB number")
    fields = {"np_awb": s["awb"], "np_order_id": s["order_id"], "np_order_number": s["order_number"], "np_label": s["label"], "np_status": "booked",
              "courier": s["courier"], "tracking_number": s["awb"], "np_booked_at": datetime.now(timezone.utc).isoformat()}
    if s["edd"]:
        fields["np_edd"] = s["edd"]
    if os.environ.get("TRACKING_URL"):  # your own branded tracking page, e.g. https://track.dropforge.in/{awb}
        fields["tracking_url"] = os.environ["TRACKING_URL"].replace("{awb}", s["awb"])
    elif s["tracking_url"]:
        fields["tracking_url"] = s["tracking_url"]
    await db.orders.update_one({"id": oid}, {"$set": fields, "$inc": {"np_attempts": 1}})
    from orders_routes import _public

    return _public(await db.orders.find_one({"id": oid}))


@router.get("/admin/orders/{oid}/label")
async def label(oid: str, request: Request, x_admin_pin: Optional[str] = Header(None)):
    """A fresh link to the shipping label PDF (NimbusPost's label links expire)."""
    check_pin(x_admin_pin, client_ip(request))
    _ready()
    o = await _order(oid)
    if not o.get("np_awb"):
        raise HTTPException(404, "No shipment booked for this order")
    try:
        return {"url": await shipping.label_url(o)}
    except RuntimeError as e:
        if o.get("np_label"):
            return {"url": o["np_label"]}
        raise HTTPException(502, f"NimbusPost: {e}")


@router.post("/admin/orders/{oid}/ship/cancel")
async def cancel_booking(oid: str, request: Request, x_admin_pin: Optional[str] = Header(None)):
    check_pin(x_admin_pin, client_ip(request))
    _ready()
    o = await _order(oid)
    if not o.get("np_awb"):
        raise HTTPException(404, "No shipment to cancel")
    if o["status"] in ("shipped", "delivered"):
        raise HTTPException(400, "The courier already has this parcel")
    try:
        await shipping.cancel(o["np_awb"])
    except RuntimeError as e:
        raise HTTPException(502, f"NimbusPost: {e}")
    await db.orders.update_one({"id": oid}, {"$unset": {"np_awb": "", "np_order_id": "", "np_order_number": "", "np_label": "", "np_status": "", "np_edd": "",
                                                        "tracking_number": "", "tracking_url": "", "courier": ""}})
    from orders_routes import _public

    return _public(await db.orders.find_one({"id": oid}))


# ---------------------------------------------------------------- status updates
async def apply_update(o: dict, np_status: str, edd: Optional[str] = None, history: Optional[list] = None, rto_awb: Optional[str] = None) -> Optional[str]:
    """Records the courier's latest status and moves the order forward when it means shipped / delivered."""
    from orders_routes import FLOW, change_status

    patch = {"np_status": np_status, "np_updated_at": datetime.now(timezone.utc).isoformat()}
    if edd:
        patch["np_edd"] = edd
    if history:
        patch["np_history"] = history[:30]
    if rto_awb:
        patch["np_rto_awb"] = rto_awb
    ours = shipping.our_status(np_status)
    if ours == "rto":
        patch["np_rto"] = True
    await db.orders.update_one({"_id": o["_id"]}, {"$set": patch})
    if ours in ("shipped", "delivered") and o["status"] in FLOW and FLOW.index(ours) > FLOW.index(o["status"]):
        if ours == "delivered" and o["status"] in ("paid", "printed"):  # never saw "shipped": go through it quietly
            await db.orders.update_one({"_id": o["_id"]}, {"$set": {"status": "shipped"}, "$push": {"history": {"status": "shipped", "at": patch["np_updated_at"]}}})
        await change_status(await db.orders.find_one({"_id": o["_id"]}), ours)
        return ours
    return None


def _signed_ok(headers, raw: bytes) -> bool:
    """NimbusPost signs each delivery with the subscription secret: x-nimbus-signature = "sha256=" + hex HMAC-SHA256 of the
    raw body (Legacy format: X-Hmac-SHA256 = base64 of the same HMAC)."""
    secret = os.environ.get("NIMBUSPOST_WEBHOOK_SECRET", "").strip()
    if not secret:
        return False
    mac = hmac.new(secret.encode(), raw, hashlib.sha256)
    sig = (headers.get("x-nimbus-signature") or "").strip()
    if sig:
        return hmac.compare_digest(sig.lower(), "sha256=" + mac.hexdigest())
    legacy = (headers.get("x-hmac-sha256") or "").strip()
    return bool(legacy) and hmac.compare_digest(legacy, base64.b64encode(mac.digest()).decode())


@router.post("/webhooks/nimbuspost")
async def nimbus_webhook(request: Request, key: str = Query("")):
    """NimbusPost -> Settings -> Webhooks (format v2, events tracking.updated + order.updated):
    https://<api>/api/webhooks/nimbuspost, with the subscription secret in NIMBUSPOST_WEBHOOK_SECRET.
    (Without a secret, ?key=<NIMBUSPOST_WEBHOOK_KEY> on the URL is accepted instead.)"""
    raw = await request.body()
    old_key = os.environ.get("NIMBUSPOST_WEBHOOK_KEY", "")
    if not (_signed_ok(request.headers, raw) or (old_key and key and hmac.compare_digest(key, old_key))):
        raise HTTPException(401, "Bad signature")
    try:
        p = json.loads(raw or b"{}")
    except ValueError:
        raise HTTPException(400, "Not JSON")
    if not isinstance(p, dict):
        return {"ok": True, "result": "ignored"}
    delivery = (request.headers.get("x-nimbus-delivery") or "").strip()[:100]
    if delivery.startswith("test_"):
        return {"ok": True, "result": "test received"}
    if not delivery:  # Legacy format: no delivery ID, so dedupe on AWB + time + status
        delivery = "|".join(str(p.get(k) or "") for k in ("awb_number", "event_time", "status_code", "status"))
    if await db.np_deliveries.find_one({"_id": delivery}):
        return {"ok": True, "result": "duplicate"}

    awb = str(p.get("awb_number") or p.get("awb") or "").strip()
    o = await db.orders.find_one({"np_awb": awb}) if awb else None
    if not o:  # order.updated, or a courier reassigned from the NimbusPost panel: match on our order number
        num, nid = str(p.get("order_number") or "").strip(), str(p.get("order_id") or "").strip()
        q = [x for x in ({"np_order_number": num} if num else None, {"np_order_id": nid} if nid else None) if x]
        o = await db.orders.find_one({"$or": q}) if q else None
        if o and awb and awb != o.get("np_awb"):
            new = {"np_awb": awb, "tracking_number": awb}
            if p.get("courier_name"):
                new["courier"] = p["courier_name"]
            await db.orders.update_one({"_id": o["_id"]}, {"$set": new})
            o = {**o, **new}
    if not o:
        return {"ok": True, "result": "unknown order"}
    status = str(p.get("status") or "").strip()
    moved = None
    if status:
        event = {"status": p.get("message") or status, "location": p.get("location") or None, "at": p.get("event_time") or None}
        hist = [event] + [h for h in (o.get("np_history") or []) if h != event]
        moved = await apply_update(o, status, shipping._date(p.get("edd")), hist, p.get("rto_awb") or None)
    elif p.get("edd"):
        await db.orders.update_one({"_id": o["_id"]}, {"$set": {"np_edd": shipping._date(p["edd"])}})
    await db.np_deliveries.update_one({"_id": delivery}, {"$set": {"at": datetime.now(timezone.utc)}}, upsert=True)
    return {"ok": True, "result": moved or "recorded"}


async def sync_open_shipments() -> int:
    """Backup for missed webhooks: checks tracking for booked parcels that aren't delivered yet."""
    if not shipping.nimbus_ready():
        return 0
    since = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    moved = 0
    async for o in db.orders.find({"np_awb": {"$exists": True}, "status": {"$in": ["paid", "printed", "shipped"]}, "np_booked_at": {"$gte": since}}).limit(200):
        try:
            t = await shipping.track(o["np_awb"])
        except Exception as e:
            logger.info("tracking %s failed: %s", o["np_awb"], e)
            continue
        if t["status"] and await apply_update(o, t["status"], t["edd"], t["history"]):
            moved += 1
        await asyncio.sleep(0.2)  # NimbusPost allows 10 requests/second
    return moved


async def run_forever():
    await asyncio.sleep(120)
    while True:
        try:
            await sync_open_shipments()
        except Exception as e:
            logger.warning("shipment sync failed: %s", e)
        await asyncio.sleep(SYNC_EVERY)


# ---------------------------------------------------------------- customer
@router.get("/orders/{oid}/tracking")
async def order_tracking(oid: str, user: dict = Depends(current_user)):
    """Courier timeline for the customer's own order (refreshed at most every 30 minutes)."""
    o = await db.orders.find_one({"id": oid})
    if not o or (o["user_id"] != user["id"] and not is_admin_phone(user.get("phone"))):
        raise HTTPException(404, "Order not found")
    if not o.get("np_awb"):
        return {"status": o["status"], "history": [], "edd": None, "awb": o.get("tracking_number")}
    fresh = o.get("np_updated_at", "") >= (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()
    if not fresh and shipping.nimbus_ready():
        try:
            t = await shipping.track(o["np_awb"])
            await apply_update(o, t["status"], t["edd"], t["history"])
            o = await db.orders.find_one({"id": oid})
        except Exception as e:
            logger.info("tracking %s failed: %s", o["np_awb"], e)
    return {"status": o["status"], "courier": o.get("courier"), "awb": o["np_awb"], "edd": o.get("np_edd"), "courier_status": o.get("np_status"),
            "history": o.get("np_history", [])}


async def ensure_indexes():
    await db.pincodes.create_index("pincode", unique=True)
    await db.edd_cache.create_index("pincode", unique=True)
    await db.edd_cache.create_index("at", expireAfterSeconds=24 * 3600)
    await db.orders.create_index("np_awb", sparse=True)
    await db.orders.create_index("np_order_number", sparse=True)
    await db.np_deliveries.create_index("at", expireAfterSeconds=10 * 24 * 3600)  # NimbusPost retries for up to 7 days
