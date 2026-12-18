"""Orders + Razorpay Standard Checkout (server-side pricing, signature verification)."""
import asyncio
import hashlib
import hmac
import logging
import os
import uuid
from datetime import datetime, timezone
import re
from typing import Literal, Optional

import razorpay
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from config_store import LABELS, load_config
from core import check_pin, client_ip, current_user, db, is_admin_phone, ist_day
from email_routes import email_order
from push import notify_user
from tracking_routes import Attribution

router = APIRouter(prefix="/api")
logger = logging.getLogger(__name__)


def payments_enabled() -> bool:
    return bool(os.environ.get("RAZORPAY_KEY_ID") and os.environ.get("RAZORPAY_KEY_SECRET"))


class Shipping(BaseModel):
    name: str = Field(min_length=2, max_length=80)
    phone: str = Field(min_length=6, max_length=20)
    line1: str = Field(min_length=3, max_length=200)
    line2: str = Field(default="", max_length=120)  # area / locality (India: picked from the pincode's post offices)
    city: str = Field(min_length=2, max_length=80)
    state: str = Field(default="", max_length=60)
    postal: str = Field(min_length=3, max_length=12)
    country: str = Field(min_length=2, max_length=56)


class OrderIn(BaseModel):
    design_id: Optional[str] = None
    product_id: Optional[str] = None
    share_slug: Optional[str] = None
    size: str
    qty: int = Field(ge=1, le=20)
    currency: Literal["INR", "USD", "GBP", "EUR", "AED"]
    discount_code: Optional[str] = Field(default=None, max_length=20)
    shipping: Optional[Shipping] = None
    attribution: Optional[Attribution] = None  # campaign / link the customer came from (promotion tracking)
    payment_method: Literal["online", "cod"] = "online"  # cod = cash on delivery (India only, when the admin allows it)
    color: Optional[str] = Field(default=None, max_length=7)  # shop products sold in several colours: the one picked


PAID_STATES = ["paid", "printed", "shipped", "delivered"]
STATUSES = ["created", "paid", "printed", "shipped", "delivered", "cancelled"]


async def resolve_item(user: dict, body: OrderIn) -> dict:
    """Server-side source of truth for what is bought and its unit price (minor units)."""
    cfg = await load_config()
    if body.product_id:
        p = await db.catalog_products.find_one({"id": body.product_id, "status": "active"}, {"_id": 0})
        if not p:
            raise HTTPException(404, "Product not found")
        if p.get("creator_id"):
            from store_routes import creators_on

            if not await creators_on():
                raise HTTPException(404, "Product not found")
        price = p["prices"].get(body.currency)
        if not price:
            raise HTTPException(400, f"This product isn't sold in {body.currency}")
        left = p["stock"].get(body.size)
        if left is None:
            raise HTTPException(400, "Pick a valid size")
        if left < body.qty:
            raise HTTPException(400, f"Only {left} left in size {body.size}" if left else f"Size {body.size} is sold out")
        color, color_name, photo = None, None, (p["photos"] or [None])[0]
        if p.get("colors"):
            v = next((c for c in p["colors"] if c["hex"].upper() == (body.color or "").upper()), None)
            if not v:
                raise HTTPException(400, "Pick a colour")
            color, color_name = v["hex"], v["name"]
            photo = (v.get("photos") or [photo])[0]
        return {"kind": "catalog", "product_id": p["id"], "creator_id": p.get("creator_id"), "name": p["name"], "product": "catalog",
                "color": color, "color_name": color_name, "photo": photo, "unit": int(round(price * 100)), "snapshot": p}
    if body.share_slug:
        sh = await db.shares.find_one({"slug": body.share_slug}, {"_id": 0})
        if not sh:
            raise HTTPException(404, "Shared design not found")
        design = sh["design"]
    else:
        design = await db.designs.find_one({"id": body.design_id, "user_id": user["id"]}, {"_id": 0, "user_id": 0})
        if not design:
            raise HTTPException(404, "Save the design to your account first")
    product = design.get("product", "tee")
    if body.size not in cfg.products[product].sizes:
        raise HTTPException(400, "Pick a valid size")
    from config_store import design_price

    unit = design_price(cfg.products[product], design, body.currency)
    if design.get("source_product"):  # a copy of a shop product ("Customise this design") costs at least the product itself
        sp = await db.catalog_products.find_one({"id": design["source_product"], "creator_id": None}, {"_id": 0, "prices": 1})
        unit = max(unit, float(((sp or {}).get("prices") or {}).get(body.currency) or 0))
    return {"kind": "share" if body.share_slug else "custom", "design_id": design["id"], "name": design["name"], "product": product,
            "color": design["color"], "photo": design.get("thumb"), "unit": int(round(unit * 100)), "snapshot": design}


