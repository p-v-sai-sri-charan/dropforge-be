"""Print partner (Qikink): catalogue upload, routing (in-house fallback), sending, status + tracking sync, partner links."""
import asyncio
import io
import os

import pytest
from mongomock_motor import AsyncMongoMockClient

import core
mdb = AsyncMongoMockClient()["t_fulfil"]
import fulfilment, qikink, orders_routes, push, email_routes, shipping, files_routes
from fastapi import FastAPI
from fastapi.testclient import TestClient

run = lambda co: asyncio.new_event_loop().run_until_complete(co)
sent, told = [], []


def sheet(rows) -> bytes:
    import openpyxl

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["sku_descriptions"])
    ws.append(["S.no", "Gender Name", "Category Name", "Color Name", "SKU", "Product Description", "Base Price", "Product Dimensions", "Shipping Weight", "Tax Rate %"])
    for i, (sku, color, price) in enumerate(rows, 1):
        ws.append([i, "Male", "Classic Crew T-Shirt", color, sku, f"Male Classic Crew T-Shirt {color} {sku.split('-')[-1]}", price, "20 x 20 x 2", "190 g", 5])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


async def fake_call(method, path, payload=None, params=None):
    if path == "api/order/create":
        sent.append(payload)
        return {"message": "Order created successfully", "order_id": 1234567890, "status_code": "200"}
    if path == "api/order/list":
        return {"success": True, "data": [{"order_id": 1234567890, "number": "1_" + params["order_reference_no"], "status": "In-Transit",
                                           "shipping": {"awb": "77908747221", "tracking_link": "https://courierupdates.com/?awb=77908747221",
                                                        "courier_provider_name": "Bluedart Surface "}}]}
    raise AssertionError(path)


@pytest.fixture(autouse=True, scope="module")
def _env():
    saved = (qikink.call, fulfilment.check_pin, orders_routes.send_sms, orders_routes.notify_user, orders_routes.email_order, core.db,
             {m: m.db for m in (fulfilment, qikink, orders_routes, push, email_routes, shipping, files_routes)})
    core.db = mdb
    for m in (fulfilment, qikink, orders_routes, push, email_routes, shipping, files_routes):
        m.db = mdb
    qikink.call = fake_call
    os.environ.update(QIKINK_CLIENT_ID="1", QIKINK_CLIENT_SECRET="s", PUBLIC_API_URL="https://api.example.in", QIKINK_AUTO_SEND="0")
    fulfilment.check_pin = lambda *a: None
    orders_routes.send_sms = lambda to, text: False

    async def fake_notify(uid, title, body, data=None):
        told.append(title); return 1

    async def fake_email(order, kind, extra=None, attachments=None):
        return False
    orders_routes.notify_user = fake_notify
    orders_routes.email_order = fake_email
    yield
    qikink.call, fulfilment.check_pin, orders_routes.send_sms, orders_routes.notify_user, orders_routes.email_order, core.db, dbs = saved
    for m, d in dbs.items():
        m.db = d
    for k in ("QIKINK_CLIENT_ID", "QIKINK_CLIENT_SECRET", "PUBLIC_API_URL", "QIKINK_AUTO_SEND"):
        os.environ.pop(k, None)


app = FastAPI(); app.include_router(fulfilment.router); c = TestClient(app)


def _order(oid, **kw):
    o = {"id": oid, "user_id": "u1", "status": "paid", "kind": "catalog", "product_id": "p1", "design_name": "Moon", "size": "2XL", "qty": 1,
         "amount": 79900, "currency": "INR", "history": [],
         "shipping": {"name": "Asha Rao", "phone": "+91 98765 43210", "line1": "12 MG Road", "line2": "Indiranagar", "city": "Bengaluru",
                      "state": "Karnataka", "postal": "560001", "country": "India"}}
    o.update(kw)
    run(mdb.orders.insert_one(o))
    return o


def test_catalogue_upload_and_garments():
    data = sheet([("MRnHs-Bk-XXL", "Black", 180), ("MRnHs-Bk-M", "Black", 180), ("MRnHs-Wh-M", "White", 180), ("MRnHs-Wh-M", "White", 180)])
    r = c.post("/api/admin/fulfilment/catalogue", files={"file": ("s.xlsx", data, "application/vnd.ms-excel")}).json()
    assert r == {"skus": 3, "garments": 1}
    g = c.get("/api/admin/fulfilment").json()
    assert g["garments"][0]["prefix"] == "MRnHs" and {x["code"] for x in g["garments"][0]["colors"]} == {"Bk", "Wh"}
    assert g["settings"]["garments"]["tee3d"]["route"] == "inhouse"  # nothing goes to Qikink until an admin says so
    assert c.post("/api/admin/fulfilment/catalogue", files={"file": ("x.csv", b"a,b", "text/csv")}).status_code == 400


