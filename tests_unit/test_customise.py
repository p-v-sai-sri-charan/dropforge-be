"""Shop products the admin marks as customisable open as a copy in the studio; others (tie-dye, bleach art) never do."""
import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mongomock_motor import AsyncMongoMockClient

import core
import store_routes, files_routes, orders_routes, config_store

mdb = AsyncMongoMockClient()["t_customise"]
run = lambda co: asyncio.new_event_loop().run_until_complete(co)
ADMIN = {"id": "adm", "phone": "+919876543210"}
IMG = {"id": "l1", "kind": "image", "src": "/api/files/a/art.png", "print_src": "/api/files/a/art-big.png", "x": .5, "y": .5, "scale": 1, "rotation": 0}
BASE = {"category_ids": ["cat"], "name": "Moon Tee", "prices": {"INR": 799}, "stock": {"M": 5}}


@pytest.fixture(autouse=True, scope="module")
def _env():
    saved = {m: m.db for m in (store_routes, files_routes, orders_routes, config_store)}
    keep = (store_routes.check_pin, core.db)
    core.db = mdb
    for m in saved:
        m.db = mdb
    store_routes.check_pin = lambda *a: None
    run(mdb.categories.insert_one({"id": "cat", "name": "Tees"}))
    run(mdb.designs.insert_one({"id": "d1", "user_id": "adm", "name": "Moon", "product": "tee", "color": "#FFFFFF", "front": [IMG], "back": []}))
    run(mdb.files.insert_many([{"path": "a/art.png", "owner_id": "adm", "public": False, "is_deleted": False},
                               {"path": "a/art-big.png", "owner_id": "adm", "public": False, "is_deleted": False}]))
    yield
    for m, d in saved.items():
        m.db = d
    store_routes.check_pin, core.db = keep


app = FastAPI()
app.include_router(store_routes.router)
app.include_router(orders_routes.router)
app.dependency_overrides[core.current_user] = lambda: ADMIN
c = TestClient(app)


def test_needs_a_design():
    r = c.post("/api/admin/products", json={**BASE, "customisable": True})
    assert r.status_code == 400


def test_off_by_default_for_tie_dye():
    p = c.post("/api/admin/products", json={**BASE, "name": "Tie-dye Tee"}).json()
    assert p["customisable"] is False
    assert c.get(f"/api/catalog/products/{p['id']}/customise").status_code == 404


def test_customisable_product_opens_a_copy():
    p = c.post("/api/admin/products", json={**BASE, "design_id": "d1", "customisable": True}).json()
    assert p["customisable"] is True and p["design_id"] == "d1"
    pub = c.get(f"/api/catalog/products/{p['id']}").json()
    assert pub["customisable"] is True and "design" not in pub
    d = c.get(f"/api/catalog/products/{p['id']}/customise").json()
    assert d["product"] == "tee" and d["front"][0]["src"] == "/api/files/a/art.png"
    files = {f["path"]: f["public"] for f in run(mdb.files.find({}).to_list(10))}
    assert files == {"a/art.png": True, "a/art-big.png": False}  # previews viewable, full-size print file stays private

    # switching it off hides it again
    off = c.put(f"/api/admin/products/{p['id']}", json={**BASE, "design_id": "d1", "customisable": False}).json()
    assert off["customisable"] is False
    assert c.get(f"/api/catalog/products/{p['id']}/customise").status_code == 404


def test_creator_products_never_customisable():
    run(mdb.catalog_products.insert_one({"id": "crt", **BASE, "status": "active", "creator_id": "c1", "photos": [], "customisable": True,
                                         "design": {"id": "x", "product": "tee", "front": [IMG], "back": []}}))
    c.put("/api/admin/products/crt", json={**BASE, "customisable": True})
    assert c.get("/api/catalog/products/crt/customise").status_code == 404
    assert run(mdb.catalog_products.find_one({"id": "crt"}))["design"]["id"] == "x"  # the creator's design isn't touched


def test_copy_costs_at_least_the_product():
    p = c.post("/api/admin/products", json={**BASE, "name": "Peak Tee", "prices": {"INR": 899}, "design_id": "d1", "customisable": True}).json()
    d = c.get(f"/api/catalog/products/{p['id']}/customise").json()
    q = lambda: c.post("/api/orders/quote", json={"design_id": "copy1", "size": "M", "qty": 1, "currency": "INR"}).json()["subtotal"]
    run(mdb.designs.insert_one({"id": "copy1", "user_id": "adm", "name": "My Peak", **d, "source_product": p["id"]}))
    assert q() == 89900  # garment alone would be 799
    run(mdb.designs.update_one({"id": "copy1"}, {"$unset": {"source_product": ""}}))
    assert q() == 79900
