"""Chunked JSON encoding for bounded SDK messages and host projections."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any


def _chunks(value: Any, encoder: json.JSONEncoder, active: set[int]) -> Iterator[str]:
    if isinstance(value, str):
        if len(value) <= 4096:
            yield encoder.encode(value)
        else:
            yield '"'
            for offset in range(0, len(value), 4096):
                yield encoder.encode(value[offset:offset + 4096])[1:-1]
            yield '"'
        return
    if not isinstance(value, (dict, list, tuple)):
        yield encoder.encode(value)
        return
    identity = id(value)
    if identity in active:
        raise ValueError("Circular reference detected")
    active.add(identity)
    try:
        if isinstance(value, dict):
            yield "{"
            items = sorted(value.items()) if encoder.sort_keys else value.items()
            for index, (key, item) in enumerate(items):
                if index:
                    yield encoder.item_separator
                if not isinstance(key, str):
                    if key is not None and not isinstance(key, (int, float)):
                        raise TypeError(f"keys must be str, int, float, bool or None, not {type(key).__name__}")
                    key = encoder.encode(key)
                yield from _chunks(key, encoder, active)
                yield encoder.key_separator
                yield from _chunks(item, encoder, active)
            yield "}"
        else:
            yield "["
            for index, item in enumerate(value):
                if index:
                    yield encoder.item_separator
                yield from _chunks(item, encoder, active)
            yield "]"
    finally:
        active.remove(identity)


def json_chunks(value: Any, encoder: json.JSONEncoder) -> Iterator[str]:
    """Yield JSON fragments without encoding an entire container or large string."""
    return _chunks(value, encoder, set())


def _remaining_budget(value: Any, remaining: int, depth: int = 0) -> int:
    """Reserve a conservative UTF-8 budget for ordinary JSON values."""
    kind = type(value)
    if kind is str:
        return remaining - 2 - 6 * len(value)
    if value is None or kind is bool:
        return remaining - 5
    if kind is int:
        return remaining - 2 - value.bit_length() // 3
    if kind is float:
        return remaining - 32
    if depth >= 32:
        return -1
    if kind is dict:
        remaining -= 2 + 4 * len(value)
        for key, item in value.items():
            if type(key) is not str:
                return -1
            remaining -= 2 + 6 * len(key)
            if remaining < 0:
                return remaining
            remaining = _remaining_budget(item, remaining, depth + 1)
            if remaining < 0:
                break
        return remaining
    if kind in (list, tuple):
        remaining -= 2 + 2 * len(value)
        for item in value:
            if remaining < 0:
                break
            remaining = _remaining_budget(item, remaining, depth + 1)
        return remaining
    return -1


def encode_json_bounded(value: Any, encoder: json.JSONEncoder, *, max_bytes: int) -> bytes | None:
    """Return UTF-8 JSON only if it fits the supplied byte limit."""
    # Keep the C encoder for values known to fit so ordinary RPCs stay cheap.
    if (
        not encoder.ensure_ascii
        and encoder.indent is None
        and encoder.item_separator in (",", ", ")
        and encoder.key_separator in (":", ": ")
        and _remaining_budget(value, max_bytes) >= 0
    ):
        encoded = encoder.encode(value).encode("utf-8")
        return encoded if len(encoded) <= max_bytes else None
    payload = bytearray()
    for chunk in json_chunks(value, encoder):
        encoded = chunk.encode("utf-8")
        if len(payload) + len(encoded) > max_bytes:
            return None
        payload.extend(encoded)
    return bytes(payload)
