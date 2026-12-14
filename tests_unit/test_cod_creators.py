"""Cash on delivery (admin switch, fee, limits, no refunds) and the creator programme switch (off until an admin opens it)."""
import asyncio

import pytest
from mongomock_motor import AsyncMongoMockClient

import core
mdb = AsyncMongoMockClient()["t_cod"]
import orders_routes, store_routes, push, email_routes, fulfilment, shipping, invoices, config_store
from fastapi import FastAPI
from fastapi.testclient import TestClient

run = lambda co: asyncio.new_event_loop().run_until_complete(co)
USER = {"id": "cu1", "phone": "+919800000001"}
SHIP = {"name": "Asha Rao", "phone": "9800000001", "line1": "12 MG Road", "line2": "Indiranagar", "city": "Bengaluru",
        "state": "Karnataka", "postal": "560001", "country": "India"}


@pytest.fixture(autouse=True, scope="module")
def _env():
    saved = {m: m.db for m in (orders_routes, store_routes, push, email_routes, fulfilment, shipping, invoices, config_store)}
    keep_on_paid = fulfilment.on_paid
    keep = (orders_routes.check_pin, store_routes.check_pin, orders_routes.send_sms, orders_routes.notify_user, orders_routes.email_order, core.db)
    core.db = mdb
    for m in saved:
        m.db = mdb
    orders_routes.check_pin = store_routes.check_pin = lambda *a: None
    orders_routes.send_sms = lambda to, text: False

    async def quiet(*a, **k):
        return False
    orders_routes.notify_user = quiet
    orders_routes.email_order = quiet
    async def no_route(oid):  # print-partner routing is tested elsewhere
        return None
    fulfilment.on_paid = no_route
    run(mdb.users.insert_one(dict(USER)))
    run(mdb.pincodes.insert_one({"pincode": "560001", "found": True, "city": "Bengaluru", "state": "Karnataka", "areas": []}))
    run(mdb.catalog_products.insert_many([
        {"id": "own", "name": "Moon Tee", "status": "active", "prices": {"INR": 799}, "stock": {"M": 5}, "photos": [], "creator_id": None, "created_at": "2026-12-01"},
        {"id": "crt", "name": "Creator Tee", "status": "active", "prices": {"INR": 899}, "stock": {"M": 5}, "photos": [], "creator_id": "c1", "created_at": "2026-12-02"},
    ]))
    run(mdb.creators.insert_one({"id": "c1", "user_id": "x", "slug": "asha", "display_name": "Asha", "status": "approved"}))
    yield
    fulfilment.on_paid = keep_on_paid
    for m, d in saved.items():
        m.db = d
    orders_routes.check_pin, store_routes.check_pin, orders_routes.send_sms, orders_routes.notify_user, orders_routes.email_order, core.db = keep


app = FastAPI()
app.include_router(orders_routes.router)
app.include_router(store_routes.router)
app.dependency_overrides[core.current_user] = lambda: USER
c = TestClient(app)


def order(pid="own", method="cod"):
    return c.post("/api/orders", json={"product_id": pid, "size": "M", "qty": 1, "currency": "INR", "shipping": SHIP, "payment_method": method})


def test_cod_off_by_default_then_switched_on():
    assert order().status_code == 400
    s = c.put("/api/admin/store-settings", json={"cod_enabled": True, "cod_fee": 49}).json()
    assert s["cod_enabled"] and s["first_order_pct"] == 10  # other settings kept
    assert c.get("/api/store/settings").json()["cod"] == {"enabled": True, "fee": 49.0, "max": 3000.0}
    q = c.post("/api/orders/quote", json={"product_id": "own", "size": "M", "qty": 1, "currency": "INR", "shipping": SHIP, "payment_method": "cod"}).json()
    assert q["cod_fee"] == 4900 and q["cod_error"] is None


def test_cod_order_is_confirmed_without_payment():
    r = order().json()
    o = r["order"]
    assert r["checkout"] is None and o["status"] == "paid" and o["payment_method"] == "cod"
    doc = run(mdb.orders.find_one({"id": o["id"]}))
    assert doc["cod_due"] == doc["amount"] and doc["cod_fee"] == 4900 and "razorpay_order_id" not in doc
    assert run(mdb.catalog_products.find_one({"id": "own"}))["stock"]["M"] == 4
    cancelled = c.post(f"/api/orders/{o['id']}/cancel").json()
    assert cancelled["status"] == "cancelled" and cancelled["refund_due"] is False  # nothing was paid