async def check_market(body: OrderIn, store):
    """Only currencies the admin has switched on; INR orders ship within India only."""
    if body.currency not in store.currencies:
        raise HTTPException(400, f"Prices in {body.currency} aren't available. Prices are in {store.currencies[0]}.")
    if body.shipping and body.currency == "INR" and body.shipping.country.strip().lower() not in ("india", "in"):
        raise HTTPException(400, "We currently ship within India only")


async def quote_for(user: dict, body: OrderIn) -> dict:
    from store_routes import find_discount, load_store

    store = await load_store()
    await check_market(body, store)
    item = await resolve_item(user, body)
    subtotal = item["unit"] * body.qty
    pct, label, code_error = 0.0, None, None
    if store.first_order_pct > 0 and not await db.orders.find_one({"user_id": user["id"], "status": {"$in": PAID_STATES}}, {"_id": 1}):
        pct, label = store.first_order_pct, "FIRST ORDER"
    if body.discount_code and body.discount_code.strip():
        try:
            d = await find_discount(body.discount_code, user, item)
            if d["percent"] > pct:
                pct, label = d["percent"], d["code"]
        except HTTPException as e:
            code_error = e.detail
    discount = int(round(subtotal * pct / 100))
    total = max(100, subtotal - discount)
    cod_fee, cod_error = 0, None
    if body.payment_method == "cod":
        cod_error = await cod_problem(user, body, store, total)
        if not cod_error:
            cod_fee = int(round(store.cod_fee * 100))
    return {"item": item, "subtotal": subtotal, "discount": subtotal - total if discount else 0, "discount_pct": pct,
            "discount_label": label, "cod_fee": cod_fee, "cod_error": cod_error, "total": total + cod_fee, "currency": body.currency,
            "code_error": code_error}


async def cod_problem(user: dict, body: OrderIn, store, total: int) -> Optional[str]:
    """Why this order can't be cash on delivery (None = it can)."""
    if not store.cod_enabled:
        return "Cash on delivery isn't available"
    if body.currency != "INR" or (body.shipping and body.shipping.country.strip().lower() not in ("india", "in")):
        return "Cash on delivery is only available in India"
    if total > store.cod_max * 100:
        return f"Cash on delivery is available on orders up to ₹{store.cod_max:,.0f}"
    open_cod = await db.orders.count_documents({"user_id": user["id"], "payment_method": "cod", "status": {"$in": ["paid", "printed", "shipped"]}})
    if open_cod >= store.cod_max_open:
        return "You already have cash on delivery orders on the way. Pay online for this one"
    return None


@router.post("/orders/quote")
async def quote(body: OrderIn, user: dict = Depends(current_user)):
    q = await quote_for(user, body)
    q.pop("item")
    return q


class VerifyIn(BaseModel):
    razorpay_order_id: str
    razorpay_payment_id: str
    razorpay_signature: str


def cancel_policy(o: dict) -> str:
    """Who may cancel what: custom designs and creator products never (customers contact support); only products the admin
    listed in the shop, and only before the order is processed (printed / shipped)."""
    if o["status"] in ("cancelled", "delivered"):
        return "closed"
    if o.get("kind") in ("custom", "share"):
        return "custom"
    if o.get("creator_id"):
        return "creator"
    if (o.get("partner") or {}).get("status") == "sent":  # already with the print partner
        return "processed"
    return "allowed" if o["status"] in ("created", "paid") else "processed"


INTERNAL = ("partner", "fulfil_route", "fulfil_note", "np_label", "retry")  # print-partner / courier details only admins see


def _customer(o: dict) -> dict:
    return {k: v for k, v in _public(o).items() if k not in INTERNAL}


