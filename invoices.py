"""Invoices for paid orders, as PDF.

With a GSTIN set (GSTIN=...) this is a "Tax Invoice" per Rule 46 of the CGST Rules: supplier name/address/GSTIN,
a sequential number per financial year (max 16 characters), date, customer name and address, place of supply,
HSN code, quantity, taxable value, GST rate and amount (CGST + SGST inside the seller's state, IGST otherwise).
Prices on the site include GST, so the tax is worked back out of the price paid.

GST on clothing (since 22 Sep 2025): 5% when the sale value is up to Rs 2,500 per piece, 18% above it. The HSN codes
and rates below are sensible defaults for printed tees / hoodies / totes - have your CA confirm them; override with
GST_HSN_<PRODUCT>="hsn" and GST_RATE_<PRODUCT>="5" (fixed rate) if needed.

Without a GSTIN the document is a plain "Invoice" with no tax lines.
"""
import os
from datetime import datetime, timezone
from typing import Optional

from fpdf import FPDF

from core import IST, db
from shipping import pincode_info, state_code

HSN = {"tee": "6109", "tee3d": "6109", "croptop": "6109", "sleeveless": "6109", "hoodie": "6110", "sweatshirt": "6110", "tote": "4202", "catalog": "6109"}
LABEL = {"tee": "T-shirt", "tee3d": "T-shirt", "croptop": "Crop top", "sleeveless": "Sleeveless tee", "hoodie": "Hoodie", "sweatshirt": "Sweatshirt",
         "tote": "Tote bag", "catalog": "Printed apparel"}
THRESHOLD = 2500  # rupees per piece, before tax


def _env(k: str, d: str = "") -> str:
    return os.environ.get(k, d).strip()


def gst_rate(product: str, per_piece_incl: float) -> float:
    fixed = _env(f"GST_RATE_{product.upper()}")
    if fixed:
        return float(fixed)
    return 5.0 if per_piece_incl / 1.05 <= THRESHOLD else 18.0


def financial_year(d: datetime) -> str:
    y = d.year if d.month >= 4 else d.year - 1
    return f"{y % 100:02d}-{(y + 1) % 100:02d}"


async def assign_number(order: dict) -> str:
    """Next number in this financial year's series (atomic, never reused): e.g. DF/26-27/00042."""
    if order.get("invoice_no"):
        return order["invoice_no"]
    paid = datetime.fromisoformat(order.get("paid_at") or datetime.now(timezone.utc).isoformat()).astimezone(IST)
    fy = financial_year(paid)
    c = await db.counters.find_one_and_update({"_id": f"invoice-{fy}"}, {"$inc": {"seq": 1}}, upsert=True, return_document=True)
    if c is None or "seq" not in c:  # some drivers return the old document
        c = await db.counters.find_one({"_id": f"invoice-{fy}"})
    prefix = _env("INVOICE_PREFIX", "DF")[:4]
    no = f"{prefix}/{fy}/{c['seq']:05d}"[:16]
    r = await db.orders.update_one({"_id": order["_id"], "invoice_no": {"$exists": False}}, {"$set": {"invoice_no": no, "invoice_date": paid.date().isoformat()}})
    if not r.modified_count:  # someone else numbered it at the same moment: use theirs
        no = (await db.orders.find_one({"_id": order["_id"]}, {"invoice_no": 1}))["invoice_no"]
    return no


async def compute(order: dict) -> dict:
    """All the numbers on the invoice (rupees, 2 decimals)."""
    sh = order.get("shipping") or {}
    product = order.get("product", "catalog")
    qty = max(1, int(order.get("qty", 1)))
    total = order["amount"] / 100
    registered = bool(_env("GSTIN"))
    rate = gst_rate(product, total / qty) if registered else 0.0
    taxable = round(total / (1 + rate / 100), 2)
    tax = round(total - taxable, 2)
    state = sh.get("state") or ""
    if not state and str(sh.get("postal", "")).isdigit():
        info = await pincode_info(str(sh["postal"]))
        state = (info or {}).get("state", "")
    seller_state = _env("BUSINESS_STATE")
    india = order.get("currency") == "INR"
    same = india and state_code(state) and state_code(state) == state_code(seller_state)
    return {
        "product": product, "qty": qty, "hsn": _env(f"GST_HSN_{product.upper()}") or HSN.get(product, "6109"),
        "desc": f"{order.get('design_name', 'Design')} - {LABEL.get(product, 'Apparel')}, size {order.get('size', '')}",
        "unit": round(order.get("unit_amount", order["amount"] / qty) / 100, 2), "discount": round(order.get("discount", 0) / 100, 2),
        "total": total, "taxable": taxable, "rate": rate, "tax": tax,
        "cgst": round(tax / 2, 2) if same else 0.0, "sgst": round(tax - round(tax / 2, 2), 2) if same else 0.0, "igst": 0.0 if same else tax,
        "place": f"{state} ({state_code(state)})" if state_code(state) else (state or sh.get("country", "")),
        "currency": order.get("currency", "INR"), "registered": registered,
    }


