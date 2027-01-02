"""Retry review, correction budgets and failure limits for the active turn."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

from ...runtime.computer import computer_operation, is_computer_tool
from ...types import Message, ToolCall, ToolResult, ToolState
from . import computer_recovery

if TYPE_CHECKING:
    from ..engine import AgentHarnessEngine


@dataclass(slots=True)
class RetryState:
    """Counters owned by one turn. History positions can change during compaction."""

    corrections: dict[tuple[str, str], int] = field(default_factory=dict)
    computer: computer_recovery.Recovery | None = None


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


async def intercept_retry(
    engine: AgentHarnessEngine,
    *,
    user_message: str,
    tool_call: ToolCall,
    turn_start_index: int,
) -> Optional[ToolResult]:
    if tool_call.tool_name == "task":
        return None  # Task retries use the per-task limit below.
    if is_computer_tool(tool_call.tool_name) and (tool_call.arguments or {}).get("element_id"):
        blocked = computer_recovery.repeated_control(engine.agent.messages[turn_start_index:], tool_call)
        if blocked:
            return engine._apply_synthetic_tool_result(tool_call, blocked)
    previous_failures = engine._matching_failed_tool_calls(
        tool_call,
        turn_start_index=turn_start_index,
    )
    if not previous_failures:
        return None

    latest_failure = previous_failures[-1]
    latest_metadata = dict(getattr(latest_failure, "metadata", {}) or {})
    recovery = dict(latest_metadata.get("recovery") or {})
    if (
        is_computer_tool(tool_call.tool_name)
        and recovery.get("action") == "observe_then_replan"
        and engine._computer_observed_after_failure(
            latest_failure,
            turn_start_index=turn_start_index,
        )
    ):
        return None
    review = latest_metadata.get("retry_review")
    decision = str(review.get("decision", "") or "").strip().lower() if isinstance(review, dict) else ""
    if not decision:
        from ...review.loop import run_tool_retry_review
        from ...server.auth import session_result_verification_settings

        retry_settings = await session_result_verification_settings(await engine._turn_session())

        review = await run_tool_retry_review(
            use_model=retry_settings["enabled"],
            verification_mode=retry_settings["mode"],
            workdir=engine.agent.workdir or "",
            parent_session_id=engine.agent.session_id,
            user_message=user_message,
            tool_name=tool_call.tool_name,
            tool_arguments=dict(tool_call.arguments or {}),
            attempt_count=len(previous_failures) + 1,
            previous_error=str(getattr(latest_failure, "error", "") or ""),
            previous_output=str(getattr(latest_failure, "output", "") or ""),
            previous_metadata=latest_metadata,
            tool_trace=engine._tool_trace_for_review(
                turn_start_index=turn_start_index,
            ),
        )
    blocked = duplicate_retry_result(
        tool_call,
        previous_attempt_count=len(previous_failures),
        latest_failure=latest_failure,
        latest_metadata=latest_metadata,
        review=review,
    )
    if blocked is None:
        return None
    return engine._apply_synthetic_tool_result(tool_call, blocked)


def apply_policy(
    engine: AgentHarnessEngine,
    tool_call: ToolCall,
    result: ToolResult,
    *,
    retries: RetryState,
    consecutive_failures: int,
    turn_start_index: int = 0,
) -> ToolResult:
    metadata = dict(result.metadata or {})
    if result.error and metadata.get("retryable") is True and not metadata.get("terminal_tool_error"):
        from ...runtime.tool_arguments import _tool_schema, allow_tool_correction
        from ...tools.registry import ToolRegistry

        schema = _tool_schema(ToolRegistry.get(tool_call.tool_name)) or {}
        if schema.get("x-tcode-correction-policy") == "distinct-errors-v1":
            slot = str((tool_call.arguments or {}).get("slot") or "")
            if not allow_tool_correction(retries.corrections, tool_call.tool_name, slot, str(result.error)):
                metadata.update(
                    should_end_turn=True,
                    tool_loop_terminal=True,
                    correction_budget_exhausted=True,
                )
    deterministic_browser_failure = bool(
        metadata.get("browser_agent_required")
        or metadata.get("runner_required")
        or (tool_call.tool_name == "browser" and metadata.get("sandbox_required"))
    )
    explicitly_non_retryable = (
        metadata.get("retryable") is False and not bool(metadata.get("permission_denied"))
    ) or bool(metadata.get("terminal_tool_error"))
    if bool(metadata.get("permission_denied")):
        # A denied tool never executes, but the failed action must be
        # returned to the model so it can summarize prior progress or use
        # an allowed alternative.  The consecutive-failure guard below
        # still prevents repeated denied calls from looping forever.
        metadata["should_end_turn"] = False
        metadata["tool_loop_terminal"] = False
    if str(result.error or "").strip() and (
        deterministic_browser_failure
        or explicitly_non_retryable
        or bool(metadata.get("duplicate_retry_blocked"))
    ):
        metadata["should_end_turn"] = True
        metadata["tool_loop_terminal"] = True

    if is_computer_tool(tool_call.tool_name):
        retries.computer = computer_recovery.update(retries.computer, tool_call, result, metadata)

    apply_failure_limit(
        metadata,
        tool_name=tool_call.tool_name,
        error=result.error,
        failure_limit=engine._max_consecutive_tool_failures(),
        consecutive_failures=consecutive_failures,
        previous_failures=lambda: engine._matching_failed_tool_calls(
            tool_call,
            turn_start_index=turn_start_index,
        ),
    )

    result.metadata = metadata
    tool_call.metadata = dict(metadata)
    return result
