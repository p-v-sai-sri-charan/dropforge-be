"""NimbusPost credentials: API key + secret (or email + password) log in for a token; if NimbusPost refuses that
login but an API key is set, calls fall back to the NP-API-KEY header."""
import asyncio
import os
import types

import shipping

np_call = shipping.np_call  # the real one (other test modules replace it)
run = lambda co: asyncio.new_event_loop().run_until_complete(co)


class Resp:
    def __init__(self, status, body):
        self.status_code, self._b = status, body

    def json(self):
        return self._b


def fake_http(login_ok: bool, seen: list):
    class Http:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None):
            seen.append(("login", json))
            return Resp(200, {"status": True, "data": "TOKEN"} if login_ok else {"status": False, "message": "Invalid credentials"})

        async def request(self, method, url, json=None, headers=None):
            seen.append(("call", headers))
            ok = headers.get("Authorization") == "Bearer TOKEN" or headers.get("NP-API-KEY") == "KEY1"
            return Resp(200 if ok else 401, {"status": ok, "data": {"ok": 1}, "message": "Unauthorized"})

    return types.SimpleNamespace(AsyncClient=Http)


def _env(**kw):
    for k in ("NIMBUSPOST_EMAIL", "NIMBUSPOST_PASSWORD", "NIMBUSPOST_API_KEY", "NIMBUSPOST_API_SECRET"):
        os.environ.pop(k, None)
    os.environ.update(NIMBUSPOST_PICKUP_PINCODE="500081", **kw)
    shipping._token.update(value=None, at=0.0)
    shipping._mode["value"] = None


def test_api_key_and_secret_log_in(monkeypatch):
    _env(NIMBUSPOST_API_KEY="api@user.in", NIMBUSPOST_API_SECRET="s3cret")
    seen = []
    monkeypatch.setattr(shipping, "httpx", fake_http(True, seen))
    assert shipping.nimbus_ready()
    assert run(np_call("GET", "x"))["status"]
    assert seen[0] == ("login", {"email": "api@user.in", "password": "s3cret"})
    assert seen[1][1]["Authorization"] == "Bearer TOKEN"


def test_falls_back_to_api_key_header(monkeypatch):
    _env(NIMBUSPOST_API_KEY="KEY1", NIMBUSPOST_API_SECRET="s3cret")
    seen = []
    monkeypatch.setattr(shipping, "httpx", fake_http(False, seen))
    assert run(np_call("GET", "x"))["status"]
    assert seen[-1][1]["NP-API-KEY"] == "KEY1"
    seen.clear()
    run(np_call("GET", "y"))  # remembered: no more login attempts
    assert [s[0] for s in seen] == ["call"]


def test_email_password_still_work(monkeypatch):
    _env(NIMBUSPOST_EMAIL="a@b.in", NIMBUSPOST_PASSWORD="pw")
    seen = []
    monkeypatch.setattr(shipping, "httpx", fake_http(True, seen))
    assert run(np_call("GET", "x"))["status"] and seen[0][1]["email"] == "a@b.in"


def test_not_ready_without_credentials():
    _env()
    assert not shipping.nimbus_ready()


def test_warehouse_id_replaces_pickup_address(monkeypatch):
    monkeypatch.setenv("NIMBUSPOST_WAREHOUSE_ID", "12345")
    assert shipping._pickup_fields() == {"warehouse_id": "12345"}
    monkeypatch.delenv("NIMBUSPOST_WAREHOUSE_ID")
    monkeypatch.setenv("NIMBUSPOST_PICKUP_PINCODE", "500081")
    assert shipping._pickup_fields()["pickup"]["pincode"] == "500081"
