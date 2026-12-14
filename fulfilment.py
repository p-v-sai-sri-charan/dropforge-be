"""Who prints and ships each order: "inhouse" (our own print team + NimbusPost, as before) or a print partner (Qikink).

- Per garment (admin "Print partner" page): tees -> Qikink, hoodies -> in-house, ... with each of our colours matched to
  the partner's colour code. Studio and creator designs follow their garment.
- Per admin product: in-house, or Qikink with the partner garment, colour and the design code saved in Qikink.
- Per order: decided when it's paid. Anything the partner can't make (colour/size not in its catalogue, outside India,
  missing design code...) goes in-house automatically, with the reason shown to the admin.

Nothing is sent anywhere unless the partner is configured. QIKINK_AUTO_SEND=1 sends as soon as an order is paid; otherwise
the admin presses Send. A check every 30 minutes brings back the partner's status, courier and tracking link.
"""
import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Literal, Optional

from fastapi import APIRouter, File, Header, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field, field_validator

import qikink
from core import check_pin, client_ip, db, make_partner_link

router = APIRouter(prefix="/api")
logger = logging.getLogger(__name__)
SYNC_EVERY = 30 * 60
GARMENTS = ("tee", "tee3d", "hoodie", "sweatshirt", "sleeveless", "croptop", "tote")
# Our palette -> Qikink colour codes (admins can change these). Teal has no Qikink match.
DEFAULT_COLORS = {"#FFFFFF": "Wh", "#111111": "Bk", "#C8102E": "Rd", "#1F3A93": "Nb", "#2E7D32": "Gn", "#F2C94C": "MYl",
                  "#9E9E9E": "Gm", "#FF4400": "or", "#E8D5B7": "Be", "#6A1B9A": "Pu", "#F8BBD0": "LBp"}
DEFAULT_PREFIX = {"tee": "MRnHs", "tee3d": "MRnHs", "hoodie": "UHd", "sweatshirt": "USs", "sleeveless": "MRnSl", "croptop": "FCpTp", "tote": "UTbZp"}


class PartnerError(RuntimeError):
    """The partner's API refused or failed (vs. our own checks)."""


class GarmentMap(BaseModel):
    route: Literal["inhouse", "qikink"] = "inhouse"
    prefix: str = Field(default="", max_length=20, pattern=r"^[A-Za-z0-9]*$")
    colors: Dict[str, str] = {}  # "#RRGGBB" -> Qikink colour code ("" = not available)

    @field_validator("colors")
    @classmethod
    def clean(cls, v):
        out = {}
        for k, c in list(v.items())[:40]:
            k, c = k.strip().upper(), c.strip()
            if len(k) == 7 and k.startswith("#") and len(c) <= 10 and (c == "" or c.replace("_", "").isalnum()):
                out[k] = c
        return out


class Settings(BaseModel):
    garments: Dict[str, GarmentMap] = {}


def _defaults() -> Settings:
    return Settings(garments={g: GarmentMap(prefix=DEFAULT_PREFIX[g], colors=dict(DEFAULT_COLORS)) for g in GARMENTS})


async def load_settings() -> Settings:
    doc = await db.settings.find_one({"key": "fulfilment"}, {"_id": 0, "key": 0})
    s = _defaults()
    if doc:
        for g, v in (doc.get("garments") or {}).items():
            if g in GARMENTS:
                s.garments[g] = GarmentMap(**v)
    return s


def partner_ready() -> bool:
    return qikink.configured() and bool(os.environ.get("PUBLIC_API_URL", "").strip())


def auto_send() -> bool:
    return os.environ.get("QIKINK_AUTO_SEND", "0").strip() in ("1", "true", "yes")


def link_hours() -> float:
    try:
        return max(1.0, min(72.0, float(os.environ.get("QIKINK_LINK_HOURS", "6"))))
    except ValueError:
        return 6.0


def file_link(src: str) -> str:
    """A download link to one of our files that the partner can open for QIKINK_LINK_HOURS."""
    path = src.removeprefix("/api/files/")
    return f"{os.environ['PUBLIC_API_URL'].strip().rstrip('/')}{src}?pt={make_partner_link(path, link_hours())}"


