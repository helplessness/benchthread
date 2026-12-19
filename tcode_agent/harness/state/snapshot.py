"""Turn checkpoint format and receipt lookup, independent of session storage."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from ...types import Message, ToolCall, ToolState


def capture(tool_call: Any) -> dict[str, Any]:
    state_obj = getattr(tool_call, "state", None)
    state = getattr(state_obj, "value", state_obj)
    return {
        "tool_name": str(getattr(tool_call, "tool_name", "") or ""),
        "call_id": str(getattr(tool_call, "call_id", "") or ""),
        "arguments": dict(getattr(tool_call, "arguments", {}) or {}),
        "state": str(state or "").strip().lower(),
        "start_time": getattr(tool_call, "start_time", None),
        "end_time": getattr(tool_call, "end_time", None),
    }


def restore(snapshot: dict[str, Any]) -> ToolCall:
    state_value = str(snapshot.get("state", "") or "").strip().lower()
    try:
        state = ToolState(state_value) if state_value else ToolState.ERROR
    except ValueError:
        state = ToolState.ERROR
    return ToolCall(
        tool_name=str(snapshot.get("tool_name", "") or ""),
        call_id=str(snapshot.get("call_id", "") or ""),
        arguments=dict(snapshot.get("arguments", {}) or {}),
        state=state,
        start_time=snapshot.get("start_time"),
        end_time=snapshot.get("end_time"),
    )


def has_result(messages: Sequence[Message], call_id: str) -> bool:
    normalized = str(call_id or "").strip()
    if not normalized:
        return False
    for msg in messages:
        if str(getattr(msg, "role", "") or "") != "tool":
            continue
        for tc in getattr(msg, "tool_calls", []) or []:
            if str(getattr(tc, "call_id", "") or "").strip() == normalized:
                return True
    return False


def find_call(messages: Sequence[Message], call_id: str) -> ToolCall | None:
    normalized = str(call_id or "").strip()
    if not normalized:
        return None
    for msg in reversed(messages):
        for tc in getattr(msg, "tool_calls", []) or []:
            if str(getattr(tc, "call_id", "") or "").strip() == normalized:
                return tc
    return None


def missing_calls(
    active_turn: dict[str, Any],
    *,
    has_result: Callable[[str], bool],
) -> list[dict[str, Any]]:
    """Prefer the ordered batch, then check older single-call checkpoints for missing IDs."""
    candidates: list[dict[str, Any]] = []
    if isinstance(active_turn.get("pending_tool_calls"), list):
        candidates.extend(
            item for item in active_turn.get("pending_tool_calls") or [] if isinstance(item, dict)
        )
    if isinstance(active_turn.get("pending_tool_call"), dict):
        candidates.append(dict(active_turn.get("pending_tool_call") or {}))

    missing: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in candidates:
        call_id = str(item.get("call_id", "") or "").strip()
        if not call_id or call_id in seen:
            continue
        seen.add(call_id)
        if not has_result(call_id):
            missing.append(dict(item))
    return missing
