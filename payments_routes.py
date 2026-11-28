"""Razorpay server-to-server confirmations, so a paid order is never lost when the customer's browser doesn't report
back (tab closed, signal lost, app killed), plus refunds sent straight from the admin.

- Webhook  POST /api/webhooks/razorpay   (Razorpay Dashboard -> Webhooks; events: order.paid, payment.captured,
           refund.processed, refund.failed). Verified with RAZORPAY_WEBHOOK_SECRET; each event is handled once.
- Checker  every few minutes, unpaid checkouts from the last 2 days are looked up at Razorpay (catches a missed webhook).
- Refund   POST /api/admin/orders/{id}/refund  sends the money back through Razorpay for a cancelled, paid order.
"""
import asyncio
import hashlib
import hmac
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Optional

import razorpay
from fastapi import APIRouter, Header, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from core import check_pin, client_ip, db
from email_routes import email_order
from push import notify_user

router = APIRouter(prefix="/api")
logger = logging.getLogger(__name__)

CHECK_EVERY = 300  # seconds
CHECK_WINDOW = timedelta(hours=48)
CHECK_AFTER = timedelta(minutes=5)  # let the normal checkout callback / webhook arrive first


def _client() -> Optional[razorpay.Client]:
    key, secret = os.environ.get("RAZORPAY_KEY_ID"), os.environ.get("RAZORPAY_KEY_SECRET")
    return razorpay.Client(auth=(key, secret)) if key and secret else None


async def _confirm(rzp_order_id: str, payment: dict, source: str) -> str:
    """A captured payment for one of our Razorpay orders: mark the shop order or credit purchase paid (once)."""
    from imagegen_routes import fulfil_credits
    from orders_routes import fulfil_paid

    o = await db.orders.find_one({"razorpay_order_id": rzp_order_id})
    if o:
        if payment.get("amount") != o["amount"] or (payment.get("currency") or "").upper() != o["currency"]:
            await db.orders.update_one({"_id": o["_id"]}, {"$set": {"payment_mismatch": {"amount": payment.get("amount"), "currency": payment.get("currency")}}})
            logger.warning("order %s: paid amount %s %s doesn't match", o["id"], payment.get("amount"), payment.get("currency"))
            return "mismatch"
        return "paid" if await fulfil_paid(o, payment["id"], source=source) else "already"
    c = await db.credit_orders.find_one({"razorpay_order_id": rzp_order_id})
    if c:
        if payment.get("amount") != c.get("amount"):
            logger.warning("credit order %s: paid amount %s doesn't match", c.get("id"), payment.get("amount"))
            return "mismatch"
        return "paid" if await fulfil_credits(c, payment["id"], source) else "already"
    return "unknown"


async def _refund_done(refund: dict, ok: bool):
    o = await db.orders.find_one({"payment_id": refund.get("payment_id")})
    if not o:
        return
    now = datetime.now(timezone.utc).isoformat()
    if ok:
        r = await db.orders.update_one({"_id": o["_id"], "refund_due": True}, {"$set": {"refund_due": False, "refunded_at": now, "refund_id": refund.get("id"), "refund_status": "processed"}})
        if r.modified_count:
            await notify_user(o["user_id"], "Refund issued", f"Your refund for {o['design_name']} is on its way.", {"url": "/orders"})
            await email_order(o, "refunded")
    else:
        await db.orders.update_one({"_id": o["_id"]}, {"$set": {"refund_status": "failed", "refund_id": refund.get("id")}})


@router.post("/webhooks/razorpay")
async def razorpay_webhook(request: Request, x_razorpay_signature: Optional[str] = Header(None), x_razorpay_event_id: Optional[str] = Header(None)):
    secret = os.environ.get("RAZORPAY_WEBHOOK_SECRET", "")
    raw = await request.body()  # the signature covers the exact bytes Razorpay sent
    if not secret:
        raise HTTPException(503, "Webhook not configured")
    expected = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    if not x_razorpay_signature or not hmac.compare_digest(expected, x_razorpay_signature):
        raise HTTPException(400, "Bad signature")
    event = json.loads(raw)
    if x_razorpay_event_id:  # Razorpay retries; handle each event once
        if await db.webhook_events.find_one({"id": x_razorpay_event_id}):
            return {"ok": True, "duplicate": True}
        await db.webhook_events.insert_one({"id": x_razorpay_event_id, "source": "razorpay", "at": datetime.now(timezone.utc)})
    kind = event.get("event", "")
    payload = event.get("payload", {})
    result = "ignored"
    if kind in ("order.paid", "payment.captured"):
        p = (payload.get("payment") or {}).get("entity") or {}
        if p.get("order_id") and p.get("status") == "captured":
            result = await _confirm(p["order_id"], p, "webhook")
    elif kind in ("refund.processed", "refund.failed"):
        await _refund_done((payload.get("refund") or {}).get("entity") or {}, kind == "refund.processed")
        result = kind
    logger.info("razorpay webhook %s -> %s", kind, result)
    return {"ok": True, "result": result}


