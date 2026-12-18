"""Qikink: automatic retries with growing waits, no duplicates when a lost reply hid a success, and one admin email."""
import asyncio
import os
from datetime import datetime, timedelta, timezone

import pytest
from mongomock_motor import AsyncMongoMockClient

import core
import fulfilment, qikink, orders_routes, shipping, files_routes, mailer

mdb = AsyncMongoMockClient()["t_retry"]
run = lambda co: asyncio.new_event_loop().run_until_complete(co)
state = {"fail": 0, "known": set(), "created": [], "emails": []}
OLD = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()


async def fake_call(method, path, payload=None, params=None):
    if path == "api/order/create":
        if state["fail"]:
            state["fail"] -= 1
            raise RuntimeError("Qikink timed out")
        state["created"].append(payload["order_number"])
        state["known"].add(payload["order_number"])
        return {"order_id": 555}
    if path == "api/order/list":
        n = params["order_reference_no"]
        return {"data": [{"order_id": 777, "status": "Pending"}] if n in state["known"] else []}
    raise AssertionError(path)


async def fake_email(to, subject, html, text, attachments=None):
    state["emails"].append((to, subject, text))
    return True


@pytest.fixture(autouse=True, scope="module")
def _env():
    mods = (fulfilment, qikink, orders_routes, shipping, files_routes)
    saved = (qikink.call, mailer.send_email, core.db, {m: m.db for m in mods})
    core.db = mdb
    for m in mods:
        m.db = mdb
    qikink.call, mailer.send_email = fake_call, fake_email
    os.environ.update(QIKINK_CLIENT_ID="1", QIKINK_CLIENT_SECRET="s", PUBLIC_API_URL="https://api.example.in", QIKINK_AUTO_SEND="1",
                      ADMIN_ALERT_EMAIL="owner@example.in")
    run(mdb.users.insert_one({"id": "u1", "email": "asha@example.com"}))
    run(mdb.catalog_products.insert_one({"id": "p1", "photos": ["/api/files/public/a/moon.png"], "stock": {"M": 3},
                                         "fulfilment": {"route": "qikink", "prefix": "MRnHs", "color_code": "Bk", "designs": [{"code": "HL1", "placement": "fr"}]}}))
    yield
    qikink.call, mailer.send_email, core.db, dbs = saved
    for m, d in dbs.items():
        m.db = d
    for k in ("QIKINK_CLIENT_ID", "QIKINK_CLIENT_SECRET", "PUBLIC_API_URL", "QIKINK_AUTO_SEND", "ADMIN_ALERT_EMAIL"):
        os.environ.pop(k, None)


def order(oid, **kw):
    o = {"id": oid, "user_id": "u1", "status": "paid", "kind": "catalog", "product_id": "p1", "design_name": "Moon", "size": "M", "qty": 1,
         "amount": 79900, "currency": "INR", "history": [], "created_at": OLD, "fulfil_route": "qikink",
         "shipping": {"name": "Asha Rao", "phone": "9876543210", "line1": "12 MG Road", "city": "Bengaluru", "state": "Karnataka",
                      "postal": "560001", "country": "India"}}
    o.update(kw)
    run(mdb.orders.insert_one(o))
    return oid


get = lambda oid: run(mdb.orders.find_one({"id": oid}))
due_now = lambda oid: run(mdb.orders.update_one({"id": oid}, {"$set": {"retry.next_at": OLD}}))


def test_retries_until_it_goes_through():
    oid = order("aaaa1111-0000")
    state["fail"] = 2
    assert run(fulfilment.retry_pass()) == 0
    o = get(oid)
    assert o["partner"]["status"] == "failed" and o["retry"]["tries"] == 1 and o["retry"]["next_at"] > datetime.now(timezone.utc).isoformat()
    assert run(fulfilment.retry_pass()) == 0  # waiting: not tried again yet
    assert get(oid)["retry"]["tries"] == 1
    due_now(oid)
    run(fulfilment.retry_pass())
    assert get(oid)["retry"]["tries"] == 2
    due_now(oid)
    assert run(fulfilment.retry_pass()) == 1
    o = get(oid)
    assert o["partner"]["status"] == "sent" and "retry" not in o and state["created"] == [qikink.order_number(oid, 3)]


def test_lost_reply_is_not_sent_twice():
    oid = order("bbbb2222-0000", partner={"name": "qikink", "status": "failed", "attempt": 1, "number": "dfbbbb22220000", "error": "timeout"})
    state["known"].add("dfbbbb22220000")  # Qikink did create it; only the reply was lost
    before = list(state["created"])
    assert run(fulfilment.retry_pass()) == 1
    o = get(oid)
    assert o["partner"]["status"] == "sent" and o["partner"]["recovered"] and state["created"] == before


def test_send_cut_off_halfway_is_recovered():
    oid = order("cccc3333-0000", partner={"status": "sending", "tried_at": OLD})
    state["known"].add(qikink.order_number(oid, 1))
    run(fulfilment.retry_pass())
    assert get(oid)["partner"]["status"] == "sent"
    oid2 = order("dddd4444-0000", partner={"status": "sending", "tried_at": OLD})  # never arrived: retried with a new number
    run(fulfilment.retry_pass())
    o = get(oid2)
    assert o["partner"]["status"] == "sent" and o["partner"]["number"] == qikink.order_number(oid2, 2)


def test_gives_up_and_emails_the_admin_once():
    oid = order("eeee5555-0000")
    state["fail"] = 99
    for _ in range(len(fulfilment.RETRY_DELAYS_MIN) + 1):
        due_now(oid)
        run(fulfilment.retry_pass())
    o = get(oid)
    assert o["retry"]["gave_up"] and "next_at" not in o["retry"] and o["retry"]["tries"] == 5
    due_now(oid)
    run(fulfilment.retry_pass())
    assert get(oid)["retry"]["tries"] == 5  # stopped: the admin sends it by hand
    state["fail"] = 0
    assert run(fulfilment.alert_pass()) == 1
    to, subject, text = state["emails"][-1]
    assert to == "owner@example.in" and "1 paid order not sent" in subject and "#EEEE5555" in text and "timed out" in text
    assert run(fulfilment.alert_pass()) == 0  # each order is emailed about once


def test_cancelled_and_inhouse_orders_left_alone():
    order("ffff6666-0000", status="cancelled")
    order("ffff7777-0000", fulfil_route="inhouse")
    before = list(state["created"])
    run(fulfilment.retry_pass())
    assert state["created"] == before
    assert get("ffff6666-0000").get("partner") is None
