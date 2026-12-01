import asyncio, base64, hashlib, hmac, json, os
from datetime import datetime, timedelta, timezone
from mongomock_motor import AsyncMongoMockClient
import core
mdb = AsyncMongoMockClient()["t_shipping"]
import shipping, shipping_routes, orders_routes, push, email_routes
from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

told, calls, sent = [], [], []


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
    if path == "serviceability":
        assert payload["pickupPincode"] == 110001 and payload["packages"][0]["weight"] == 400 and payload["orderValuePaise"] == 99900
        return {"data": {"available": [{"courierId": "1", "courierName": "Delhivery", "price": {"total": 70}, "deliveryDays": 3},
                                       {"courierId": "2", "courierName": "Xpressbees", "price": 55}],
                         "excluded": [{"courierId": "9", "reason": "weight"}]}}
    if path == "shipments":
        sent.append(payload)
        a = payload["shipping_address"]
        assert a["state"] == "TG" and a["pincode"] == 500032 and a["phone"] == 9800000000 and a["country"] == "India"
        assert payload["warehouse_id"] == "WH-1" and payload["payment_mode"] == "prepaid" and payload["order_collectable_amount"] == 0
        assert payload["package"]["weight"] == 0.3 and payload["items"][0]["hsn"] == "6109"
        return {"data": {"order": {"order_id": "NP-77", "order_number": payload["order_number"]},
                         "booking": {"awb": "AWB123", "courier": {"id": "2", "name": "Xpressbees"}, "edd": "2026-12-05", "tracking_url": "https://t/AWB123"}}}
    if path.startswith("tracking/"):
        return {"data": {"latest": {"shipStatus": "In Transit", "statusCode": "IT"},
                         "scans": [{"status": "Picked up", "location": "Delhi", "event_time": "2026-12-01 10:00:00"}]}}
    if path == "shipments/cancel":
        assert payload == {"awbs": ["AWB7"]}
        return {"data": [{"awb": "AWB7", "status": "cancelled"}]}
    if path == "shipments/labels":
        return {"data": {"url": "https://x/label.pdf", "expiresAt": "2026-12-01T12:00:00Z"}}
    raise AssertionError(path)


@pytest.fixture(autouse=True, scope="module")
def _this_modules_db():
    core.db = mdb
    for m in (shipping, shipping_routes, orders_routes, push, email_routes):
        m.db = mdb
    shipping.httpx = __import__("types").SimpleNamespace(AsyncClient=FakeHTTP)  # only the shipping module
    shipping.np_call = fake_np
    os.environ.update(NIMBUSPOST_API_KEY="npk_1", NIMBUSPOST_API_SECRET="sec", NIMBUSPOST_WAREHOUSE_ID="WH-1", NIMBUSPOST_PICKUP_PINCODE="110001",
                      NIMBUSPOST_WEBHOOK_SECRET="whsec_123456789012", PRINT_DAYS="2")
    os.environ.pop("GSTIN", None)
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


def hook(payload, delivery="", sig=None):
    raw = json.dumps(payload).encode()
    h = {"x-nimbus-signature": sig or "sha256=" + hmac.new(b"whsec_123456789012", raw, hashlib.sha256).hexdigest(), "content-type": "application/json"}
    if delivery:
        h["x-nimbus-delivery"] = delivery
    return c.post("/api/webhooks/nimbuspost", content=raw, headers=h)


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
    o = run(mdb.orders.find_one({"id": "o1"}))
    assert o["np_order_id"] == "NP-77" and o["np_edd"] == "2026-12-05" and o["tracking_url"] == "https://t/AWB123" and o["np_attempts"] == 1
    assert c.post("/api/admin/orders/o1/ship", json={}).status_code == 409  # not twice
    assert c.get("/api/admin/orders/o1/label").json()["url"] == "https://x/label.pdf"
    # webhook: unsigned / wrongly signed refused, then "in transit" -> shipped and customer told
    ev = {"awb_number": "AWB123", "status": "In Transit", "status_code": "IT", "edd": "2026-12-06 18:00:00", "event_time": "2026-12-02 09:00:00", "location": "Hyderabad"}
    assert hook(ev, sig="sha256=00").status_code == 401
    assert c.post("/api/webhooks/nimbuspost", content=json.dumps(ev)).status_code == 401
    assert hook(ev, delivery="d1").json()["result"] == "shipped"
    assert hook(ev, delivery="d1").json()["result"] == "duplicate"  # NimbusPost retry
    o = run(mdb.orders.find_one({"id": "o1"}))
    assert o["status"] == "shipped" and o["np_edd"] == "2026-12-06" and "Your order has shipped" in told and o["np_history"][0]["location"] == "Hyderabad"
    assert c.post("/api/admin/orders/o1/ship/cancel").status_code == 400  # courier already has it
    assert hook({"awb_number": "AWB123", "status": "Delivered"}, delivery="d2").json()["result"] == "delivered"
    assert run(mdb.orders.find_one({"id": "o1"}))["status"] == "delivered"
    assert hook({}, delivery="test_sub1").json()["result"] == "test received"


def test_order_updated_with_new_awb_matches_on_order_number():
    run(mdb.orders.insert_one({"id": "o9", "user_id": "u9", "status": "printed", "np_awb": "OLD1", "np_order_number": "O9NUMBER", "design_name": "Tee", "size": "L", "qty": 1}))
    hook({"order_number": "O9NUMBER", "awb_number": "NEW2", "courier_name": "Bluedart", "status": ""}, delivery="d9")
    o = run(mdb.orders.find_one({"id": "o9"}))
    assert o["np_awb"] == "NEW2" and o["tracking_number"] == "NEW2" and o["courier"] == "Bluedart"


def test_legacy_signature_accepted():
    run(mdb.orders.insert_one({"id": "o8", "user_id": "u8", "status": "printed", "np_awb": "AWB8", "design_name": "Tee", "size": "L", "qty": 1}))
    raw = json.dumps({"awb_number": "AWB8", "status": "Picked Up", "event_time": "2026-12-01 10:00:00"}).encode()
    sig = base64.b64encode(hmac.new(b"whsec_123456789012", raw, hashlib.sha256).digest()).decode()
    assert c.post("/api/webhooks/nimbuspost", content=raw, headers={"X-Hmac-SHA256": sig}).json()["result"] == "shipped"


def test_rates_parse_v2_answer():
    r = run(shipping.courier_rates("500032", "catalog", 1, 999))
    assert [x["name"] for x in r] == ["Xpressbees", "Delhivery"] and r[1]["total"] == 70 and r[1]["edd"]


def test_backup_sync_moves_order_when_webhook_missed():
    run(mdb.orders.insert_one({"id": "o2", "user_id": "u2", "status": "printed", "np_awb": "AWB9", "design_name": "Tee", "size": "L", "qty": 1,
                               "np_booked_at": datetime.now(timezone.utc).isoformat()}))
    assert run(shipping_routes.sync_open_shipments()) == 1
    assert run(mdb.orders.find_one({"id": "o2"}))["status"] == "shipped"


def test_cancel_before_pickup():
    run(mdb.orders.insert_one({"id": "o3", "user_id": "u3", "status": "printed", "np_awb": "AWB7", "tracking_number": "AWB7", "design_name": "Tee", "size": "L", "qty": 1}))
    r = c.post("/api/admin/orders/o3/ship/cancel").json()
    assert "np_awb" not in r and "tracking_number" not in r
