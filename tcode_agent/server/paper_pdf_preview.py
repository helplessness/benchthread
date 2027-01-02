"""Read-only, page-local highlighting for verbatim Paper Library excerpts."""

from __future__ import annotations

from io import BytesIO
import logging
from pathlib import Path
import threading
import unicodedata

_logger = logging.getLogger(__name__)
# Full-document preview bytes are bounded; bypass the optional overlay when busy.
_slots = threading.BoundedSemaphore(2)
_MAX_FILE = 32 * 1024 * 1024
_GLYPHS = str.maketrans({"−": "-", "‐": "-", "±": "+-", "\u00ad": ""})


def _fold(value: str) -> str:
    """Ignore layout spaces; preserve numbers, signs, case and punctuation."""
    return "".join(unicodedata.normalize("NFKC", value).translate(_GLYPHS).split())


def _wrapped_word(chars: list[dict], index: int) -> bool:
    if not 0 < index < len(chars) - 1 or chars[index]["text"] not in {"-", "‐"}:
        return False
    prev, dash, after = chars[index - 1:index + 2]
    return (prev["text"].isalpha() and after["text"].isalpha()
            and after["x0"] < prev["x0"] and after["y1"] <= dash["y0"] + 1)


def _separated(left: dict, right: dict) -> bool:
    """PDFs can encode spaces as character gaps rather than explicit glyphs."""
    return (not left["text"].strip() or not right["text"].strip()
            or min(left["y1"], right["y1"]) <= max(left["y0"], right["y0"])
            or right["x0"] - left["x1"] >= 0.18 * (left["y1"] - left["y0"]))


def _regions(chars: list[dict], quote: str, column: int | None = None) -> list[tuple[float, float, float, float]]:
    row = quote.strip()
    table = row.startswith("|") and row.endswith("|") and row.count("|") >= 3
    cells = [_fold(cell) for cell in row[1:-1].split("|")] if table else [_fold(row)]
    if column is not None and (not table or not 1 <= column <= len(cells) or not cells[column - 1]):
        return []
    needle = "".join(cells)
    if len(needle) < 8 or len(chars) > 60000:
        return []
    pieces = [_fold(char["text"]) for char in chars]
    wraps = [] if table else [i for i in range(len(chars)) if _wrapped_word(chars, i)]
    spans = set()
    selection = None
    # Try both spellings, counting the same physical occurrence only once.
    for unwrap in ([False, True] if wraps else [False]):
        if unwrap:
            for index in wraps:
                pieces[index] = ""
        text = "".join(pieces)
        start = text.find(needle)
        if start < 0:
            continue
        if text.find(needle, start + 1) >= 0:
            return []
        end = start + len(needle)
        offsets = [index for index, piece in enumerate(pieces) for _ in piece]
        if start and offsets[start - 1] == offsets[start]:
            return []
        if end < len(text) and offsets[end - 1] == offsets[end]:
            return []
        # A flattened string alone cannot tell "| 12 | 3 |" from "| 1 | 23 |".
        boundary = start
        for cell in cells[:-1]:
            boundary += len(cell)
            if not cell or boundary == end:
                continue
            a, b = offsets[boundary - 1], offsets[boundary]
            if b <= a or (b == a + 1 and not _separated(chars[a], chars[b])):
                return []
        spans.add((offsets[start], offsets[end - 1]))
        if column is not None:
            cell_start = start + sum(map(len, cells[:column - 1]))
            selection = offsets[cell_start], offsets[cell_start + len(cells[column - 1]) - 1]
    if len(spans) != 1:
        return []
    first, last = spans.pop()
    # Never paint a shorter number inside a different value, e.g. 2.0 in 2.01.
    if first and needle[0].isdigit() and not _separated(chars[first - 1], chars[first]):
        if chars[first - 1]["text"][-1:] in "0123456789.+-−":
            return []
    if last + 1 < len(chars) and needle[-1].isdigit() and not _separated(chars[last], chars[last + 1]):
        suffix = chars[last + 1]["text"][:1]
        if suffix.isdigit() or (suffix == "." and last + 2 < len(chars) and chars[last + 2]["text"][:1].isdigit()):
            return []
    if table:
        # Check the entire row before narrowing the annotation to one column.
        line = [c for c in chars[first:last + 1] if c["text"].strip()]
        if max(c["y0"] for c in line) >= min(c["y1"] for c in line):
            return []
        if selection:
            first, last = selection
    boxes: list[tuple[float, float, float, float]] = []
    for char in chars[first:last + 1]:
        if not char["text"].strip():
            continue
        if not char["upright"]:
            return []
        x0, y0, x1, y1 = (float(char[k]) for k in ("x0", "y0", "x1", "y1"))
        if x1 <= x0 or y1 <= y0:
            continue
        if boxes:
            left, bottom, right, top = boxes[-1]
            overlap = min(top, y1) - max(bottom, y0)
            if (overlap >= .35 * min(y1 - y0, top - bottom)
                    and left - 1 <= x0 <= right + max(8, y1 - y0)):
                boxes[-1] = min(left, x0), min(bottom, y0), max(right, x1), max(top, y1)
                continue
        boxes.append((x0, y0, x1, y1))
    if not boxes or len(boxes) > 60:
        return []
    return boxes


def highlighted_pdf(path: Path | bytes, page_number: int, quote: str, column: int | None = None) -> bytes | None:
    """Return a highlighted copy, or let the caller open the untouched original."""
    if not _slots.acquire(blocking=False):
        return None
    try:
        import pdfplumber
        from pypdf import PdfWriter
        from pypdf.annotations import Highlight
        from pypdf.generic import ArrayObject, FloatObject

        # A scoped research citation has already been read and verified. Never reopen
        # a path that may have been replaced while positioning its highlight.
        if (len(path) if isinstance(path, bytes) else path.stat().st_size) > _MAX_FILE:
            return None
        with pdfplumber.open(BytesIO(path) if isinstance(path, bytes) else path, pages=[page_number]) as document:
            if not document.pages:
                return None
            page = document.pages[0]
            if page.rotation or page.mediabox[:2] != (0, 0):
                return None
            boxes = _regions(page.chars, quote, column)
        if not boxes:
            return None
        writer = PdfWriter(BytesIO(path) if isinstance(path, bytes) else str(path), incremental=True)
        points = ArrayObject()
        for left, bottom, right, top in boxes:
            points.extend(FloatObject(n) for n in (left, top, right, top, left, bottom, right, bottom))
        bounds = (min(b[0] for b in boxes), min(b[1] for b in boxes),
                  max(b[2] for b in boxes), max(b[3] for b in boxes))
        writer.add_annotation(page_number - 1, Highlight(rect=bounds, quad_points=points, highlight_color="ffdf52"))
        out = BytesIO()
        writer.write(out)
        return out.getvalue()
    except ImportError:
        return None  # pdfplumber is optional outside of the desktop distribution.
    except Exception as exc:
        _logger.debug("Optional PDF highlight unavailable: %s", type(exc).__name__)
        return None
    finally:
        _slots.release()
