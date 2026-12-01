"""Flattens a studio design side (all its layers) into one print-ready PNG.

Same geometry as the studio (src/raster): the print area is W x H; a layer sits centred at (x*W, y*H), inside a square of
0.6*W*scale, turned by `rotation` degrees clockwise; pictures are fitted inside that square, vector layers (text, badges,
AI vector art) fill it. Uploaded pictures use their full-size print file when there is one.

The PNG is the print area's shape at PRINT_DPI, as large as fits in the partner's maximum print size (default
14 x 18 inches for Qikink DTF), so the inch size sent with it always matches the picture's proportions.
"""
import asyncio
import io
import logging
import os
from typing import Optional

from PIL import Image

from core import db

logger = logging.getLogger(__name__)
Image.MAX_IMAGE_PIXELS = 80_000_000
PRINT_DPI = 300
# Height / width of the box the print area fractions refer to (same as BOX_RATIO in the app).
BOX_RATIO = {"tee": 340 / 300, "tote": 340 / 300, "hoodie": 0.6589 / 0.6984, "tee3d": 0.613 / 0.55, "sleeveless": 0.594 / 0.323,
             "sweatshirt": 0.636 / 0.736, "croptop": 0.387 / 0.517}
_one = asyncio.Semaphore(1)  # one big render at a time per worker (memory)


def max_inches() -> tuple:
    def f(k, d):
        try:
            return max(1.0, float(os.environ.get(k, d)))
        except ValueError:
            return float(d)
    return f("PRINT_MAX_WIDTH_IN", "14"), f("PRINT_MAX_HEIGHT_IN", "18")


def canvas_size(product: str, area: dict) -> tuple:
    """(width_px, height_px, width_in, height_in) of the print area at PRINT_DPI, fitted in the maximum print size."""
    ratio = (area["h"] / area["w"]) * BOX_RATIO.get(product, 1.1)
    mw, mh = max_inches()
    w_in = min(mw, mh / ratio)
    h_in = w_in * ratio
    return round(w_in * PRINT_DPI), round(h_in * PRINT_DPI), round(w_in, 2), round(h_in, 2)


async def _image_bytes(src: str) -> Optional[bytes]:
    from files_routes import fetch_bytes

    rec = await db.files.find_one({"path": src.removeprefix("/api/files/"), "is_deleted": False}, {"_id": 0})
    if not rec:
        return None
    return await asyncio.to_thread(fetch_bytes, rec)


def _svg_png(svg: str, px: int) -> Image.Image:
    import resvg_py

    data = resvg_py.svg_to_bytes(svg_string=svg, width=max(8, px))
    return Image.open(io.BytesIO(bytes(data))).convert("RGBA")


def _contain(im: Image.Image, box: int) -> Image.Image:
    k = min(box / im.width, box / im.height)
    return im.resize((max(1, round(im.width * k)), max(1, round(im.height * k))), Image.LANCZOS)


def _place(canvas: Image.Image, art: Image.Image, cx: float, cy: float, rotation: float):
    if rotation % 360:
        art = art.rotate(-rotation, resample=Image.BICUBIC, expand=True)
    left, top = round(cx - art.width / 2), round(cy - art.height / 2)
    layer = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    layer.paste(art, (left, top), art)
    canvas.alpha_composite(layer)


async def render_side(layers: list, product: str, area: dict) -> Optional[dict]:
    """{"png": bytes, "width_in", "height_in", "px": (w, h), "missing": n} or None when the side has no layers."""
    if not layers:
        return None
    W, H, w_in, h_in = canvas_size(product, area)
    sources = []
    missing = 0
    for l in layers:
        if l.get("kind") == "image":
            data = await _image_bytes(l.get("print_src") or l["src"])
            if data is None and l.get("print_src"):
                data = await _image_bytes(l["src"])
            if data is None:
                missing += 1
                continue
            sources.append((l, data))
        else:
            sources.append((l, l["src"]))

    def draw() -> bytes:
        canvas = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        for l, src in sources:
            box = max(1, round(W * 0.6 * float(l.get("scale") or 1)))
            if isinstance(src, bytes):
                art = _contain(Image.open(io.BytesIO(src)).convert("RGBA"), box)
            else:
                art = _contain(_svg_png(src, box), box)
            _place(canvas, art, float(l.get("x", 0.5)) * W, float(l.get("y", 0.5)) * H, float(l.get("rotation") or 0))
        out = io.BytesIO()
        canvas.save(out, format="PNG", dpi=(PRINT_DPI, PRINT_DPI), optimize=False, compress_level=6)
        return out.getvalue()

    async with _one:
        png = await asyncio.to_thread(draw)
    return {"png": png, "width_in": w_in, "height_in": h_in, "px": (W, H), "missing": missing}


async def area_for(order: dict, design: dict, side: str) -> Optional[dict]:
    areas = order.get("print_areas") or {}
    if areas.get(side):
        return areas[side]
    from config_store import load_config

    pc = (await load_config()).products.get(design.get("product") or order.get("product"))
    return getattr(pc, side).model_dump() if pc else None


async def print_files(order: dict, design: dict) -> dict:
    """Renders (once) and stores the print PNG of each printed side of an order's design.
    Returns {"front": {"src", "width_in", "height_in"}, "back": {...}} for the sides that have artwork."""
    from files_routes import LARGE_MAX, store_file

    done = dict(order.get("print_files") or {})
    product = design.get("product") or order.get("product")
    for side in ("front", "back"):
        if side in done or not design.get(side):
            continue
        area = await area_for(order, design, side)
        if not area:
            continue
        r = await render_side(design[side], product, area)
        if not r:
            continue
        if r["missing"]:
            raise RuntimeError(f"{r['missing']} picture(s) of the {side} design couldn't be loaded")
        saved = await store_file(r["png"], "image/png", "print-files", public=False, png_only=True, limit=LARGE_MAX)
        done[side] = {"src": saved["url"], "width_in": r["width_in"], "height_in": r["height_in"]}
        await db.orders.update_one({"_id": order["_id"]}, {"$set": {f"print_files.{side}": done[side]}})
    return done
