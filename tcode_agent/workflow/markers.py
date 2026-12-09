"""Workflow marker parsing for reviewable agent proposals."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any


_MARKER_RE = re.compile(
    r"\[workflow:(candidate|revision|final_report|not_applicable)\]([\s\S]*?)\[/workflow:\1\]",
    re.IGNORECASE,
)
_MAX_MARKERS = 8
_MAX_PAYLOAD_BYTES = 8192
MAX_RAW_MARKER_CHARS = 8192
_NON_WHITESPACE_RE = re.compile(r"\S")


@dataclass(slots=True)
class WorkflowMarker:
    marker_type: str
    payload: dict[str, Any]
    raw: str


def parse_workflow_markers(text: str) -> list[WorkflowMarker]:
    """Parse bounded workflow proposal markers from assistant text."""

    if not text:
        return []

    markers: list[WorkflowMarker] = []
    for match in _MARKER_RE.finditer(str(text)):
        if len(markers) >= _MAX_MARKERS:
            break
        marker = _parse_marker(match)
        if marker is not None:
            markers.append(marker)
    return markers


def _parse_marker(match: re.Match[str]) -> WorkflowMarker | None:
    marker_type = match.group(1).lower()
    if marker_type == "not_applicable":
        return None
    text = match.string
    start, end = match.span(2)
    first = _NON_WHITESPACE_RE.search(text, start, end)
    if first is None:
        return None
    # A UTF-8 code point uses at least one byte. Bound the slice before encoding.
    start = first.start()
    limit = min(end, start + _MAX_PAYLOAD_BYTES)
    if _NON_WHITESPACE_RE.search(text, limit, end):
        return None
    raw_payload = text[start:limit].rstrip()
    try:
        if len(raw_payload.encode("utf-8")) > _MAX_PAYLOAD_BYTES:
            return None
        payload = json.loads(raw_payload)
    except (ValueError, RecursionError):
        return None
    if not isinstance(payload, dict):
        return None
    if marker_type == "candidate" and not _has_candidate_signal(payload):
        return None
    if marker_type == "revision" and not _has_any_text(payload, ("summary", "reason", "required_revision", "target_stage_id")):
        return None
    if marker_type == "final_report" and not _has_any_text(payload, ("final_report", "report", "summary")):
        return None
    raw_end = min(match.end(), match.start() + MAX_RAW_MARKER_CHARS)
    return WorkflowMarker(marker_type, payload, text[match.start():raw_end])


def parse_workflow_response(text: str) -> tuple[list[WorkflowMarker], str]:
    """Read proposals and remove marker blocks from the summary in one pass."""

    markers: list[WorkflowMarker] = []

    def consume(match: re.Match[str]) -> str:
        if len(markers) < _MAX_MARKERS:
            marker = _parse_marker(match)
            if marker is not None:
                markers.append(marker)
        return ""

    summary = _MARKER_RE.sub(consume, text)
    return markers, _clean_workflow_summary(summary)


def strip_retired_workflow_markers(text: str) -> str:
    """Discard old runtime-fit control markers before normal stage validation."""

    if not text:
        return text
    source = str(text)
    segments: list[str] = []
    start = 0
    for match in _MARKER_RE.finditer(source):
        if match.group(1).lower() == "not_applicable":
            segments.append(source[start:match.start()])
            start = match.end()
    if not segments:
        return source.strip()
    segments.append(source[start:])
    return "".join(segments).strip()


def strip_workflow_markers(text: str) -> str:
    """Remove workflow markers from text shown or persisted as summaries."""

    if not text:
        return text
    return _clean_workflow_summary(_MARKER_RE.sub("", str(text)))


def _clean_workflow_summary(text: str) -> str:
    return text.replace("\n\n\n", "\n\n").strip()


def _has_candidate_signal(payload: dict[str, Any]) -> bool:
    candidate = payload.get("candidate")
    if isinstance(candidate, dict):
        return _has_any_text(candidate, ("candidate_id", "summary", "description"))
    return _has_any_text(payload, ("candidate_id", "summary", "description"))


def _has_any_text(payload: dict[str, Any], keys: tuple[str, ...]) -> bool:
    for key in keys:
        value = payload.get(key)
        if isinstance(value, str):
            if value.strip():
                return True
        elif value is not None and not isinstance(value, (dict, list, tuple, set)):
            return True
    return False
