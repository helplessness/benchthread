"""Provider-only projection of superseded GUI rounds. Never mutate the checkpoint."""
from __future__ import annotations

import json

from ...runtime.computer import is_computer_tool

_HIGH = 24_000
_LOW = 12_000
_EXPIRED = frozenset({
    "x", "y", "coordinates", "capture_id", "capture_binding", "observation_ref",
    "observation_id", "element_token", "element_id", "screenshot_frame", "frame",
    "coordinate_contract", "screenshot_width", "screenshot_height", "visual_region",
    "image_path", "model_image_path",
})


def _name(call):
    if isinstance(call, dict):
        return call.get("tool_name") or (call.get("function") or {}).get("name", "")
    return getattr(call, "tool_name", "")


def _id(call):
    return call.get("call_id", call.get("id", "")) if isinstance(call, dict) else getattr(call, "call_id", "")


def plan_projection(builder, messages, latest):
    """Choose complete assistant/tool pairs; hold the prefix until high water is crossed again."""
    stale, pairs = set(), []
    for i, result in enumerate(messages):
        if (result.role != "tool" or result is latest or not result.tool_calls
                or (result.metadata or {}).get("skipped")):
            continue
        for call in result.tool_calls:
            if _id(call) and is_computer_tool(_name(call)):
                stale.add(_id(call))
        if not i or len(result.tool_calls) != 1 or _id(result.tool_calls[0]) not in stale:
            continue
        request = messages[i-1]
        if (request.role != "assistant" or len(request.tool_calls or []) != 1
                or _id(request.tool_calls[0]) != _id(result.tool_calls[0])
                or _name(request.tool_calls[0]) != _name(result.tool_calls[0])
                or getattr(result, "error", None) or getattr(result.tool_calls[0], "error", None)):
            continue
        pairs.append((_id(result.tool_calls[0]), len(result.content or "")))
    packed = set(getattr(builder, "_packed_gui_ids", ())).intersection(key for key, _ in pairs)
    live = sum(n for key,n in pairs if key not in packed)
    if live > _HIGH:
        # Keep the latest result and the two preceding complete rounds. The
        # budget measures only superseded, not already compacted, evidence.
        for key,n in pairs[:-2]:
            if key not in packed:
                packed.add(key)
                live -= n
            if live <= _LOW:
                break
    builder._packed_gui_ids = frozenset(packed)
    return stale


def strip_arguments(args):
    return {k:v for k,v in args.items() if k not in _EXPIRED} if isinstance(args, dict) else args


def historical_receipt(receipt, pack):
    """Drop only dead addresses. Keep every observed value, row, result and dependency."""
    try:
        data = json.loads(receipt)
    except (TypeError, ValueError, RecursionError):
        return receipt
    if not isinstance(data, dict):
        return receipt
    data = strip_arguments(data)
    if isinstance(data.get("dispatched"), dict):
        data["dispatched"] = strip_arguments(data["dispatched"])
    rows = data.get("elements")
    if isinstance(rows, list):
        rows = data["elements"] = [strip_arguments(row) for row in rows]
        if pack and len(rows) > 2 and all(isinstance(row,dict) for row in rows):
            # Store each schema once. Use separate schemas for absent and
            # explicit false/null fields; preserve original element order.
            shapes, columns, values = {}, [], []
            for row in rows:
                keys = tuple(row)
                if keys not in shapes:
                    shapes[keys] = len(columns)
                    columns.append(keys)
                values.append([shapes[keys], *row.values()])
            compact = {"columns_by_index":columns, "rows_with_column_index_first":values}
            if len(json.dumps(compact)) < len(json.dumps(rows)):
                del data["elements"]
                data["historical_elements"] = compact
    return json.dumps(data,ensure_ascii=False,separators=(",", ":"))