async def check_unconfirmed(now: Optional[datetime] = None) -> int:
    """Asks Razorpay about recent unpaid checkouts. Each is looked at again at most every 15 minutes."""
    rzp = _client()
    if not rzp:
        return 0
    now = now or datetime.now(timezone.utc)
    window = {"$gte": (now - CHECK_WINDOW).isoformat(), "$lte": (now - CHECK_AFTER).isoformat()}
    stale = (now - timedelta(minutes=15)).isoformat()
    fixed = 0
    for coll in ("orders", "credit_orders"):
        docs = await db[coll].find(
            {"status": "created", "created_at": window, "razorpay_order_id": {"$exists": True},
             "$or": [{"pay_checked_at": {"$exists": False}}, {"pay_checked_at": {"$lt": stale}}]},
            {"razorpay_order_id": 1},
        ).limit(50).to_list(50)
        for d in docs:
            await db[coll].update_one({"_id": d["_id"]}, {"$set": {"pay_checked_at": now.isoformat()}})
            try:
                res = await run_in_threadpool(rzp.order.payments, d["razorpay_order_id"])
            except Exception as e:
                logger.info("payment check %s failed: %s", d["razorpay_order_id"], e)
                continue
            for p in res.get("items", []):
                if p.get("status") == "captured" and await _confirm(d["razorpay_order_id"], p, "checker") == "paid":
                    fixed += 1
                    break
    if fixed:
        logger.warning("payment checker confirmed %d paid order(s) the checkout never reported", fixed)
    return fixed


async def run_forever():
    await asyncio.sleep(60)
    while True:
        try:
            await check_unconfirmed()
        except Exception as e:
            logger.warning("payment checker failed: %s", e)
        await asyncio.sleep(CHECK_EVERY)


@router.post("/admin/orders/{oid}/refund")
async def refund_order(oid: str, request: Request, x_admin_pin: Optional[str] = Header(None)):
    """Sends the full payment back to the customer through Razorpay (cancelled orders with a refund due)."""
    check_pin(x_admin_pin, client_ip(request))
    o = await db.orders.find_one({"id": oid})
    if not o or o.get("status") != "cancelled" or not o.get("refund_due"):
        raise HTTPException(404, "No refund is due for this order")
    if not o.get("payment_id"):
        raise HTTPException(400, "This order has no payment to refund")
    if o.get("refund_status") == "pending":
        raise HTTPException(409, "A refund is already being processed")
    rzp = _client()
    if not rzp:
        raise HTTPException(503, "Razorpay isn't configured")
    try:
        ref = await run_in_threadpool(rzp.payment.refund, o["payment_id"], {"amount": o["amount"], "speed": "normal", "notes": {"order": oid}})
    except Exception as e:
        logger.warning("refund for %s failed: %s", oid, e)
        raise HTTPException(502, f"Razorpay refused the refund: {getattr(e, 'args', [str(e)])[0]}")
    now = datetime.now(timezone.utc).isoformat()
    await db.orders.update_one({"_id": o["_id"]}, {"$set": {"refund_id": ref.get("id"), "refund_status": ref.get("status", "pending"), "refund_requested_at": now}})
    if ref.get("status") == "processed":
        await _refund_done({**ref, "payment_id": o["payment_id"]}, True)
    from orders_routes import _public

    return _public(await db.orders.find_one({"_id": o["_id"]}))


async def ensure_indexes():
    await db.webhook_events.create_index("id", unique=True)
    await db.webhook_events.create_index("at", expireAfterSeconds=30 * 86400)
