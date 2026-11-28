import asyncio, os
from mongomock_motor import AsyncMongoMockClient
import core
mdb = AsyncMongoMockClient()["t_invoices"]
import invoices, shipping
import pytest


@pytest.fixture(autouse=True, scope="module")
def _this_modules_db():
    core.db = mdb
    invoices.db = mdb
    shipping.db = mdb
    os.environ.update(GSTIN="36ABCDE1234F1Z5", BUSINESS_NAME="DropForge Studio", BUSINESS_STATE="Telangana", BUSINESS_ADDRESS="Hyderabad")


run = lambda co: asyncio.new_event_loop().run_until_complete(co)


def order(i, amount, state, qty=1, product="tee", paid="2026-11-28T06:00:00+00:00"):
    return {"id": f"ord{i}xxxxxxxx", "user_id": "u", "status": "paid", "amount": amount, "unit_amount": amount // qty, "qty": qty, "currency": "INR",
            "product": product, "design_name": "Moon Tee", "size": "M", "paid_at": paid, "payment_id": "pay_1",
            "shipping": {"name": "Asha Rāo", "line1": "1 Road", "city": "X", "state": state, "postal": "500032", "country": "India"}}


def test_same_state_splits_cgst_sgst_and_numbers_in_sequence():
    run(mdb.orders.insert_many([order(1, 105000, "Telangana"), order(2, 105000, "Karnataka"), order(3, 300000, "Telangana")]))
    o1, o2, o3 = (run(mdb.orders.find_one({"id": f"ord{i}xxxxxxxx"})) for i in (1, 2, 3))
    n1 = run(invoices.compute(o1))
    assert n1["rate"] == 5 and n1["taxable"] == 1000.0 and n1["cgst"] == 25.0 and n1["sgst"] == 25.0 and n1["igst"] == 0
    n2 = run(invoices.compute(o2))
    assert n2["igst"] == 50.0 and n2["cgst"] == 0 and n2["place"] == "Karnataka (29)"  # other state -> IGST
    assert run(invoices.compute(o3))["rate"] == 18  # Rs 3,000 a piece is above the Rs 2,500 line
    assert [run(invoices.assign_number(o)) for o in (o1, o2)] == ["DF/26-27/00001", "DF/26-27/00002"]
    assert run(invoices.assign_number(run(mdb.orders.find_one({"id": "ord1xxxxxxxx"})))) == "DF/26-27/00001"  # never renumbered
    pdf = run(invoices.render(o3))
    assert pdf[:4] == b"%PDF" and len(pdf) > 1000  # non-Latin names don't break it


def test_per_piece_threshold_and_unregistered():
    assert invoices.gst_rate("tee", 2625) == 5 and invoices.gst_rate("tee", 2626) == 18  # 2625/1.05 = 2500
    os.environ["GSTIN"] = ""
    n = run(invoices.compute(order(9, 99900, "Telangana")))
    assert n["registered"] is False and n["tax"] == 0 and n["taxable"] == 999.0
    os.environ["GSTIN"] = "36ABCDE1234F1Z5"
