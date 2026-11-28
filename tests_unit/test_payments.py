import asyncio, hashlib, hmac, json, os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from mongomock_motor import AsyncMongoMockClient
import core
mdb = AsyncMongoMockClient()["t_payments"]
import payments_routes, orders_routes, imagegen_routes, push, email_routes
from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

told = []


@pytest.fixture(autouse=True, scope="module")
def _this_modules_db():
    core.db = mdb
    for m in (payments_routes, orders_routes, imagegen_routes, push, email_routes):
        m.db = mdb
    os.environ["RAZORPAY_WEBHOOK_SECRET"] = "whsec"

    async def fake_notify(uid, title, body, data=None):
        told.append((uid, title)); return 1

    async def fake_email(order, kind, extra=None, attachments=None):
        told.append((order["id"], kind)); return True
    for m in (orders_routes, payments_routes):
        m.notify_user = fake_notify
        m.email_order = fake_email
    payments_routes.check_pin = lambda *a: None


app = FastAPI(); app.include_router(payments_routes.router); c = TestClient(app)
run = lambda co: asyncio.new_event_loop().run_until_complete(co)
now = datetime.now(timezone.utc)


def hook(body: dict, event_id: str, secret="whsec"):
    raw = json.dumps(body).encode()
    sig = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return c.post("/api/webhooks/razorpay", content=raw, headers={"X-Razorpay-Signature": sig, "X-Razorpay-Event-Id": event_id, "Content-Type": "application/json"})


def paid_event(rzp_order, pay_id, amount, currency="INR"):
    return {"event": "order.paid", "payload": {"payment": {"entity": {"id": pay_id, "order_id": rzp_order, "status": "captured", "amount": amount, "currency": currency}}}}


def test_webhook_marks_paid_once_and_rejects_bad_signature():
    run(mdb.orders.insert_one({"id": "o1", "user_id": "u1", "status": "created", "razorpay_order_id": "order_A", "amount": 99900, "currency": "INR",
                               "design_name": "Moon", "size": "M", "qty": 1, "created_at": now.isoformat()}))
    assert hook(paid_event("order_A", "pay_1", 99900), "ev1", secret="wrong").status_code == 400
    assert hook(paid_event("order_A", "pay_1", 99900), "ev1").json()["result"] == "paid"
    o = run(mdb.orders.find_one({"id": "o1"}))
    assert o["status"] == "paid" and o["payment_id"] == "pay_1" and o["paid_via"] == "webhook"
    assert hook(paid_event("order_A", "pay_1", 99900), "ev1").json()["duplicate"] is True  # retried delivery
    assert hook({**paid_event("order_A", "pay_1", 99900), "event": "payment.captured"}, "ev2").json()["result"] == "already"
    assert told.count(("u1", "Order confirmed")) == 1  # customer told once


def test_wrong_amount_is_flagged_not_fulfilled():
    run(mdb.orders.insert_one({"id": "o2", "user_id": "u2", "status": "created", "razorpay_order_id": "order_B", "amount": 50000, "currency": "INR",
                               "design_name": "Tee", "size": "L", "qty": 1, "created_at": now.isoformat()}))
    assert hook(paid_event("order_B", "pay_2", 100), "ev3").json()["result"] == "mismatch"
    o = run(mdb.orders.find_one({"id": "o2"}))
    assert o["status"] == "created" and o["payment_mismatch"]["amount"] == 100


def test_credit_purchase_via_webhook():
    run(mdb.credit_orders.insert_one({"id": "c1", "user_id": "u3", "status": "created", "razorpay_order_id": "order_C", "amount": 19900, "credits": 30}))
    assert hook(paid_event("order_C", "pay_3", 19900), "ev4").json()["result"] == "paid"
    assert run(mdb.ai_credits.find_one({"user_id": "u3"}))["paid"] == 30


def test_checker_finds_payment_the_browser_never_reported(monkeypatch):
    run(mdb.orders.insert_one({"id": "o3", "user_id": "u4", "status": "created", "razorpay_order_id": "order_D", "amount": 70000, "currency": "INR",
                               "design_name": "Hoodie", "size": "XL", "qty": 1, "created_at": (now - timedelta(minutes=30)).isoformat()}))
    fake = SimpleNamespace(order=SimpleNamespace(payments=lambda oid: {"items": [{"id": "pay_4", "status": "captured", "amount": 70000, "currency": "INR"}] if oid == "order_D" else []}))
    monkeypatch.setattr(payments_routes, "_client", lambda: fake)
    assert run(payments_routes.check_unconfirmed()) == 1
    assert run(mdb.orders.find_one({"id": "o3"}))["paid_via"] == "checker"
    assert run(payments_routes.check_unconfirmed()) == 0  # checked recently: left alone


def test_refund_through_razorpay(monkeypatch):
    run(mdb.orders.insert_one({"id": "o4", "user_id": "u5", "status": "cancelled", "refund_due": True, "payment_id": "pay_5", "amount": 80000,
                               "currency": "INR", "design_name": "Tote", "created_at": now.isoformat()}))
    calls = []
    fake = SimpleNamespace(payment=SimpleNamespace(refund=lambda pid, data: calls.append((pid, data)) or {"id": "rfnd_1", "status": "pending", "payment_id": pid}))
    monkeypatch.setattr(payments_routes, "_client", lambda: fake)
    r = c.post("/api/admin/orders/o4/refund").json()
    assert calls == [("pay_5", {"amount": 80000, "speed": "normal", "notes": {"order": "o4"}})] and r["refund_status"] == "pending" and r["refund_due"] is True
    assert c.post("/api/admin/orders/o4/refund").status_code == 409  # not twice
    # Razorpay confirms later
    hook({"event": "refund.processed", "payload": {"refund": {"entity": {"id": "rfnd_1", "payment_id": "pay_5", "status": "processed"}}}}, "ev5")
    o = run(mdb.orders.find_one({"id": "o4"}))
    assert o["refund_due"] is False and o["refund_status"] == "processed" and ("o4", "refunded") in told
