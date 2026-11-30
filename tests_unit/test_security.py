"""Session vs link (media) tokens, sign-out-everywhere, upload size cap, security headers."""
import asyncio

import pytest
from fastapi import Depends, FastAPI, Request
from fastapi.testclient import TestClient
from mongomock_motor import AsyncMongoMockClient

import core
import auth_routes
import files_routes

mdb = AsyncMongoMockClient()["t_security"]


@pytest.fixture(autouse=True, scope="module")
def _db():
    core.db = mdb
    for m in (auth_routes, files_routes):
        m.db = mdb


app = FastAPI()
app.include_router(auth_routes.router)
app.include_router(files_routes.router)


@app.get("/api/orders/{oid}/invoice.pdf")  # stand-in for a link route that accepts ?token=
async def fake_invoice(oid: str, user: dict = Depends(core.current_user)):
    return {"user": user["id"]}


@app.get("/api/private")  # stand-in for an ordinary API route
async def private(request: Request, user: dict = Depends(core.current_user)):
    return {"user": user["id"]}


c = TestClient(app)
run = lambda co: asyncio.new_event_loop().run_until_complete(co)
run(mdb.users.insert_one({"id": "u1", "phone": "+919876543210"}))
H = lambda t: {"Authorization": f"Bearer {t}"}


def test_media_token_only_works_on_links():
    session = core.make_token("u1")
    media = c.get("/api/auth/media-token", headers=H(session)).json()["token"]
    assert c.get("/api/orders/o1/invoice.pdf", params={"token": media}).status_code == 200
    assert c.get("/api/private", headers=H(media)).status_code == 401  # never a session
    assert c.get("/api/private", params={"token": media}).status_code == 401
    assert c.get("/api/private", params={"token": session}).status_code == 401  # query tokens ignored off link routes
    assert c.get("/api/private", headers=H(session)).status_code == 200


def test_logout_everywhere_invalidates_old_tokens():
    old = core.make_token("u1", 0)
    old_media = core.make_media_token("u1", 0)
    r = c.post("/api/auth/logout-all", headers=H(old))
    assert r.status_code == 200
    new = r.json()["token"]
    assert c.get("/api/private", headers=H(old)).status_code == 401
    assert c.get("/api/orders/o1/invoice.pdf", params={"token": old_media}).status_code == 401
    assert c.get("/api/private", headers=H(new)).status_code == 200


def test_oversized_upload_refused_without_reading_it_all():
    tok = core.make_token("u1", run(mdb.users.find_one({"id": "u1"}))["token_v"])
    big = b"\x89PNG" + b"0" * (files_routes.MAX_BYTES + 10)
    r = c.post("/api/upload", headers=H(tok), files={"file": ("a.png", big, "image/png")})
    assert r.status_code == 413


def test_security_headers():
    import os

    os.environ.setdefault("ANTHROPIC_API_KEY", "test")
    import server

    sc = TestClient(server.app)
    r = sc.get("/api/health")
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert r.headers["Referrer-Policy"] == "no-referrer"
    assert r.headers["X-Frame-Options"] == "DENY"
    assert "default-src 'none'" in r.headers["Content-Security-Policy"]