def _public(o: dict) -> dict:
    out = {k: v for k, v in o.items() if k not in ("_id", "signature", "design_snapshot")}
    pol = cancel_policy(o)
    out["cancel_policy"] = pol
    out["can_cancel"] = pol == "allowed" and o["status"] == "paid"
    return out


@router.get("/features")
async def features():
    from auth_routes import sms_enabled

    from mailer import email_enabled

    return {"payments": payments_enabled(), "sms": sms_enabled(), "email": email_enabled(), "support": os.environ.get("SUPPORT_CONTACT", "")}


@router.post("/orders")
async def create_order(body: OrderIn, user: dict = Depends(current_user)):
    if not body.shipping:
        raise HTTPException(400, "Add a shipping address")
    if body.shipping.country.strip().lower() in ("india", "in"):
        from shipping import pincode_info

        pin = re.sub(r"\s", "", body.shipping.postal)
        if not re.fullmatch(r"[1-9][0-9]{5}", pin):
            raise HTTPException(400, "Enter a 6-digit pincode")
        info = await pincode_info(pin)
        if info and not body.shipping.state:  # state is needed for the GST invoice and the courier
            body.shipping.state = info["state"]
        body.shipping.postal = pin
    cod = body.payment_method == "cod"
    if not cod and not payments_enabled():
        raise HTTPException(503, "Card payments aren't set up yet")
    q = await quote_for(user, body)
    if q["code_error"]:
        raise HTTPException(400, q["code_error"])
    if cod and q["cod_error"]:
        raise HTTPException(400, q["cod_error"])
    item = q["item"]
    amount = q["total"]
    oid = str(uuid.uuid4())
    areas = None
    garment = item["product"] if item["product"] != "catalog" else (item["snapshot"].get("design") or {}).get("product")
    if garment:
        pc = (await load_config()).products[garment]
        areas = {"front": pc.front.model_dump(), "back": pc.back.model_dump()}  # print areas as they were when ordered
    r = {"id": None}
    if not cod:
        rzp = razorpay.Client(auth=(os.environ["RAZORPAY_KEY_ID"], os.environ["RAZORPAY_KEY_SECRET"]))
        try:
            r = await run_in_threadpool(
                rzp.order.create, {"amount": amount, "currency": body.currency, "receipt": oid[:40], "notes": {"item": item["name"][:60]}}
            )
        except Exception as e:
            logger.warning("razorpay order failed: %s", e)
            msg = "Payment provider rejected this currency" if body.currency != "INR" else "Couldn't start payment, try again"
            raise HTTPException(502, msg)
    order = {
        "id": oid,
        "user_id": user["id"],
        "phone": user["phone"],
        "kind": item["kind"],
        "design_id": item.get("design_id"),
        "product_id": item.get("product_id"),
        "creator_id": item.get("creator_id"),
        "share_slug": body.share_slug,
        "design_name": item["name"],
        "product": item["product"],
        "color": item["color"],
        **({"color_name": item["color_name"]} if item.get("color_name") else {}),
        "photo": item["photo"],
        "size": body.size,
        "qty": body.qty,
        "currency": body.currency,
        "unit_amount": item["unit"],
        "subtotal": q["subtotal"],
        "discount": q["discount"],
        "discount_label": q["discount_label"],
        "amount": amount,
        "payment_method": body.payment_method,
        "cod_fee": q["cod_fee"],
        "shipping": body.shipping.model_dump(),
        "status": "created",
        "history": [{"status": "created", "at": datetime.now(timezone.utc).isoformat()}],
        **({"razorpay_order_id": r["id"]} if r["id"] else {}),
        "design_snapshot": item["snapshot"],
        "print_areas": areas,
        "attribution": (body.attribution.clean() if body.attribution else None) or user.get("attribution"),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "day": ist_day(),  # India-time day, for daily reports
    }
    await db.orders.insert_one(dict(order))
    if cod:  # confirmed straight away; the courier collects the money
        saved = await db.orders.find_one({"id": oid})
        await fulfil_paid(saved, "COD", {"cod_due": amount}, source="cod")
        return {"order": _customer(await db.orders.find_one({"id": oid})), "checkout": None}
    return {
        "order": _public(order),
        "checkout": {
            "key_id": os.environ["RAZORPAY_KEY_ID"],
            "order_id": r["id"],
            "amount": amount,
            "currency": body.currency,
            "name": "DropForge",
            "description": f"{LABELS.get(item['product'], item['product'].upper())} - {item['name']} ({body.size} x{body.qty})",
            "prefill": {"contact": user["phone"], "name": body.shipping.name},
        },
    }