# ---------------------------------------------------------------- deciding the route
async def plan(order: dict) -> dict:
    """{"route": "qikink"|"inhouse", "note": why in-house (if the partner was wanted), "sku", "designs"}."""
    inhouse = lambda note="": {"route": "inhouse", "note": note}
    if order.get("kind") == "catalog" and order.get("product_id"):
        p = await db.catalog_products.find_one({"id": order["product_id"]}, {"_id": 0, "fulfilment": 1, "photos": 1, "design_id": 1})
        f = (p or {}).get("fulfilment") or {}
        if f.get("route") != "qikink":
            if (p or {}).get("design_id"):  # creator product: follows the garment of its design
                return await _studio_plan(order, ((order.get("design_snapshot") or {}).get("design") or {}))
            return inhouse()
        code = (f.get("color_codes") or {}).get(str(order.get("color") or "").upper()) or f.get("color_code")
        if not (f.get("prefix") and code and f.get("designs")):
            return inhouse(f"No Qikink colour set for {order.get('color_name') or 'this colour'}" if f.get("prefix") and f.get("designs")
                           else "This product's Qikink garment, colour or design code isn't filled in")
        photos = (p or {}).get("photos") or []
        mock = order.get("photo") or (photos[0] if photos else None)
        if not mock:
            return inhouse("Qikink needs a mockup image: add a product photo")
        sku = f"{f['prefix']}-{code}-{qikink.sku_size(order.get('size', ''))}"
        designs = [{"code": d["code"], "placement": d.get("placement", "fr"), "mockup": file_link(mock)} for d in f["designs"]]
        return await _check({"route": "qikink", "sku": sku, "designs": designs}, order)
    return await _studio_plan(order, order.get("design_snapshot") or {})


async def _studio_plan(order: dict, design: dict) -> dict:
    garment = design.get("product") or order.get("product")
    s = await load_settings()
    gm = s.garments.get(garment)
    if not gm or gm.route != "qikink":
        return {"route": "inhouse", "note": ""}
    code = gm.colors.get(str(design.get("color") or order.get("color") or "").upper())
    if not code:
        return {"route": "inhouse", "note": "Qikink has no match for this colour"}
    if not (design.get("front") or design.get("back")):
        return {"route": "inhouse", "note": "This design has no artwork to send"}
    return await _check({"route": "qikink", "sku": f"{gm.prefix}-{code}-{qikink.sku_size(order.get('size', ''))}", "studio": design}, order)


async def studio_designs(o: dict, design: dict) -> list:
    """Flattens each printed side into one PNG (stored once per order) -> Qikink design entries with new design codes."""
    import printfile

    files = await printfile.print_files(o, design)
    if not files:
        raise RuntimeError("This design has no printable artwork")
    base = "df" + "".join(ch for ch in o["id"].lower() if ch.isalnum())[:12]
    mock_src = design.get("mockup") or design.get("thumb")
    out = []
    for side, place in (("front", "fr"), ("back", "bk")):
        f = files.get(side)
        if not f:
            continue
        out.append({"code": f"{base}{place}"[:20], "placement": place, "link": file_link(f["src"]),
                    "mockup": file_link(mock_src if mock_src and str(mock_src).startswith("/api/files/") else f["src"]),
                    "width": f["width_in"], "height": f["height_in"]})
    return out


async def _check(p: dict, order: dict) -> dict:
    country = str((order.get("shipping") or {}).get("country", "")).strip().lower()
    if country not in ("india", "in"):
        return {"route": "inhouse", "note": "Qikink only ships within India"}
    if await db.qikink_skus.count_documents({}, limit=1) and not await qikink.has_sku(p["sku"]):
        return {"route": "inhouse", "note": f"Qikink doesn't stock {p['sku']} (colour/size)"}
    return p


