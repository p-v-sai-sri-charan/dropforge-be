"""Shipping endpoints: pincode lookup + delivery estimate for the checkout, NimbusPost shipment booking for the admin,
tracking for customers, and NimbusPost's status webhook (with a periodic check as a backup)."""
import asyncio
import hmac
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
        raise HTTPException(503, "NimbusPost isn't set up: add NIMBUSPOST_API_KEY + NIMBUSPOST_API_SECRET (or NIMBUSPOST_EMAIL + NIMBUSPOST_PASSWORD) and NIMBUSPOST_PICKUP_PINCODE (plus NIMBUSPOST_WAREHOUSE_ID or the NIMBUSPOST_PICKUP_* address)")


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
        return await shipping.courier_rates(pin, o.get("product", "catalog"), o.get("qty", 1), o["amount"] / 100)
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
    fields = {"np_awb": s["awb"], "np_shipment_id": s["shipment_id"], "np_label": s["label"], "np_status": "booked",
              "courier": s["courier"], "tracking_number": s["awb"], "np_booked_at": datetime.now(timezone.utc).isoformat()}
    if os.environ.get("TRACKING_URL"):  # e.g. https://dropforge.shiprocket.co/tracking/{awb} or your NimbusPost branded page
        fields["tracking_url"] = os.environ["TRACKING_URL"].replace("{awb}", s["awb"])
    await db.orders.update_one({"id": oid}, {"$set": fields})
    from orders_routes import _public

    return _public(await db.orders.find_one({"id": oid}))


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
    await db.orders.update_one({"id": oid}, {"$unset": {"np_awb": "", "np_shipment_id": "", "np_label": "", "np_status": "", "tracking_number": "", "tracking_url": "", "courier": ""}})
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


@router.post("/webhooks/nimbuspost")
async def nimbus_webhook(request: Request, key: str = Query("")):
    """NimbusPost -> Settings -> Webhooks: https://<api>/api/webhooks/nimbuspost?key=<NIMBUSPOST_WEBHOOK_KEY>"""
    secret = os.environ.get("NIMBUSPOST_WEBHOOK_KEY", "")
    if not secret or not hmac.compare_digest(key, secret):
        raise HTTPException(403, "Bad key")
    p = await request.json()
    awb = str(p.get("awb_number") or p.get("awb") or "").strip()
    o = await db.orders.find_one({"np_awb": awb}) if awb else None
    if not o:
        return {"ok": True, "result": "unknown awb"}
    hist = p.get("history") if isinstance(p.get("history"), list) else None
    moved = await apply_update(o, str(p.get("status") or ""), shipping._date(p.get("edd")), hist, p.get("rto_awb"))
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
