"""Bounded local PDF previews. No external process is required by Desktop."""
from __future__ import annotations

import threading
from pathlib import Path

# PDFium is not thread safe, even across documents. This module is shared
# by the separately-loaded library plugin and the owner's HTTP routes.
_pdfium_lock = threading.Lock()


def render_pages(path: Path, directory: Path, *, max_pages: int, dpi: int, max_dim: int) -> dict:
    import pypdfium2 as pdfium

    images, errors = [], []
    directory.mkdir(parents=True, exist_ok=True)
    with _pdfium_lock:
        doc = pdfium.PdfDocument(str(path))
        try:
            count = min(len(doc), max_pages) if max_pages else len(doc)
            for number in range(1, count + 1):
                try:
                    page = doc[number - 1]
                    try:
                        scale = min(dpi / 72, min(max(256, max_dim), 4096) / max(page.get_size()))
                        bitmap = page.render(scale=scale)
                        try:
                            image = bitmap.to_pil()
                            target = directory / f"page_{number}.png"
                            image.save(target)
                            images.append({"page": number, "image_path": str(target),
                                           "width": image.width, "height": image.height,
                                           "dpi": round(scale * 72, 2), "kind": "page_image",
                                           "renderer": "pdfium"})
                        finally:
                            bitmap.close()
                    finally:
                        page.close()
                except Exception as exc:
                    errors.append(f"page {number} PDFium render failed: {type(exc).__name__}")
        finally:
            doc.close()
    return {"enabled": True, "image_dir": str(directory), "page_images": images,
            "warnings": [], "errors": errors}


def figure_rects(page, *, plumber: bool):
    """Yield bitmap bounds in top-left page coordinates for both supported readers."""
    if plumber:
        for item in page.images:
            yield int(item.get("object_id") or 0), (
                item["x0"], item["top"], item["x1"], item["bottom"])
        return
    for entry in page.get_images(full=True):
        xref = int(entry[0])
        try:
            for rect in page.get_image_rects(xref):
                yield xref, (rect.x0, rect.y0, rect.x1, rect.y1)
        except (ValueError, RuntimeError):
            continue
