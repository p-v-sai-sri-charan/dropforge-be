"""Print-file uploads straight to R2 (admin and approved creators): start -> PUT -> finish (check + studio preview)."""
import asyncio
import io

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mongomock_motor import AsyncMongoMockClient
from PIL import Image

import core
import files_routes
import storage

mdb = AsyncMongoMockClient()["t_large"]
bucket_store: dict = {}


@pytest.fixture(autouse=True, scope="module")
def _setup():
    core.db = mdb
    files_routes.db = mdb
    saved = {k: getattr(storage, k) for k in ("r2_ready", "upload_backend", "presign_put", "r2_size", "r2_get", "r2_put", "r2_delete", "bucket")}
    storage.r2_ready = lambda: True
    storage.upload_backend = lambda: "r2"
    storage.bucket = lambda public=False: "pub" if public else "priv"
    storage.presign_put = lambda b, k, ct, seconds=900: f"https://r2.example/{b}/{k}?sig=1"
    storage.r2_size = lambda b, k: len(bucket_store[(b, k)]) if (b, k) in bucket_store else None
    storage.r2_get = lambda b, k: bucket_store[(b, k)]
    storage.r2_put = lambda b, k, data, ct, cache=None: bucket_store.__setitem__((b, k), data)
    storage.r2_delete = lambda b, keys: [bucket_store.pop((b, k), None) for k in keys]
    yield
    for k, v in saved.items():
        setattr(storage, k, v)


app = FastAPI()
app.include_router(files_routes.router)
c = TestClient(app)
run = lambda co: asyncio.new_event_loop().run_until_complete(co)
run(mdb.users.insert_many([{"id": "cr", "phone": "+919000000001"}, {"id": "cu", "phone": "+919000000002"}]))
run(mdb.creators.insert_one({"user_id": "cr", "status": "approved"}))
H = lambda uid: {"Authorization": f"Bearer {core.make_token(uid)}"}


def png(w=3000, h=2000, dpi=300) -> bytes:
    out = io.BytesIO()
    Image.new("RGBA", (w, h), (23, 63, 173, 255)).save(out, "PNG", dpi=(dpi, dpi))
    return out.getvalue()


def put(start: dict, data: bytes):
    """What the app does with the one-time link (here: straight into the fake bucket)."""
    up = run(mdb.large_uploads.find_one({"id": start["id"]}))
    bucket_store[(up["bucket"], up["key"])] = data


def test_customers_cannot_use_large_uploads():
    assert c.post("/api/uploads/large", json={"size": 20_000_000}, headers=H("cu")).status_code == 403


def test_creator_upload_keeps_original_and_makes_preview():
    data = png()
    r = c.post("/api/uploads/large", json={"size": len(data)}, headers=H("cr"))
    assert r.status_code == 200 and r.json()["url"].startswith("https://r2.example/")
    put(r.json(), data)
    f = c.post(f"/api/uploads/large/{r.json()['id']}/finish", headers=H("cr"))
    assert f.status_code == 200, f.text
    out = f.json()
    assert (out["width"], out["height"], out["dpi"]) == (3000, 2000, 300)
    assert out["print_url"].startswith("/api/files/r2/") and out["url"] != out["print_url"]
    prev = run(mdb.files.find_one({"path": out["url"][len("/api/files/"):]}))
    assert Image.open(io.BytesIO(bucket_store[(prev["bucket"], prev["key"])])).size[0] == files_routes.PREVIEW_W
    orig = run(mdb.files.find_one({"path": out["print_url"][len("/api/files/"):]}))
    assert orig["print_master"] and orig["size"] == len(data) and not orig["public"]
    # finishing twice does nothing
    assert c.post(f"/api/uploads/large/{r.json()['id']}/finish", headers=H("cr")).status_code == 404


def test_size_mismatch_and_non_png_are_rejected_and_deleted():
    data = png(800, 600)
    r = c.post("/api/uploads/large", json={"size": len(data) + 5}, headers=H("cr")).json()
    put(r, data)
    assert c.post(f"/api/uploads/large/{r['id']}/finish", headers=H("cr")).status_code == 400
    up = run(mdb.large_uploads.find_one({"id": r["id"]}))
    assert (up["bucket"], up["key"]) not in bucket_store and up["status"] == "rejected"

    jpg = b"\xff\xd8\xff" + b"0" * 1000
    r = c.post("/api/uploads/large", json={"size": len(jpg)}, headers=H("cr")).json()
    put(r, jpg)
    assert "PNG" in c.post(f"/api/uploads/large/{r['id']}/finish", headers=H("cr")).json()["detail"]


def test_too_big_refused_up_front():
    assert c.post("/api/uploads/large", json={"size": files_routes.LARGE_MAX + 1}, headers=H("cr")).status_code == 413


def test_other_users_cannot_finish_my_upload():
    data = png(500, 500)
    r = c.post("/api/uploads/large", json={"size": len(data)}, headers=H("cr")).json()
    put(r, data)
    assert c.post(f"/api/uploads/large/{r['id']}/finish", headers=H("cu")).status_code == 404
