"""NimbusPost API v2: every call carries x-api-key + x-api-secret; errors come back as readable messages."""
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


def fake_http(seen: list, status=200, body=None):
    class Http:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def request(self, method, url, json=None, headers=None):
            seen.append((method, url, headers, json))
            return Resp(status, body if body is not None else {"data": {"ok": 1}})

    return types.SimpleNamespace(AsyncClient=Http)


def _env(monkeypatch, **kw):
    for k in ("NIMBUSPOST_API_KEY", "NIMBUSPOST_API_SECRET", "NIMBUSPOST_API_URL", "NIMBUSPOST_WAREHOUSE_ID"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("NIMBUSPOST_PICKUP_PINCODE", "500081")
    for k, v in kw.items():
        monkeypatch.setenv(k, v)


def test_key_and_secret_headers_on_v2(monkeypatch):
    _env(monkeypatch, NIMBUSPOST_API_KEY="npk_abc", NIMBUSPOST_API_SECRET="s3cret")
    seen = []
    monkeypatch.setattr(shipping, "httpx", fake_http(seen))
    assert shipping.nimbus_ready()
    assert run(np_call("POST", "orders", {"a": 1}))["data"]["ok"] == 1
    method, url, headers, _ = seen[0]
    assert url == "https://api-v2.nimbuspost.com/v2/orders"
    assert headers["x-api-key"] == "npk_abc" and headers["x-api-secret"] == "s3cret" and "Authorization" not in headers


def test_errors_are_readable(monkeypatch):
    _env(monkeypatch, NIMBUSPOST_API_KEY="npk_abc", NIMBUSPOST_API_SECRET="bad")
    monkeypatch.setattr(shipping, "httpx", fake_http([], 401, {}))
    try:
        run(np_call("GET", "couriers"))
        raise AssertionError("should fail")
    except RuntimeError as e:
        assert "refused" in str(e)
    monkeypatch.setattr(shipping, "httpx", fake_http([], 422, {"message": "Validation failed", "errors": [{"field": "warehouse_id", "message": "not found"}]}))
    try:
        run(np_call("POST", "shipments", {}))
        raise AssertionError("should fail")
    except RuntimeError as e:
        assert "warehouse_id: not found" in str(e)


def test_not_ready_without_key_and_secret(monkeypatch):
    _env(monkeypatch, NIMBUSPOST_API_KEY="npk_abc")
    assert not shipping.nimbus_ready()


def test_booking_needs_warehouse(monkeypatch):
    _env(monkeypatch, NIMBUSPOST_API_KEY="npk_abc", NIMBUSPOST_API_SECRET="s")
    try:
        run(shipping.book_shipment({"id": "x", "amount": 100}))
        raise AssertionError("should fail")
    except RuntimeError as e:
        assert "NIMBUSPOST_WAREHOUSE_ID" in str(e)


def test_state_abbreviations(monkeypatch):
    assert shipping.state_abbr("Karnataka") == "KA" and shipping.state_abbr("NCT of Delhi") == "DL" and shipping.state_abbr("Orissa") == "OD"
    monkeypatch.setenv("NIMBUSPOST_STATE_TG", "TS")
    assert shipping.state_abbr("Telangana") == "TS"
    assert shipping.state_code("Karnataka") == "29"  # GST codes unchanged


def test_order_number_changes_after_cancel():
    o = {"id": "3f2a9c1e-7b4d-4e8f-9a0b-1c2d3e4f5a6b"}
    assert shipping.order_number(o) == "3F2A9C1E7B4D4E8F"
    assert shipping.order_number({**o, "np_attempts": 1}) == "3F2A9C1E7B4D4E8F-2"
