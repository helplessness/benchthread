"""Bounded, admitted alternatives after failed observations in goal mode."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ...runtime.async_resume import active_resume
from ...tools.builtin.goal_checkpoint import goal_checkpoint_active
from .policy import (
    _GOAL_LOCAL_METHODS,
    _goal_allows_workspace_search,
    _goal_method_boundary,
    _goal_method_failed,
    _goal_method_family,
    _workflow_stage_uses_its_own_validation,
)
from .state import Iteration, Reply, TurnState

if TYPE_CHECKING:
    from ...providers.base import ToolDefinition
    from ...types import ToolCall, ToolResult


def method_definitions(turn: TurnState, step: Iteration) -> list[ToolDefinition]:
    engine = turn.engine
    admitted = getattr(engine.agent, "_discoverable_tool_definitions", list)()
    return list({t.name: t for t in [*admitted, *step.tools]}.values())


def can_replan(turn: TurnState) -> bool:
    engine = turn.engine
    return (
        goal_checkpoint_active.get()
        and not _workflow_stage_uses_its_own_validation(engine.agent)
        and not (
            turn.preparing_local
            or turn.text_repair
            or turn.repair.source_followup
            or turn.sources.followup
            or active_resume.get()
            or getattr(engine.agent, "_active_async_completion_receipt", None)
        )
    )


def _workspace_missing(turn: TurnState, result: ToolResult) -> bool:
    return bool(
        result.metadata.get("workspace_file_missing")
        and result.metadata.get("relative_path")
        and _goal_allows_workspace_search(turn.sources.intent)
    )


def _empty_search(turn: TurnState, step: Iteration, name: str, result: ToolResult) -> bool:
    return (
        step.recovering
        and turn.recovery.workspace_only
        and name in {"glob", "grep"}
        and not result.error
        and type(result.metadata.get("count")) is int
        and result.metadata["count"] == 0
    )


def _family(turn: TurnState, step: Iteration, name: str, result: ToolResult) -> set[str]:
    engine = turn.engine
    if _goal_method_boundary(name) == "goal_tool_recovery_boundary" and not engine._goal_has_chat_deliverable(
        turn.contract
    ):
        return set()
    local_only = _workspace_missing(turn, result) or _empty_search(turn, step, name, result)
    return _goal_method_family(
        method_definitions(turn, step), name, {} if local_only else turn.contract.source_policy
    )


def try_alternative(
    turn: TurnState, step: Iteration, result: ToolResult, failed_call: ToolCall, tool_parent: str
) -> bool:
    engine = turn.engine
    if (
        not can_replan(turn)
        or turn.recovery.attempts >= 2
        or turn.iteration + 1 >= turn.max_iterations
        or turn.tool_count >= turn.max_tools
    ):
        return False
    failed_name = failed_call.tool_name
    alternatives = _family(turn, step, failed_name, result) - turn.recovery.attempted - {failed_name}
    local_only = _workspace_missing(turn, result) or _empty_search(turn, step, failed_name, result)
    if result.metadata.get("workspace_file_missing") or local_only:
        alternatives &= {"glob", "grep"}
    if not alternatives:
        return False
    turn.recovery.attempts += 1
    turn.recovery.names, turn.recovery.result = alternatives, result
    turn.recovery.call = failed_call
    turn.recovery.workspace_only = local_only
    engine._queue_terminal_summary_request(result, parent_id=tool_parent, try_alternative=True)
    return True


def restrict_catalog(turn: TurnState, step: Iteration) -> None:
    step.recovering = bool(turn.recovery.names)
    if step.recovering:
        step.tools = (
            [t for t in method_definitions(turn, step) if t.name in turn.recovery.names]
            if not (
                turn.terminal_summary
                or turn.progress.synthesis
                or turn.text_repair
                or (
                    (turn.contract.source_policy or {}).get("scope") == "supplied_only"
                    and not turn.recovery.workspace_only
                )
            )
            else []
        )
        step.allowed_alternatives = {t.name for t in step.tools}


def check_reply(turn: TurnState, step: Iteration, reply: Reply) -> bool:
    """Return False if a new decision is needed before publishing this reply."""
    engine = turn.engine
    if step.recovering:
        turn.recovery.names = set()
        if (
            not reply.calls
            or len(reply.calls) != 1
            or any(
                (call.get("function") or {}).get("name") not in step.allowed_alternatives
                for call in reply.calls
            )
        ):
            # A provider can propose unadvertised tools; never execute them during recovery.
            key = _goal_method_boundary(turn.recovery.call.tool_name)
            turn.recovery.result.metadata[key] = turn.recovery.call.metadata[key] = True
            turn.terminal_summary = True
            turn.terminal_result = turn.recovery.result
            reply.content = (
                reply.content
                if not reply.calls and (reply.content or "").strip()
                else engine._build_human_terminal_fallback(turn.recovery.result)
            )
            reply.calls = None
        elif turn.recovery.workspace_only:
            # The user asked for records in this workspace, not a search of other roots.
            call = reply.calls[0]["function"]
            call["arguments"] = {**(call.get("arguments") or {}), "path": "/workspace"}
    elif (
        not turn.terminal_summary
        and not reply.calls
        and turn.recovery.last_failure
        and (
            turn.recovery.failures >= 2
            or any(turn.recovery.last_failure[1].tool_name in group for group in _GOAL_LOCAL_METHODS)
        )
    ):
        # The model can try to finish before reaching the hard failure limit.
        failure, failed_call, tool_parent = turn.recovery.last_failure
        if try_alternative(turn, step, failure, failed_call, tool_parent):
            return False
        key = _goal_method_boundary(failed_call.tool_name)
        failure.metadata[key] = failed_call.metadata[key] = True

    return True


def record_failure(
    turn: TurnState, step: Iteration, tool_call: ToolCall, result: ToolResult
) -> tuple[bool, str]:
    """Return whether to stop and the boundary to keep with this exact receipt."""
    empty_workspace_search = _empty_search(turn, step, tool_call.tool_name, result)
    method_failure = (
        can_replan(turn)
        and (_goal_method_failed(result) or empty_workspace_search)
        and bool(_family(turn, step, tool_call.tool_name, result))
    )
    turn.recovery.failures = turn.recovery.failures + 1 if method_failure else 0
    recovery_boundary = _goal_method_boundary(tool_call.tool_name) if method_failure else ""
    if turn.recovery.failures >= 2 and recovery_boundary == "goal_tool_recovery_boundary":
        tool_call.metadata["goal_evidence_access_failed"] = True
    goal_method_stop = method_failure and (
        step.recovering
        or result.metadata.get("consecutive_tool_failure_limit_exceeded")
        or result.metadata.get("workspace_file_missing")
        or (recovery_boundary == "goal_method_recovery_boundary" and result.metadata.get("should_end_turn"))
    )
    if goal_method_stop:
        result.metadata["should_end_turn"] = True

    return bool(goal_method_stop), recovery_boundary