@router.post("/orders/verify")
async def verify_order(body: VerifyIn, user: dict = Depends(current_user)):
    saved = await db.orders.find_one({"razorpay_order_id": body.razorpay_order_id, "user_id": user["id"]})
    if not saved:
        raise HTTPException(404, "Order not found")
    secret = os.environ.get("RAZORPAY_KEY_SECRET", "")
    expected = hmac.new(secret.encode(), f"{saved['razorpay_order_id']}|{body.razorpay_payment_id}".encode(), hashlib.sha256).hexdigest()
    if not secret or not hmac.compare_digest(expected, body.razorpay_signature):
        raise HTTPException(400, "Payment could not be verified")
    await fulfil_paid(saved, body.razorpay_payment_id, {"signature": body.razorpay_signature}, source="checkout")
    doc = await db.orders.find_one({"_id": saved["_id"]})
    return _customer(doc)


async def fulfil_paid(saved: dict, payment_id: str, extra: Optional[dict] = None, source: str = "checkout") -> bool:
    """Marks an order paid and does everything that follows (stock, discount use, creator commission, customer told).
    Called by the checkout callback, the Razorpay webhook and the payment checker; whichever comes first does the work
    (the status change is atomic), the others find nothing to do. Returns True if this call did it."""
    now = datetime.now(timezone.utc).isoformat()
    r = await db.orders.update_one(
        {"_id": saved["_id"], "status": "created"},
        {
            "$set": {"status": "paid", "payment_id": payment_id, "paid_at": now, "paid_via": source, **(extra or {})},
            "$push": {"history": {"status": "paid", "at": now}},
        },
    )
    if r.modified_count:  # first confirmation only: stock, discount usage, creator commission
        if saved.get("product_id"):
            ok = await db.catalog_products.update_one(
                {"id": saved["product_id"], f"stock.{saved['size']}": {"$gte": saved["qty"]}}, {"$inc": {f"stock.{saved['size']}": -saved["qty"]}}
            )
            if not ok.modified_count:
                await db.orders.update_one({"_id": saved["_id"]}, {"$set": {"stock_issue": True}})
        if saved.get("discount_label") and saved["discount_label"] != "FIRST ORDER":
            await db.discounts.update_one({"code": saved["discount_label"]}, {"$inc": {"uses": 1}})
        if saved.get("creator_id"):
            from store_routes import load_store

            pct = (await load_store()).commission_pct
            await db.earnings.insert_one({
                "id": str(uuid.uuid4()), "creator_id": saved["creator_id"], "order_id": saved["id"], "product_name": saved["design_name"],
                "currency": saved["currency"], "pct": pct, "amount": int(round(saved["amount"] * pct / 100)), "status": "pending", "created_at": now,
            })
        await notify_user(saved["user_id"], "Order confirmed", f"We got your order for {saved['design_name']}. We'll let you know when it ships.", {"url": "/orders"})
        import fulfilment

        asyncio.create_task(fulfilment.on_paid(saved["id"]))  # in-house or print partner (sent at once if auto-send is on)
        await email_order({**saved, "status": "paid"}, "paid", attachments=await _invoice_attachment(saved))
    return bool(r.modified_count)


async def _invoice_attachment(saved: dict) -> Optional[list]:
    """The invoice PDF for the "order confirmed" email (numbered now, so the series follows payment order)."""
    try:
        import invoices

        o = await db.orders.find_one({"_id": saved["_id"]})
        return [(invoices.filename({**o, "invoice_no": await invoices.assign_number(o)}), await invoices.render(o), "application/pdf")]
    except Exception as e:  # an invoice problem must never block the order
        logger.warning("invoice for %s failed: %s", saved.get("id"), e)
        return None


