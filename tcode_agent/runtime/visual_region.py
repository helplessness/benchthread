"""Exact, in-memory inspection of part of an already authorized capture."""
from __future__ import annotations

import hashlib
import math
import os
import re
from dataclasses import dataclass
from io import BytesIO
from typing import Annotated

from pydantic import BeforeValidator, Field

_COORDINATES = re.compile(r"坐标|位置在哪|在哪里|定位|点击位置|全图|整个窗口|整个屏幕|coordinates?|locate|where is|whole (?:screen|image)", re.I)
_PARTS = {
    "左上角": (0, 0, .5, .5), "右上角": (.5, 0, 1, .5),
    "左下角": (0, .5, .5, 1), "右下角": (.5, .5, 1, 1),
    "左半": (0, 0, .5, 1), "右半": (.5, 0, 1, 1),
    "上半": (0, 0, 1, .5), "下半": (0, .5, 1, 1),
}


def _box(region):
    if (not isinstance(region, (tuple, list)) or len(region) != 4
            or not all(type(x) in (float, int) and 0 <= x <= 1 for x in region)
            or region[0] >= region[2] or region[1] >= region[3]):
        raise ValueError("visual_region must be [left, top, right, bottom] in 0..1")
    return tuple(region)


VisualRegion = Annotated[tuple[float, float, float, float], BeforeValidator(_box), Field(
    description="Optional exact visible area [left,top,right,bottom] in 0..1 for visual_question only. "
                "Use only for a reliably known subregion. Never for coordinates or whole-window verification.")]


def select_region(question, region=None, *, task=""):
    """Never silently widen an explicit region or infer a box from vague wording."""
    q = question or ""
    # Infer only an unambiguous literal constraint. An ordinary mention of a
    # corner in a question (e.g. a comparison) is not such a constraint.
    hints = set()
    for text in (task or "", q):
        hints.update(re.findall(
            r"(?:仅|只)(?:需)?\s*(?:看|读取?|识别|检查|发送|截取)\s*(?:该|这张)?(?:截图|图片|画面|窗口|网页)?"
            r"\s*(?:中|的)?\s*(左上角|右上角|左下角|右下角|左半|右半|上半|下半)", text))
    if region is None and not hints:
        return None
    if not q.strip() or len(hints) > 1 or _COORDINATES.search(q):
        raise ValueError("a crop is not a whole-frame observation")
    bounds = _PARTS[next(iter(hints))] if hints else (0, 0, 1, 1)
    if region is None:
        return bounds
    box = _box(region)
    if not (bounds[0] <= box[0] < box[2] <= bounds[2] and bounds[1] <= box[1] < box[3] <= bounds[3]):
        raise ValueError("region exceeds requested area")
    return box


@dataclass(frozen=True)
class Inspection:
    data: bytes
    mime: str
    fingerprint: tuple
    area: tuple


def inspect_region(data, area):
    """Return just the requested pixels. Never keep the image in the cache."""
    from PIL import Image

    left, top, right, bottom = _box(area)
    with Image.open(BytesIO(data), formats=["PNG", "JPEG"]) as image:
        w, h = image.size
        if w * h > 24_000_000 or getattr(image, "n_frames", 1) != 1:
            raise ValueError("oversized or animated capture")
        # Rounding inwards cannot expose an adjacent field. Coordinates are in
        # delivered screenshot pixels, independent of desktop or Retina scale.
        box = math.ceil(w * left), math.ceil(h * top), math.floor(w * right), math.floor(h * bottom)
        if box[2] - box[0] < 8 or box[3] - box[1] < 8:
            raise ValueError("area too small to inspect")
        crop = image.crop(box).convert("RGBA")
    canvas = Image.new("RGB", crop.size, "white")
    canvas.paste(crop, mask=crop.getchannel("A"))
    # Exact RGB, prior to resizing/encoding. A single punctuation mark matters.
    key = ((w, h), box, hashlib.sha256(canvas.tobytes()).digest())
    if max(canvas.size) < 520:
        scale = min(3, 640 / max(canvas.size))
        canvas = canvas.resize(tuple(round(x * scale) for x in canvas.size), Image.Resampling.LANCZOS)
    stream = BytesIO()
    canvas.save(stream, format="PNG", compress_level=3)
    limit = min(10 * 1024 * 1024, int(os.getenv("TCODE_BROWSER_MODEL_IMAGE_MAX_BYTES", 5 * 1024 * 1024)))
    if stream.tell() > limit:
        raise ValueError("region too large for visual reader")
    return Inspection(stream.getvalue(), "image/png", key, tuple(area))


def change_requested(question, task=""):
    """Only a request about the changed region can narrow a full-frame read."""
    pattern = (r"(?:仅|只)(?:需)?\s*(?:看|读取?|识别|检查|发送|截取)\s*(?:和上次相比|本次|刚才|发生)?"
               r"(?:变化|改变|变动|更新|新增)(?:的)?(?:部分|区域|内容|文字)|"
               r"\bonly (?:read |inspect |send |show )?(?:the )?(?:changed|updated) (?:area|region|text|content)\b")
    return any(re.search(pattern, text or "", re.I) for text in (question, task))


def changed_region(previous: bytes, current: bytes, question: str, *, task="", within=None):
    """Use exact, already redacted pixels. A stream grid cannot certify a crop."""
    from PIL import Image, ImageChops

    if not question or _COORDINATES.search(question) or _COORDINATES.search(task):
        raise ValueError("whole-window evidence required")
    with Image.open(BytesIO(previous), formats=["PNG", "JPEG"]) as before, \
            Image.open(BytesIO(current), formats=["PNG", "JPEG"]) as after:
        w, h = after.size
        if (before.size != after.size or w * h > 12_000_000
                or any(getattr(im, "n_frames", 1) != 1 for im in (before, after))):
            raise ValueError("incompatible frames")
        left, top, right, bottom = _box(within) if within is not None else (0, 0, 1, 1)
        bounds = math.ceil(w * left), math.ceil(h * top), math.floor(w * right), math.floor(h * bottom)
        if bounds[0] >= bounds[2] or bounds[1] >= bounds[3]:
            raise ValueError("empty comparison area")
        def pixels(im):
            # Use the same white background as inspect_region. Alpha-only
            # changes can affect visible text even with identical RGB bytes.
            crop = im.crop(bounds).convert("RGBA")
            canvas = Image.new("RGB", crop.size, "white")
            canvas.paste(crop, mask=crop.getchannel("A"))
            return canvas

        box = ImageChops.difference(pixels(before), pixels(after)).getbbox()
    if not box:
        raise ValueError("no changed pixels")
    left, top, right, bottom = box
    # Never widen an explicit change-only request to include nearby fields.
    if min(right - left, bottom - top) < 8 or (right - left) * (bottom - top) > w * h * 0.4:
        raise ValueError("ambiguous change region")
    return ((bounds[0] + left) / w, (bounds[1] + top) / h,
            (bounds[0] + right) / w, (bounds[1] + bottom) / h)
