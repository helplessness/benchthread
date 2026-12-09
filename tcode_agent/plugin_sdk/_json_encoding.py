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
