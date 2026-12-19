"""Per-turn duplicate detection. Only the engine may schedule reviews or apply results."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from ...runtime.computer import computer_operation, is_computer_tool
from ...types import Message, ToolCall, ToolResult, ToolState


def tool_call_fingerprint(tool_call: Any) -> str:
    tool_name = str(getattr(tool_call, "tool_name", "") or "").strip()
    arguments = getattr(tool_call, "arguments", {}) or {}
    if tool_name == "task" and isinstance(arguments, dict):
        # Description/contract wording may change while retrying the same work.
        arguments = {
            "prompt": " ".join(str(arguments.get("prompt") or "").split()),
            "subagent_type": str(arguments.get("subagent_type") or "general").strip(),
            "task_id": str(arguments.get("task_id") or "").strip(),
        }
    try:
        args_text = json.dumps(arguments, ensure_ascii=False, sort_keys=True)
    except Exception:  # noqa: BLE001 - keep the fallback for arbitrary plugin argument objects
        args_text = str(arguments)
    return f"{tool_name}::{args_text}"


def _failed_task_status(metadata: dict[str, Any]) -> bool:
    status = str(metadata.get("outcome_status") or metadata.get("status") or "").lower()
    return status in {"failed", "blocked", "cancelled"}


def tool_call_failed(tool_call: Any) -> bool:
    if str(getattr(tool_call, "error", "") or "").strip():
        return True
    if str(getattr(tool_call, "tool_name", "") or "") == "task":
        metadata = dict(getattr(tool_call, "metadata", {}) or {})
        if _failed_task_status(metadata):
            return True
    state = getattr(tool_call, "state", None)
    state_value = getattr(state, "value", state)
    return str(state_value or "").strip().lower() == ToolState.ERROR.value


def matching_failed_tool_calls(
    tool_call: ToolCall,
    *,
    messages: Sequence[Message],
    workdir: str | None,
    fingerprint_of: Callable[[ToolCall], str],
    failed: Callable[[ToolCall], bool],
) -> list[ToolCall]:
    fingerprint = fingerprint_of(tool_call)
    matches: list[ToolCall] = []
    script = None
    if tool_call.tool_name == "exec":
        command = str((tool_call.arguments or {}).get("command") or "").strip()
        # A standalone workspace Python script can be retried after a tracked edit.
        match = re.fullmatch(r"(?:exec[ \t]+)?python(?:3)?[ \t]+([\w./-]+\.py)", command)
        if match:
            path = Path(match[1])
            if not path.is_absolute() and ".." not in path.parts:
                script = path
    for msg in messages:
        if str(getattr(msg, "role", "") or "") != "tool":
            continue
        for existing in getattr(msg, "tool_calls", []) or []:
            if (
                matches
                and tool_call.tool_name == "read"
                and existing.tool_name in {"write", "edit", "multiedit"}
            ):
                from ...runtime.read_material import written_since_failed_read

                if written_since_failed_read(workdir, matches[-1], existing):
                    matches.clear()
            if matches and script and existing.tool_name in {"edit", "write"}:
                edited = str((existing.arguments or {}).get("filePath") or "")
                state = getattr(existing.state, "value", existing.state)
                if Path(edited) == script and state == ToolState.COMPLETED.value and not existing.error:
                    matches.clear()
            if fingerprint_of(existing) == fingerprint and failed(existing):
                matches.append(existing)
    return matches


def computer_observed_after_failure(
    failure: ToolCall,
    *,
    messages: Sequence[Message],
    failed: Callable[[ToolCall], bool],
) -> bool:
    """A required observe changes the state behind an otherwise identical retry."""
    seen_failure = False
    failed_target = str((getattr(failure, "arguments", {}) or {}).get("target_ref") or "")
    for msg in messages:
        if str(getattr(msg, "role", "") or "") != "tool":
            continue
        for existing in getattr(msg, "tool_calls", []) or []:
            if existing is failure:
                seen_failure = True
                continue
            arguments = getattr(existing, "arguments", {}) or {}
            if (
                seen_failure
                and is_computer_tool(getattr(existing, "tool_name", ""))
                and (
                    computer_operation(getattr(existing, "tool_name", ""), arguments) == "observe"
                    or (getattr(existing, "metadata", {}) or {}).get("computer_observation")
                )
                and str(arguments.get("target_ref") or "") == failed_target
                and not failed(existing)
            ):
                return True
    return False


def tool_trace_for_review(messages: Sequence[Message]) -> list[str]:
    trace: list[str] = []
    for msg in messages:
        for tc in getattr(msg, "tool_calls", []) or []:
            name = str(getattr(tc, "tool_name", "") or "").strip()
            if name:
                trace.append(name)
    return trace


def duplicate_retry_result(
    tool_call: ToolCall,
    *,
    previous_attempt_count: int,
    latest_failure: ToolCall,
    latest_metadata: dict[str, Any],
    review: dict[str, Any],
) -> ToolResult | None:
    """Recheck both fresh and cached reviews against mandatory retry restrictions."""
    from ...review.loop import enforce_tool_retry_policy

    review = enforce_tool_retry_policy(
        review if isinstance(review, dict) else {},
        tool_name=tool_call.tool_name,
        previous_error=str(getattr(latest_failure, "error", "") or ""),
        previous_output=str(getattr(latest_failure, "output", "") or ""),
    )
    decision = str(review.get("decision", "") or "").strip().lower()

    if decision == "retry":
        return None

    allowed_agents = [
        str(item or "").strip()
        for item in (latest_metadata.get("allowed_agents") or [])
        if str(item or "").strip()
    ]
    summary = str((review or {}).get("summary") or "").strip()
    next_step = str((review or {}).get("recommended_next_step") or "").strip()
    previous_error = str(getattr(latest_failure, "error", "") or "").strip()
    lines = [
        (
            f"检测到 `{tool_call.tool_name}` 已用相同参数失败 "
            f"{previous_attempt_count} 次，已阻止再次原样调用。"
        )
    ]
    if summary:
        lines.append(f"审查结论: {summary}")
    if next_step:
        lines.append(f"建议动作: {next_step}")
    if previous_error:
        lines.append(f"上一次错误: {previous_error[:800]}")
    if allowed_agents:
        lines.append(f"allowed_agents: {', '.join(allowed_agents)}")
    content = "\n".join(lines)
    metadata = {
        "duplicate_retry_blocked": True,
        "retry_review": dict(review or {}),
        "review_decision": decision or "revise",
        "previous_attempt_count": previous_attempt_count,
        "should_end_turn": True,
        "recovery_required": (decision or "revise") in {"delegate", "revise"},
        "execution_skipped": True,
        "execution_environment": {
            "location": "not_executed",
            "label": "Not executed",
            "sandboxed": False,
        },
    }
    if allowed_agents:
        metadata["allowed_agents"] = allowed_agents
    return ToolResult(title=tool_call.tool_name, output=content, error=content, metadata=metadata)


def apply_failure_limit(
    metadata: dict[str, Any],
    *,
    tool_name: str,
    error: str | None,
    failure_limit: int,
    consecutive_failures: int,
    previous_failures: Callable[[], Sequence[ToolCall]],
) -> None:
    """Scan history only for a failed delegation. Other tools use the running count."""
    delegated = tool_name == "task"
    if not str(error or "").strip() and not (delegated and _failed_task_status(metadata)):
        return
    count = len(previous_failures()) + 1 if delegated else consecutive_failures
    if count < failure_limit:
        return
    metadata.update(
        should_end_turn=True,
        tool_loop_terminal=True,
        consecutive_tool_failure_limit_exceeded=True,
        consecutive_tool_failures=count,
        consecutive_tool_failure_limit=failure_limit,
    )
    if delegated:
        metadata["failed_task_tool_name"] = "同一子任务"
        metadata["termination_scope"] = "agent"