@router.get("/orders/{oid}/invoice.pdf")
async def invoice_pdf(oid: str, user: dict = Depends(current_user)):
    """The customer's (or the admin's) PDF invoice for a paid order."""
    import invoices
    from fastapi.responses import Response

    o = await db.orders.find_one({"id": oid})
    if not o or (o["user_id"] != user["id"] and not is_admin_phone(user.get("phone"))):
        raise HTTPException(404, "Order not found")
    if o["status"] == "created":
        raise HTTPException(400, "Invoices are available once the order is paid")
    data = await invoices.render(o)
    o = await db.orders.find_one({"id": oid})
    return Response(data, media_type="application/pdf", headers={"Content-Disposition": f'inline; filename="{invoices.filename(o)}"', "Cache-Control": "private, no-store"})


class TrackingIn(BaseModel):
    courier: Optional[str] = Field(default=None, max_length=40)
    tracking_number: Optional[str] = Field(default=None, max_length=40, pattern=r"^[A-Za-z0-9-]+$")
    tracking_url: Optional[str] = Field(default=None, max_length=300, pattern=r"^https://[^\s<>\"']+$")


class StatusIn(TrackingIn):
    status: Literal["paid", "printed", "shipped", "delivered", "cancelled"]


# Courier tracking pages that can be built from just the AWB / tracking number. Anything else: give the link.
TRACK_URLS = {"shiprocket": "https://shiprocket.co/tracking/{n}"}


def tracking_fields(t: TrackingIn) -> dict:
    out = {}
    if t.courier:
        out["courier"] = t.courier.strip()
    if t.tracking_number:
        out["tracking_number"] = t.tracking_number.strip()
    url = t.tracking_url or (TRACK_URLS[t.courier.strip().lower()].format(n=t.tracking_number) if t.courier and t.tracking_number and t.courier.strip().lower() in TRACK_URLS else None)
    if url:
        out["tracking_url"] = url
    return out