async def on_paid(order_id: str):
    """Called once when an order is paid: records the route, and sends it to the partner if auto-send is on."""
    try:
        o = await db.orders.find_one({"id": order_id})
        if not o or o.get("fulfil_route"):
            return
        p = await plan(o)
        await db.orders.update_one({"_id": o["_id"]}, {"$set": {"fulfil_route": p["route"], "fulfil_note": p.get("note", "")}})
        if p["route"] == "qikink" and auto_send() and partner_ready():
            await send(await db.orders.find_one({"_id": o["_id"]}))
    except Exception as e:
        logger.warning("fulfilment for %s failed: %s", order_id, e)


# ---------------------------------------------------------------- sending
async def _email_and_state(o: dict) -> tuple:
    from shipping import pincode_info

    u = await db.users.find_one({"id": o.get("user_id")}, {"email": 1}) or {}
    email = u.get("email") or os.environ.get("QIKINK_FALLBACK_EMAIL", "").strip() or os.environ.get("SUPPORT_CONTACT", "").strip()
    sh = o.get("shipping") or {}
    state = sh.get("state") or ((await pincode_info(str(sh.get("postal", "")))) or {}).get("state", "")
    return email, state


async def send(o: dict) -> dict:
    """Sends a paid order to Qikink. Raises RuntimeError with the reason; the order records success or failure."""
    if o["status"] not in ("paid", "printed"):
        raise RuntimeError("Only paid orders can be sent")
    if (o.get("partner") or {}).get("status") == "sent":
        raise RuntimeError("Already sent to Qikink")
    if not partner_ready():
        raise RuntimeError("Qikink isn't set up: add QIKINK_CLIENT_ID, QIKINK_CLIENT_SECRET and PUBLIC_API_URL")
    p = await plan(o)
    if p["route"] != "qikink":
        await db.orders.update_one({"_id": o["_id"]}, {"$set": {"fulfil_route": "inhouse", "fulfil_note": p.get("note", "")}})
        raise RuntimeError(p.get("note") or "This order is printed in-house")
    if p.get("studio") is not None:
        p["designs"] = await studio_designs(o, p["studio"])
    if not p.get("designs"):
        raise RuntimeError("No print file for this design yet")
    email, state = await _email_and_state(o)
    if "@" not in email:
        raise RuntimeError("The customer has no email; set QIKINK_FALLBACK_EMAIL")
    attempt = int((o.get("partner") or {}).get("attempt") or 0) + 1
    number = qikink.order_number(o["id"], attempt)
    payload = qikink.build_order(o, number, p["sku"], p["designs"], email, state)
    now = datetime.now(timezone.utc).isoformat()
    # claim it first: a customer cancelling, or a second click, can't race the send
    claimed = await db.orders.update_one({"_id": o["_id"], "status": {"$in": ["paid", "printed"]}, "partner.status": {"$nin": ["sent", "sending"]}},
                                         {"$set": {"partner.status": "sending", "partner.tried_at": now}})
    if not claimed.modified_count:
        raise RuntimeError("This order changed meanwhile (cancelled, or already being sent)")
    try:
        qid = await qikink.create_order(payload)
    except RuntimeError as e:
        await db.orders.update_one({"_id": o["_id"]}, {"$set": {"fulfil_route": "qikink", "partner": {
            "name": "qikink", "status": "failed", "error": str(e), "attempt": attempt, "number": number, "tried_at": now}}})
        raise PartnerError(f"Qikink: {e}")
    await db.orders.update_one({"_id": o["_id"]}, {"$set": {"fulfil_route": "qikink", "fulfil_note": "", "partner": {
        "name": "qikink", "status": "sent", "order_id": qid, "number": number, "attempt": attempt, "sku": p["sku"], "sent_at": now}}})
    return await db.orders.find_one({"_id": o["_id"]})


