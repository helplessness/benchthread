"""Resolve limits at the point of use. Counters and turn progression stay with the caller."""

from __future__ import annotations

import os
from contextlib import suppress
from typing import Any

from ...types import ToolCall, ToolResult


def workflow_stage_min_iterations(agent_info: Any) -> int:
    """Give Workflow workers enough turns to finish their declared commit.

    Agent JSON files intentionally use small ``steps`` values for ordinary
    subagent conversations.  A Workflow stage is different: it must often
    read several bounded evidence batches, recover a validation error, and
    then call one authoritative commit tool.  Letting the ordinary step cap
    terminate that sequence turns a recoverable run into a misleading PARTIAL
    outcome.  Keep the agent's configured value as the lower bound for
    ordinary turns, while applying a bounded Workflow-only floor that can be
    tuned by operators.
    """
    raw = str(os.environ.get("TCODE_WORKFLOW_STAGE_MIN_STEPS", "24") or "24").strip()
    try:
        configured = int(raw)
    except (TypeError, ValueError):
        configured = 24
    floor = max(8, min(configured, 100))
    current = getattr(agent_info, "steps", None)
    try:
        current_steps = int(current) if current is not None else 0
    except (TypeError, ValueError):
        current_steps = 0
    # ``steps=None`` already means the engine default (100); preserve that
    # behavior rather than reducing it to the Workflow floor.
    return max(floor, current_steps) if current_steps > 0 else 100


def _bounded_count(value: Any, *, default: int, maximum: int) -> int:
    # Agent options can include plugin values with custom integer conversions.
    with suppress(Exception):
        return max(1, min(int(value), maximum))
    return default


def max_tool_calls_per_turn(agent_info: Any) -> int:
    options = dict(getattr(agent_info, "options", {}) or {})
    value = options.get("max_tool_calls_per_turn", os.environ.get("TCODE_MAX_TOOL_CALLS_PER_TURN", "20"))
    return _bounded_count(value, default=20, maximum=200)


def max_consecutive_tool_failures() -> int:
    value = os.environ.get("TCODE_MAX_CONSECUTIVE_TOOL_FAILURES", "5")
    return _bounded_count(value, default=5, maximum=20)


def tool_call_limit_result(tool_call: ToolCall, *, limit: int) -> ToolResult:
    content = f"本回合工具调用已达到 {limit} 次上限，已阻止继续调用 `{tool_call.tool_name}`。"
    return ToolResult(
        title=tool_call.tool_name,
        output=content,
        error=content,
        metadata={
            "tool_call_limit_exceeded": True,
            "tool_call_limit": limit,
            "should_end_turn": True,
            "execution_skipped": True,
            "execution_environment": {
                "location": "not_executed",
                "label": "Not executed",
                "sandboxed": False,
            },
        },
    )


def _seconds(
    name: str, default: float, minimum: float, maximum: float, *, allow_off: bool = False
) -> float:
    """Read at the point of use. Only the heartbeat and storage timers allow disabling."""
    try:
        raw = float(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        raw = default
    if allow_off and raw <= 0:
        return 0.0
    return max(minimum, min(raw, maximum))


def recommended_skill_preload_timeout_seconds() -> float:
    return _seconds("TCODE_RECOMMENDED_SKILL_PRELOAD_TIMEOUT_SECONDS", 4.0, 0.5, 30.0)


def tool_definitions_timeout_seconds() -> float:
    return _seconds("TCODE_TOOL_DEFINITIONS_TIMEOUT_SECONDS", 12.0, 1.0, 300.0)


def session_persistence_timeout_seconds() -> float:
    return _seconds("TCODE_SESSION_PERSIST_TIMEOUT_SECONDS", 15.0, 0.5, 120.0, allow_off=True)


def tool_heartbeat_interval_seconds() -> float:
    return _seconds("TCODE_TOOL_HEARTBEAT_SECONDS", 12.0, 3.0, 120.0, allow_off=True)


def guidance_batch_window_seconds() -> float:
    try:
        milliseconds = float(os.environ.get("TCODE_GUIDANCE_BATCH_WINDOW_MS", "100") or 100)
    except (TypeError, ValueError):
        milliseconds = 100.0
    return max(0.0, min(0.5, milliseconds / 1000.0))


def guidance_model_cancel_timeout_seconds() -> float:
    try:
        seconds = float(os.environ.get("TCODE_GUIDANCE_MODEL_CANCEL_TIMEOUT_SECONDS", "2") or 2)
    except (TypeError, ValueError):
        seconds = 2.0
    return max(0.5, min(10.0, seconds))