def test_cod_limits():
    c.put("/api/admin/store-settings", json={"cod_max": 500})
    assert "up to" in order().json()["detail"]
    c.put("/api/admin/store-settings", json={"cod_max": 3000, "cod_max_open": 1})
    assert order().status_code == 200
    assert "on the way" in order().json()["detail"]
    abroad = {**SHIP, "country": "UAE"}
    r = c.post("/api/orders", json={"product_id": "own", "size": "M", "qty": 1, "currency": "INR", "shipping": abroad, "payment_method": "cod"})
    assert r.status_code == 400


def test_creator_programme_switch():
    ids = lambda: [p["id"] for p in c.get("/api/catalog/products").json()]
    assert ids() == ["own"]  # closed: creator products hidden
    assert c.get("/api/catalog/products/crt").status_code == 404
    assert c.get("/api/stores/asha").status_code == 404
    app_body = {"display_name": "Asha", "legal_name": "Asha Rao", "pan": "ABCDE1234F", "bank_account": "123456789012", "ifsc": "HDFC0001234",
                "address": "12 MG Road", "city": "Bengaluru", "state": "Karnataka", "pincode": "560001"}
    assert c.post("/api/creators/apply", json=app_body).status_code == 403
    assert order("crt", "online").status_code in (404, 503)
    assert c.get("/api/store/settings").json()["creators_enabled"] is False
    c.put("/api/admin/store-settings", json={"creators_enabled": True})
    assert sorted(ids()) == ["crt", "own"]
    assert c.get("/api/stores/asha").json()["creator"]["slug"] == "asha"
    assert c.get("/api/catalog/products/crt").status_code == 200


def test_only_enabled_currencies():
    body = {"product_id": "own", "size": "M", "qty": 1, "currency": "USD", "shipping": {**SHIP, "country": "United States"}}
    assert c.get("/api/store/settings").json()["currencies"] == ["INR"]  # India only by default
    assert "aren't available" in c.post("/api/orders/quote", json=body).json()["detail"]
    r = c.post("/api/orders/quote", json={**body, "currency": "INR"})
    assert r.status_code == 400 and "India only" in r.json()["detail"]
    s = c.put("/api/admin/store-settings", json={"currencies": ["usd", "XYZ"]}).json()
    assert s["currencies"] == ["INR", "USD"] and s["cod_enabled"]  # INR always kept, unknown dropped, other settings kept
    run(mdb.catalog_products.update_one({"id": "own"}, {"$set": {"prices.USD": 15}}))
    assert c.post("/api/orders/quote", json=body).json()["total"] == 1500


def test_product_in_several_categories_and_colours():
    run(mdb.categories.insert_many([{"id": "male", "name": "Male"}, {"id": "female", "name": "Female"}, {"id": "unisex", "name": "Unisex"}]))
    body = {"category_ids": ["male", "unisex", "male"], "name": "Chai Tee", "prices": {"INR": 699}, "stock": {"M": 3},
            "colors": [{"name": "Black", "hex": "#111111", "photos": ["/api/files/r2/b.png"]}, {"name": "White", "hex": "#ffffff", "photos": []}]}
    p = c.post("/api/admin/products", json=body).json()
    assert p["category_ids"] == ["male", "unisex"] and p["category_id"] == "male" and p["colors"][1]["hex"] == "#FFFFFF"
    assert c.post("/api/admin/products", json={**body, "category_ids": []}).status_code == 422
    assert c.post("/api/admin/products", json={**body, "colors": body["colors"] * 2}).status_code == 422
    names = lambda cid: [x["name"] for x in c.get(f"/api/catalog/products?category_id={cid}").json()]
    assert "Chai Tee" in names("unisex") and "Chai Tee" in names("male") and "Chai Tee" not in names("female")
    q = {"product_id": p["id"], "size": "M", "qty": 1, "currency": "INR", "shipping": SHIP}
    assert c.post("/api/orders/quote", json=q).json()["detail"] == "Pick a colour"
    assert c.post("/api/orders/quote", json={**q, "color": "#111111"}).json()["total"] == 69900
    c.put("/api/admin/store-settings", json={"cod_max_open": 20})
    o = c.post("/api/orders", json={**q, "color": "#111111", "payment_method": "cod"}).json()["order"]
    assert o["color"] == "#111111" and o["color_name"] == "Black" and o["photo"] == "/api/files/r2/b.png"
    assert c.delete("/api/admin/categories/unisex").status_code == 400  # still used