# ---------------------------------------------------------------- status updates
async def apply(o: dict, st: dict) -> Optional[str]:
    from orders_routes import FLOW, change_status

    now = datetime.now(timezone.utc).isoformat()
    patch = {"partner.partner_status": st["partner_status"], "partner.checked_at": now}
    if st["returned"]:
        patch["partner.returned"] = True
    if st["cancelled"]:
        patch["partner.cancelled"] = True
    track = {}
    if st["awb"]:
        track = {"tracking_number": st["awb"][:40], "courier": st["courier"][:60] or "Courier"}
        if st["tracking_url"].startswith("https://"):
            track["tracking_url"] = st["tracking_url"][:300]
    await db.orders.update_one({"_id": o["_id"]}, {"$set": {**patch, **track}})
    ours = st["ours"]
    if ours and o["status"] in FLOW and FLOW.index(ours) > FLOW.index(o["status"]):
        if ours == "delivered" and o["status"] in ("paid", "printed"):  # never saw "shipped": pass through it quietly
            await db.orders.update_one({"_id": o["_id"]}, {"$set": {"status": "shipped"}, "$push": {"history": {"status": "shipped", "at": now}}})
        await change_status(await db.orders.find_one({"_id": o["_id"]}), ours, track)
        return ours
    return None


async def sync_open() -> int:
    if not partner_ready():
        return 0
    since = (datetime.now(timezone.utc) - timedelta(days=60)).isoformat()
    moved = 0
    async for o in db.orders.find({"partner.status": "sent", "status": {"$in": ["paid", "printed", "shipped"]}, "partner.sent_at": {"$gte": since}}).limit(300):
        try:
            q = await qikink.find_order(o["partner"]["number"])
        except Exception as e:
            logger.info("qikink status %s failed: %s", o["id"], e)
            continue
        if q and await apply(o, qikink.read_status(q)):
            moved += 1
    return moved


async def run_forever():
    await asyncio.sleep(180)
    while True:
        try:
            await sync_open()
        except Exception as e:
            logger.warning("partner sync failed: %s", e)
        await asyncio.sleep(SYNC_EVERY)


# ---------------------------------------------------------------- admin
@router.get("/admin/fulfilment")
async def get_settings(request: Request, x_admin_pin: Optional[str] = Header(None)):
    """Garment matching + the uploaded Qikink catalogue + whether the partner is connected."""
    check_pin(x_admin_pin, client_ip(request))
    return {"settings": (await load_settings()).model_dump(), "garments": await qikink.garments(),
            "ready": partner_ready(), "sandbox": qikink.base() == qikink.SANDBOX, "auto_send": auto_send(), "link_hours": link_hours(),
            "placements": qikink.PLACEMENTS}


@router.put("/admin/fulfilment")
async def put_settings(body: Settings, request: Request, x_admin_pin: Optional[str] = Header(None)):
    check_pin(x_admin_pin, client_ip(request))
    bad = [g for g in body.garments if g not in GARMENTS]
    if bad:
        raise HTTPException(400, f"Unknown garment: {bad[0]}")
    s = await load_settings()
    s.garments.update(body.garments)
    await db.settings.update_one({"key": "fulfilment"}, {"$set": {"key": "fulfilment", **s.model_dump()}}, upsert=True)
    return s.model_dump()


@router.post("/admin/fulfilment/catalogue")
async def upload_catalogue(request: Request, file: UploadFile = File(...), x_admin_pin: Optional[str] = Header(None)):
    """Qikink dashboard -> SKU Descriptions -> download (Excel). Replaces the stored catalogue."""
    check_pin(x_admin_pin, client_ip(request))
    data = await file.read(15 * 1024 * 1024 + 1)
    if len(data) > 15 * 1024 * 1024:
        raise HTTPException(413, "The sheet is too big (15 MB max)")
    if not data[:4] == b"PK\x03\x04":
        raise HTTPException(400, "Upload the Excel (.xlsx) file from Qikink")
    try:
        rows = await asyncio.to_thread(qikink.parse_catalogue, data)
    except Exception as e:
        raise HTTPException(400, f"Couldn't read the sheet: {e}")
    return await qikink.save_catalogue(rows)


class DesignRef(BaseModel):
    code: str = Field(min_length=1, max_length=50)
    placement: Literal["fr", "bk", "lp", "rp", "rs", "ls"] = "fr"


