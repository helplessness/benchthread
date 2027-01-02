"""Validate downloaded PDFs without depending on a source checkout."""

from __future__ import annotations

import os
from pathlib import Path


PDF_VALIDATOR_RESOURCE = Path(".tcode/skills/paper-literature-search/scripts/validate_downloaded_pdf.py")

# The skill script also runs standalone with Python's site imports disabled.
# Keep these rules in sync with that script; the parity test runs both entry points.
HTML_MARKERS = (
    b"<html",
    b"<!doctype",
    b"<head",
    b"<body",
    b"access denied",
    b"just a moment",
    b"cf-browser-verification",
    b"cloudflare",
)


def _read_head_tail(path: Path) -> tuple[bytes, bytes, int]:
    with path.open("rb") as handle:
        size = os.fstat(handle.fileno()).st_size
        head = handle.read(8192)
        handle.seek(max(0, size - 65536))
        tail = handle.read(65536)
    return head, tail, size


def validate_pdf(path: Path) -> dict[str, object]:
    exists = path.exists()
    parts = _read_head_tail(path) if exists and path.is_file() else None
    return _validate_parts(path, exists, parts)


def validate_published_pdf(path: Path, data: bytes) -> dict[str, object]:
    """Check the exact bytes just published by the file importer, without reopening a virtual path."""
    return _validate_parts(path, True, (data[:8192], data[-65536:], len(data)))


def _validate_parts(path: Path, exists: bool, parts: tuple[bytes, bytes, int] | None) -> dict[str, object]:
    errors: list[str] = []
    result: dict[str, object] = {
        "ok": False,
        "path": str(path),
        "exists": exists,
        "size": 0,
        "has_pdf_suffix": path.suffix.lower() == ".pdf",
        "header_offset": None,
        "has_startxref": False,
        "has_eof_marker": False,
        "html_markers_detected": [],
        "errors": errors,
    }
    if not result["exists"]:
        errors.append("file_not_found")
        return result
    if parts is None:
        errors.append("not_a_file")
        return result

    head, tail, size = parts
    result["size"] = size
    if size <= 0:
        errors.append("empty_file")
        return result
    if not result["has_pdf_suffix"]:
        errors.append("missing_pdf_suffix")

    offset = head.find(b"%PDF-")
    if 0 <= offset <= 1024:
        result["header_offset"] = offset
    else:
        errors.append("missing_pdf_header")

    lowered = head.lower()
    markers = [marker.decode("ascii") for marker in HTML_MARKERS if marker in lowered]
    if markers:
        result["html_markers_detected"] = markers
        errors.append("html_markers_detected")

    result["has_startxref"] = b"startxref" in tail
    result["has_eof_marker"] = b"%%EOF" in tail
    if not result["has_startxref"]:
        errors.append("missing_startxref")
    if not result["has_eof_marker"]:
        errors.append("missing_eof_marker")
    result["ok"] = not errors
    return result


def paper_pdf_validator():
    return validate_pdf
