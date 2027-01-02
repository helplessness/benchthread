"""Read JSON arguments from Tracker prompts and tool payloads."""

import json
from typing import Any

from .output_budget import skip_whitespace


_JSON_DECODER = json.JSONDecoder()


def same_arguments(left: Any, right: Any) -> bool:
    """Compare complete JSON objects, including value types, for stored approvals."""
    if not isinstance(left, dict) or not isinstance(right, dict):
        return False
    try:
        return json.dumps(left, sort_keys=True, allow_nan=False) == json.dumps(right, sort_keys=True, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        return False


def decode_json_object(value: Any) -> Any:
    """Decode a complete JSON object supplied as text, preserving other values."""
    if not isinstance(value, str):
        return value
    start = skip_whitespace(value)
    if start == len(value) or value[start] != "{":
        return value
    end = value.rfind("}") + 1
    if not end or skip_whitespace(value, end) != len(value):
        return value
    try:
        decoded, parsed_end = _JSON_DECODER.raw_decode(value, start)
    except (ValueError, RecursionError):
        return value
    return decoded if parsed_end == end else value


def _first_json_object(raw: str, offset: int) -> dict[str, Any] | None:
    start = raw.find("{", offset)
    if start == -1:
        return None
    try:
        value, _ = _JSON_DECODER.raw_decode(raw, start)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def first_json_object(text: str) -> dict[str, Any] | None:
    return _first_json_object(str(text or ""), 0)


def tagged_json_object(text: str, marker: str) -> dict[str, Any] | None:
    raw = str(text or "")
    if marker == "":
        raise ValueError("empty separator")
    marker_start = raw.find(marker)
    return _first_json_object(raw, marker_start + len(marker)) if marker_start >= 0 else None


def submit_input_from_description(text: str) -> dict[str, Any]:
    return tagged_json_object(text, "submit_job.input:") or {}