class ProductFulfilment(BaseModel):
    route: Literal["inhouse", "qikink"] = "inhouse"
    prefix: str = Field(default="", max_length=20, pattern=r"^[A-Za-z0-9]*$")
    color_code: str = Field(default="", max_length=10, pattern=r"^[A-Za-z0-9_]*$")  # one-colour products
    color_codes: Dict[str, str] = {}  # products in several colours: "#RRGGBB" -> Qikink colour code
    designs: List[DesignRef] = Field(default_factory=list, max_length=6)

    @field_validator("color_codes")
    @classmethod
    def codes(cls, v):
        return {k.strip().upper(): c.strip() for k, c in list(v.items())[:12]
                if len(k.strip()) == 7 and k.strip().startswith("#") and c.strip().replace("_", "").isalnum() and len(c.strip()) <= 10}


@router.put("/admin/products/{pid}/fulfilment")
async def set_product_fulfilment(pid: str, body: ProductFulfilment, request: Request, x_admin_pin: Optional[str] = Header(None)):
    """Who prints this shop product. Qikink needs the garment, the colour and the design code(s) saved in Qikink."""
    check_pin(x_admin_pin, client_ip(request))
    if body.route == "qikink" and not (body.prefix and (body.color_code or body.color_codes) and body.designs):
        raise HTTPException(400, "For Qikink, pick the garment and colour and add the design code")
    r = await db.catalog_products.update_one({"id": pid}, {"$set": {"fulfilment": body.model_dump()}})
    if not r.matched_count:
        raise HTTPException(404, "Product not found")
    return body.model_dump()


class RouteIn(BaseModel):
    route: Literal["inhouse", "qikink"]


@router.put("/admin/orders/{oid}/route")
async def set_route(oid: str, body: RouteIn, request: Request, x_admin_pin: Optional[str] = Header(None)):
    """Switch one order between in-house and Qikink before it's sent."""
    check_pin(x_admin_pin, client_ip(request))
    o = await db.orders.find_one({"id": oid})
    if not o:
        raise HTTPException(404, "Order not found")
    if (o.get("partner") or {}).get("status") == "sent":
        raise HTTPException(409, "Already sent to Qikink: cancel it in Qikink's dashboard first")
    if body.route == "qikink":
        p = await plan(o)
        if p["route"] != "qikink":
            raise HTTPException(400, p.get("note") or "This order can't go to Qikink")
    await db.orders.update_one({"_id": o["_id"]}, {"$set": {"fulfil_route": body.route, "fulfil_note": "Switched by admin"}})
    from orders_routes import _public

    return _public(await db.orders.find_one({"_id": o["_id"]}))


@router.post("/admin/orders/{oid}/partner")
async def send_now(oid: str, request: Request, x_admin_pin: Optional[str] = Header(None)):
    """Send (or retry) this order to Qikink."""
    check_pin(x_admin_pin, client_ip(request))
    o = await db.orders.find_one({"id": oid})
    if not o:
        raise HTTPException(404, "Order not found")
    try:
        doc = await send(o)
    except PartnerError as e:
        raise HTTPException(502, str(e))
    except RuntimeError as e:
        raise HTTPException(400, str(e))
    from orders_routes import _public

    return _public(doc)


@router.post("/admin/orders/{oid}/partner/refresh")
async def refresh_now(oid: str, request: Request, x_admin_pin: Optional[str] = Header(None)):
    """Ask Qikink for this order's latest status and tracking now."""
    check_pin(x_admin_pin, client_ip(request))
    o = await db.orders.find_one({"id": oid})
    if not o or (o.get("partner") or {}).get("status") != "sent":
        raise HTTPException(404, "This order hasn't been sent to Qikink")
    try:
        q = await qikink.find_order(o["partner"]["number"])
    except RuntimeError as e:
        raise HTTPException(502, f"Qikink: {e}")
    if not q:
        raise HTTPException(404, "Qikink doesn't show this order yet")
    await apply(o, qikink.read_status(q))
    from orders_routes import _public

    return _public(await db.orders.find_one({"_id": o["_id"]}))


async def ensure_indexes():
    await db.qikink_skus.create_index("sku", unique=True)
    await db.qikink_skus.create_index("prefix")
    await db.orders.create_index("partner.status", sparse=True)
