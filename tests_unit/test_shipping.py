import asyncio, os
from datetime import datetime, timedelta, timezone
from mongomock_motor import AsyncMongoMockClient
import core
mdb = AsyncMongoMockClient()["t_shipping"]
import shipping, shipping_routes, orders_routes, push, email_routes
from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

told, calls = [], []


class FakeResp:
    def __init__(self, data): self._d = data
    def json(self): return self._d


class FakeHTTP:
    """Stands in for httpx.AsyncClient when India Post is called."""
    def __init__(self, *a, **k): pass
    async def __aenter__(self): return self
    async def __aexit__(self, *a): return False
    async def get(self, url):
        calls.append(url)
        if url.endswith("/500032"):
            return FakeResp([{"Status": "Success", "PostOffice": [
                {"Name": "Gachibowli", "District": "Hyderabad", "State": "Telangana", "Block": "Serilingampally"},
                {"Name": "Kondapur", "District": "Hyderabad", "State": "Telangana", "Block": "Serilingampally"}]}])
        return FakeResp([{"Status": "Error", "PostOffice": None}])


async def fake_np(method, path, payload=None):
    calls.append((method, path))
    if path == "courier/serviceability":
        in3 = (datetime.now(timezone(timedelta(hours=5, minutes=30))).date() + timedelta(days=3)).isoformat()
        return {"status": True, "data": [{"id": "1", "name": "Delhivery", "total_charges": 70, "edd": in3}, {"id": "2", "name": "Xpressbees", "total_charges": 55, "edd": None}]}
    if path == "shipments":
        assert payload["consignee"]["state"] == "Telangana" and payload["pickup"]["pincode"] == "110001" and payload["payment_type"] == "prepaid"
        return {"status": True, "data": {"awb_number": "AWB123", "courier_name": "Xpressbees", "courier_id": "2", "label": "https://x/label.pdf", "shipment_id": "99"}}
    if path.startswith("shipments/track/"):
        return {"status": True, "data": {"status": "In Transit", "edd": "2026-12-05", "history": [{"status": "Picked up", "location": "Delhi", "event_time": "2026-12-01 10:00"}]}}
    if path == "shipments/cancel":
        return {"status": True}
    raise AssertionError(path)


@pytest.fixture(autouse=True, scope="module")
def _this_modules_db():
    core.db = mdb
    for m in (shipping, shipping_routes, orders_routes, push, email_routes):
        m.db = mdb
    shipping.httpx = __import__("types").SimpleNamespace(AsyncClient=FakeHTTP)  # only the shipping module
    shipping.np_call = fake_np
    os.environ.update(NIMBUSPOST_EMAIL="a@b.in", NIMBUSPOST_PASSWORD="x", NIMBUSPOST_PICKUP_PINCODE="110001", NIMBUSPOST_WEBHOOK_KEY="hook123", PRINT_DAYS="2")
    shipping_routes.check_pin = lambda *a: None
    orders_routes.send_sms = lambda to, text: False

    async def fake_notify(uid, title, body, data=None):
        told.append(title); return 1

    async def fake_email(order, kind, extra=None, attachments=None):
        return False
    orders_routes.notify_user = fake_notify
    orders_routes.email_order = fake_email


app = FastAPI(); app.include_router(shipping_routes.router); c = TestClient(app)
run = lambda co: asyncio.new_event_loop().run_until_complete(co)


def test_pincode_autofill_and_estimate_cached():
    r = c.get("/api/shipping/pincode/500032").json()
    assert r["city"] == "Hyderabad" and r["state"] == "Telangana" and r["areas"] == ["Gachibowli", "Kondapur"]
    assert r["serviceable"] is True and r["days"] >= 5  # 3 days courier + 2 working days printing
    n = len(calls)
    c.get("/api/shipping/pincode/500032")
    assert len(calls) == n  # both the pincode and the estimate come from the cache now
    assert c.get("/api/shipping/pincode/999999").status_code == 404
    assert c.get("/api/shipping/pincode/12ab").status_code == 400


def test_book_track_webhook_and_cancel():
    run(mdb.orders.insert_one({"id": "o1", "user_id": "u1", "phone": "+919800000000", "status": "printed", "amount": 99900, "currency": "INR",
                               "design_name": "Moon", "size": "M", "qty": 1, "product": "tee",
                               "shipping": {"name": "Ravi", "phone": "+91 98000 00000", "line1": "1 Road", "line2": "Gachibowli", "city": "Hyderabad", "postal": "500032", "country": "India"}}))
    r = c.post("/api/admin/orders/o1/ship", json={}).json()
    assert r["np_awb"] == "AWB123" and r["tracking_number"] == "AWB123" and r["courier"] == "Xpressbees" and r["status"] == "printed"
    assert c.post("/api/admin/orders/o1/ship", json={}).status_code == 409  # not twice
    # webhook: wrong key refused, then "picked up / in transit" -> shipped and customer told
    assert c.post("/api/webhooks/nimbuspost?key=nope", json={"awb_number": "AWB123", "status": "in transit"}).status_code == 403
    assert c.post("/api/webhooks/nimbuspost?key=hook123", json={"awb_number": "AWB123", "status": "In Transit", "edd": "2026-12-05"}).json()["result"] == "shipped"
    o = run(mdb.orders.find_one({"id": "o1"}))
    assert o["status"] == "shipped" and o["np_edd"] == "2026-12-05" and "Your order has shipped" in told
    assert c.post("/api/admin/orders/o1/ship/cancel").status_code == 400  # courier already has it
    assert c.post("/api/webhooks/nimbuspost?key=hook123", json={"awb_number": "AWB123", "status": "Delivered"}).json()["result"] == "delivered"
    assert run(mdb.orders.find_one({"id": "o1"}))["status"] == "delivered"


def test_backup_sync_moves_order_when_webhook_missed():
    run(mdb.orders.insert_one({"id": "o2", "user_id": "u2", "status": "printed", "np_awb": "AWB9", "design_name": "Tee", "size": "L", "qty": 1,
                               "np_booked_at": datetime.now(timezone.utc).isoformat()}))
    assert run(shipping_routes.sync_open_shipments()) == 1
    assert run(mdb.orders.find_one({"id": "o2"}))["status"] == "shipped"


def test_cancel_before_pickup():
    run(mdb.orders.insert_one({"id": "o3", "user_id": "u3", "status": "printed", "np_awb": "AWB7", "tracking_number": "AWB7", "design_name": "Tee", "size": "L", "qty": 1}))
    r = c.post("/api/admin/orders/o3/ship/cancel").json()
    assert "np_awb" not in r and "tracking_number" not in r