def send_sms(to: str, text: str) -> bool:
    sid, tok, frm = (os.environ.get(k) for k in ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_FROM_NUMBER"))
    if not (sid and tok and frm):
        return False
    try:
        from twilio.rest import Client

        Client(sid, tok).messages.create(to=to, from_=frm, body=text)
        return True
    except Exception as e:
        logger.warning("sms failed: %s", e)
        return False


@router.patch("/admin/orders/{oid}/status")
async def set_status(oid: str, body: StatusIn, request: Request, x_admin_pin: Optional[str] = Header(None)):
    check_pin(x_admin_pin, client_ip(request))
    o = await db.orders.find_one({"id": oid})
    if not o:
        raise HTTPException(404, "Order not found")
    if o["status"] == "created":
        raise HTTPException(400, "This order hasn't been paid yet")
    if o["status"] in ("cancelled", "delivered"):
        raise HTTPException(400, f"This order is already {o['status']}")
    if body.status != "cancelled" and FLOW.index(body.status) <= FLOW.index(o["status"]):
        raise HTTPException(400, "Orders can only move forward: paid → printed → shipped → delivered")
    return await change_status(o, body.status, tracking_fields(body) if body.status == "shipped" else {})


FLOW = ["paid", "printed", "shipped", "delivered"]


async def change_status(o: dict, status: str, extra: Optional[dict] = None) -> dict:
    """Moves an order to a new status and tells the customer (SMS, app, email). Used by the admin and by courier updates."""
    oid = o["id"]
    if status == "cancelled":
        if o.get("product_id") and not o.get("stock_issue"):
            await db.catalog_products.update_one({"id": o["product_id"]}, {"$inc": {f"stock.{o['size']}": o["qty"]}})
        await db.earnings.update_many({"order_id": oid, "status": "pending"}, {"$set": {"status": "void"}})
    now = datetime.now(timezone.utc).isoformat()
    paid_online = o.get("payment_method") != "cod"  # COD: nothing was paid before delivery
    patch = {"status": status, **({"refund_due": paid_online} if status == "cancelled" else {}), **(extra or {})}
    if status == "delivered" and not paid_online:
        patch["cod_collected_at"] = datetime.now(timezone.utc).isoformat()
    await db.orders.update_one({"id": oid}, {"$set": patch, "$push": {"history": {"status": status, "at": now}}})
    phone = o.get("phone") or (await db.users.find_one({"id": o["user_id"]}, {"phone": 1}) or {}).get("phone")
    sms = bool(phone) and await run_in_threadpool(
        send_sms, phone, f"DropForge: your order #{oid[:8].upper()} ({o['design_name']}) is now {status.upper()}."
    )
    pushed = await notify_user(o["user_id"], PUSH_TITLES[status], f"Order #{oid[:8].upper()} - {o['design_name']}", {"url": "/orders"})
    doc = await db.orders.find_one({"id": oid})
    emailed = await email_order(doc, status)
    return {**_public(doc), "sms_sent": sms, "push_sent": pushed, "email_sent": emailed}


PUSH_TITLES = {
    "paid": "Order confirmed",
    "printed": "Your order is printed",
    "shipped": "Your order has shipped",
    "delivered": "Your order was delivered",
    "cancelled": "Your order was cancelled",
}

@router.patch("/admin/orders/{oid}/tracking")
async def set_tracking(oid: str, body: TrackingIn, request: Request, x_admin_pin: Optional[str] = Header(None)):
    """Add or correct the courier / tracking number on a shipped order (the customer sees a "Track parcel" link)."""
    check_pin(x_admin_pin, client_ip(request))
    fields = tracking_fields(body)
    if not fields:
        raise HTTPException(400, "Add a tracking number or link")
    r = await db.orders.update_one({"id": oid, "status": {"$in": ["shipped", "delivered"]}}, {"$set": fields})
    if not r.matched_count:
        raise HTTPException(400, "Only shipped orders have tracking")
    return _public(await db.orders.find_one({"id": oid}))


SUPPORT_HINT = "Custom design orders can't be cancelled. If you need help, contact support."
CANCEL_MESSAGES = {
    "custom": SUPPORT_HINT,
    "creator": "Orders for a creator's design can't be cancelled. If you need help, contact support.",
    "processed": "This order is already being processed and can't be cancelled. If you need help, contact support.",
    "closed": "This order is already closed.",
}


@router.post("/orders/{oid}/cancel")
async def cancel_my_order(oid: str, user: dict = Depends(current_user)):
    o = await db.orders.find_one({"id": oid, "user_id": user["id"]})
    if not o:
        raise HTTPException(404, "Order not found")
    pol = cancel_policy(o)
    if pol != "allowed":
        raise HTTPException(400, CANCEL_MESSAGES[pol])
    if o["status"] != "paid":
        raise HTTPException(400, "This order hasn't been paid, so there is nothing to cancel")
    now = datetime.now(timezone.utc).isoformat()
    r = await db.orders.update_one(
        {"_id": o["_id"], "status": "paid", "partner.status": {"$nin": ["sent", "sending"]}},  # only while still unprocessed
        {"$set": {"status": "cancelled", "refund_due": o.get("payment_method") != "cod", "cancelled_by": "customer"}, "$push": {"history": {"status": "cancelled", "at": now}}},
    )
    if not r.modified_count:
        raise HTTPException(400, CANCEL_MESSAGES["processed"])
    if o.get("product_id") and not o.get("stock_issue"):
        await db.catalog_products.update_one({"id": o["product_id"]}, {"$inc": {f"stock.{o['size']}": o["qty"]}})
    return _customer(await db.orders.find_one({"_id": o["_id"]}))


@router.post("/admin/orders/{oid}/refunded")
async def mark_refunded(oid: str, request: Request, x_admin_pin: Optional[str] = Header(None)):
    check_pin(x_admin_pin, client_ip(request))
    now = datetime.now(timezone.utc).isoformat()
    r = await db.orders.update_one({"id": oid, "status": "cancelled", "refund_due": True}, {"$set": {"refund_due": False, "refunded_at": now}})
    if not r.matched_count:
        raise HTTPException(404, "No refund is due for this order")
    o = await db.orders.find_one({"id": oid})
    await notify_user(o["user_id"], "Refund issued", f"Your refund for {o['design_name']} is on its way.", {"url": "/orders"})
    await email_order(o, "refunded")
    return _public(o)


@router.get("/orders")
async def my_orders(user: dict = Depends(current_user)):
    docs = await db.orders.find({"user_id": user["id"]}).sort("created_at", -1).to_list(200)
    return [_customer(d) for d in docs]


ADMIN_TABS = {
    "todo": {"status": {"$in": ["paid", "printed"]}},
    "shipped": {"status": "shipped"},
    "delivered": {"status": "delivered"},
    "cancelled": {"status": "cancelled"},
    "unpaid": {"status": "created"},
    "notsent": {"fulfil_route": "qikink", "status": {"$in": ["paid", "printed"]}, "partner.status": {"$ne": "sent"}},  # paid, not yet with Qikink
    "all": {},
}


def _admin_query(tab: str, q: Optional[str]) -> dict:
    query = dict(ADMIN_TABS.get(tab, {}))
    term = (q or "").strip()[:60]
    if term:
        rx = {"$regex": re.escape(term), "$options": "i"}
        query["$or"] = [
            {"id": {"$regex": "^" + re.escape(term.lower().lstrip("#"))}},  # order number prefix (uses the index)
            {"design_name": rx}, {"phone": rx}, {"shipping.name": rx}, {"shipping.city": rx},
        ]
    return query


@router.get("/admin/orders")
async def admin_orders(
    request: Request,
    tab: str = Query("all", pattern="^(todo|shipped|delivered|cancelled|unpaid|notsent|all)$"),
    q: Optional[str] = Query(None, max_length=60),
    skip: int = Query(0, ge=0),
    limit: int = Query(200, ge=1, le=200),
    x_admin_pin: Optional[str] = Header(None),
):
    """Newest first, a page at a time. Filtering and search run in the database, so older orders stay reachable."""
    check_pin(x_admin_pin, client_ip(request))
    docs = await db.orders.find(_admin_query(tab, q), {"design_snapshot": 0}).sort("created_at", -1).skip(skip).limit(limit).to_list(limit)
    return [_public(d) for d in docs]


@router.get("/admin/orders/counts")
async def admin_order_counts(request: Request, q: Optional[str] = Query(None, max_length=60), x_admin_pin: Optional[str] = Header(None)):
    """How many orders are in each tab (indexed counts)."""
    check_pin(x_admin_pin, client_ip(request))
    return {t: await db.orders.count_documents(_admin_query(t, q)) for t in ADMIN_TABS}


def _layer_out(l: dict) -> dict:
    return {k: l.get(k) for k in ("id", "kind", "src", "x", "y", "scale", "rotation", "text", "badge")}


@router.get("/admin/orders/{oid}/production")
async def order_production(oid: str, request: Request, x_admin_pin: Optional[str] = Header(None)):
    """Everything needed to print an order: the customer's (or creator's) final mockup plus every layer (images, text, AI art,
    badges) with its exact placement inside the print area."""
    check_pin(x_admin_pin, client_ip(request))
    o = await db.orders.find_one({"id": oid}, {"_id": 0})
    if not o:
        raise HTTPException(404, "Order not found")
    snap = o.get("design_snapshot") or {}
    art = snap.get("design") if o.get("kind") == "catalog" else snap  # creator products carry the design they were made from
    art = art or {}
    garment = art.get("product") if art else None
    areas = o.get("print_areas")
    if not areas and (garment or o.get("product") != "catalog"):
        pc = (await load_config()).products.get(garment or o.get("product", "tee"))
        areas = {"front": pc.front.model_dump(), "back": pc.back.model_dump()} if pc else None
    creator = None
    if o.get("creator_id"):
        c = await db.creators.find_one({"id": o["creator_id"]}, {"_id": 0, "display_name": 1, "slug": 1, "phone": 1})
        creator = c
    return {
        "order": _public(o),
        "creator": creator,
        "design": {
            "name": art.get("name") or o.get("design_name"),
            "product": garment or o.get("product"),
            "color": art.get("color") or o.get("color"),
            "mockup": art.get("mockup"),
            "thumb": art.get("thumb"),
            "photos": snap.get("photos") or [],
            "front": [_layer_out(l) for l in art.get("front", [])],
            "back": [_layer_out(l) for l in art.get("back", [])],
        },
        "areas": areas,
    }