class _PDF(FPDF):
    def normalize_text(self, text):  # built-in fonts are Latin-1 only: names in other scripts become "?" instead of failing
        return super().normalize_text(str(text).encode("latin-1", "replace").decode("latin-1"))


def _money(v: float, cur: str) -> str:
    return f"{cur} {v:,.2f}"


async def render(order: dict) -> bytes:
    no = await assign_number(order)
    order = await db.orders.find_one({"_id": order["_id"]})
    n = await compute(order)
    sh = order.get("shipping") or {}
    cur = n["currency"]
    pdf = _PDF(format="A4")
    pdf.set_auto_page_break(True, 15)
    pdf.add_page()
    pdf.set_font("Helvetica", "B", 18)
    pdf.cell(0, 10, "Tax Invoice" if n["registered"] else "Invoice", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 9)
    seller = [_env("BUSINESS_NAME", "DropForge"), _env("BUSINESS_ADDRESS"), _env("BUSINESS_STATE")]
    if n["registered"]:
        seller.append(f"GSTIN: {_env('GSTIN')}")
    seller += [x for x in (_env("BUSINESS_EMAIL"), _env("BUSINESS_PHONE")) if x]
    y0 = pdf.get_y()
    pdf.multi_cell(95, 5, "\n".join(s for s in seller if s))
    pdf.set_xy(110, y0)
    pdf.multi_cell(90, 5, f"Invoice no: {no}\nInvoice date: {order.get('invoice_date')}\nOrder: #{order['id'][:8].upper()}\n"
                          f"Payment: {order.get('payment_id', '-')}\nPlace of supply: {n['place']}\nReverse charge: No", align="R")
    pdf.ln(4)
    pdf.set_font("Helvetica", "B", 10)
    pdf.cell(0, 6, "Bill / ship to", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 9)
    addr = [sh.get("name", ""), sh.get("line1", ""), sh.get("line2", ""), f"{sh.get('city', '')} {sh.get('postal', '')}".strip(), sh.get("state", ""),
            sh.get("country", ""), sh.get("phone", "")]
    pdf.multi_cell(0, 5, "\n".join(a for a in addr if a))
    pdf.ln(4)
    # line items
    cols = [("Description", 70), ("HSN", 18), ("Qty", 12), ("Price", 28), ("Taxable value", 32), ("GST", 30)]
    pdf.set_font("Helvetica", "B", 9)
    pdf.set_fill_color(235, 238, 245)
    for name, w in cols:
        pdf.cell(w, 7, name, border=1, fill=True)
    pdf.ln()
    pdf.set_font("Helvetica", "", 9)
    gst_txt = f"{n['rate']:g}%  {_money(n['tax'], cur)}" if n["registered"] else "-"
    for txt, w in zip([n["desc"][:42], n["hsn"], str(n["qty"]), _money(n["unit"], cur), _money(n["taxable"], cur), gst_txt], [w for _, w in cols]):
        pdf.cell(w, 7, txt, border=1)
    pdf.ln(10)
    rows = []
    if n["discount"]:
        rows.append((f"Discount ({order.get('discount_label') or 'offer'})", f"- {_money(n['discount'], cur)}"))
    rows.append(("Taxable value", _money(n["taxable"], cur)))
    if n["registered"]:
        if n["igst"]:
            rows.append((f"IGST @ {n['rate']:g}%", _money(n["igst"], cur)))
        else:
            rows += [(f"CGST @ {n['rate'] / 2:g}%", _money(n["cgst"], cur)), (f"SGST @ {n['rate'] / 2:g}%", _money(n["sgst"], cur))]
    rows.append(("Shipping", _money(0, cur)))
    for label, val in rows:
        pdf.cell(150, 6, label, align="R")
        pdf.cell(40, 6, val, align="R", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "B", 11)
    pdf.cell(150, 8, "Total (cash on delivery)" if order.get("payment_method") == "cod" else "Total paid", align="R")
    pdf.cell(40, 8, _money(n["total"], cur), align="R", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(6)
    pdf.set_font("Helvetica", "", 8)
    note = "Prices include GST. " if n["registered"] else ""
    pdf.multi_cell(0, 4, note + "This is a computer-generated invoice and does not need a signature.")
    return bytes(pdf.output())


def filename(order: dict) -> str:
    return f"invoice-{(order.get('invoice_no') or order['id'][:8]).replace('/', '-')}.pdf"