def test_admin_product_goes_to_qikink_with_design_code():
    run(mdb.users.insert_one({"id": "u1", "email": "asha@example.com", "phone": "+919876543210"}))
    run(mdb.catalog_products.insert_one({"id": "p1", "photos": ["/api/files/public/a/moon.png"], "stock": {"XXL": 3}}))
    assert c.put("/api/admin/products/p1/fulfilment", json={"route": "qikink", "prefix": "MRnHs"}).status_code == 400
    c.put("/api/admin/products/p1/fulfilment", json={"route": "qikink", "prefix": "MRnHs", "color_code": "Bk",
                                                    "designs": [{"code": "HL00135_moon", "placement": "fr"}]})
    o = _order("3f2a9c1e-7b4d-4e8f-9a0b-1c2d3e4f5a6b")
    run(fulfilment.on_paid(o["id"]))
    assert run(mdb.orders.find_one({"id": o["id"]}))["fulfil_route"] == "qikink"
    r = c.post(f"/api/admin/orders/{o['id']}/partner").json()
    assert r["partner"]["status"] == "sent" and r["partner"]["order_id"] == "1234567890"
    p = sent[-1]
    assert p["order_number"] == "df3f2a9c1e7b" and len(p["order_number"]) <= 15 and p["gateway"] == "Prepaid" and p["qikink_shipping"] == "1"
    item = p["line_items"][0]
    assert item["sku"] == "MRnHs-Bk-XXL" and item["search_from_my_products"] == 0 and item["print_type_id"] == "17" and item["price"] == "799.0"
    d = item["designs"][0]
    assert d["design_code"] == "HL00135_moon" and d["design_link"] == "" and d["mockup_link"].startswith("https://api.example.in/api/files/public/a/moon.png?pt=")
    a = p["shipping_address"]
    assert a["first_name"] == "Asha" and a["province"] == "Karnataka" and a["zip"] == 560001 and a["phone"] == "9876543210" and a["email"] == "asha@example.com"
    assert c.post(f"/api/admin/orders/{o['id']}/partner").status_code == 400  # not twice


def test_status_sync_moves_order_and_saves_tracking():
    assert run(fulfilment.sync_open()) == 1
    o = run(mdb.orders.find_one({"id": "3f2a9c1e-7b4d-4e8f-9a0b-1c2d3e4f5a6b"}))
    assert o["status"] == "shipped" and o["tracking_number"] == "77908747221" and o["courier"] == "Bluedart Surface"
    assert o["tracking_url"].startswith("https://courierupdates.com") and o["partner"]["partner_status"] == "In-Transit"
    assert "Your order has shipped" in told


def test_falls_back_to_inhouse():
    _order("o-nostock", size="7XL")  # not in the uploaded sheet
    run(fulfilment.on_paid("o-nostock"))
    o = run(mdb.orders.find_one({"id": "o-nostock"}))
    assert o["fulfil_route"] == "inhouse" and "MRnHs-Bk-7XL" in o["fulfil_note"]
    _order("o-abroad", shipping={"name": "A B", "line1": "1 St", "city": "Dubai", "postal": "00000", "country": "UAE"})
    run(fulfilment.on_paid("o-abroad"))
    assert "India" in run(mdb.orders.find_one({"id": "o-abroad"}))["fulfil_note"]
    _order("o-studio", kind="design", product_id=None, product="tee3d", color="#111111", design_snapshot={"product": "tee3d", "color": "#111111"})
    run(fulfilment.on_paid("o-studio"))
    assert run(mdb.orders.find_one({"id": "o-studio"}))["fulfil_route"] == "inhouse"  # garment still in-house by default


def test_garment_matching_and_route_switch():
    s = c.put("/api/admin/fulfilment", json={"garments": {"tee3d": {"route": "qikink", "prefix": "MRnHs", "colors": {"#111111": "Bk"}}}}).json()
    assert s["garments"]["tee3d"]["route"] == "qikink" and s["garments"]["hoodie"]["prefix"] == "UHd"
    assert c.put("/api/admin/fulfilment", json={"garments": {"socks": {}}}).status_code == 400
    _order("o-studio2", kind="design", product_id=None, product="tee3d", color="#111111", design_snapshot={"product": "tee3d", "color": "#111111"})
    run(fulfilment.on_paid("o-studio2"))
    o = run(mdb.orders.find_one({"id": "o-studio2"}))
    assert o["fulfil_route"] == "inhouse" and "print-file" in o["fulfil_note"]  # step 3 not built yet
    assert c.put("/api/admin/orders/o-studio2/route", json={"route": "qikink"}).status_code == 400
    assert c.put("/api/admin/orders/o-nostock/route", json={"route": "inhouse"}).json()["fulfil_route"] == "inhouse"


def test_partner_link_opens_one_file_only():
    tok = core.make_partner_link("private/u1/design.png", 6)
    assert core.partner_link_ok(tok, "private/u1/design.png") and not core.partner_link_ok(tok, "private/u1/other.png")
    assert core._decode(tok) is None  # never a sign-in


def test_qikink_status_words():
    rs = qikink.read_status({"status": "Dispatch Ready", "shipping": {}})
    assert rs["ours"] == "printed" and not rs["awb"]
    assert qikink.read_status({"status": "Delivered"})["ours"] == "delivered"
    assert qikink.read_status({"status": "RTO Initiated"})["returned"] and qikink.read_status({"status": "Cancelled"})["cancelled"]
    assert qikink.sku_size("2xl") == "XXL"
