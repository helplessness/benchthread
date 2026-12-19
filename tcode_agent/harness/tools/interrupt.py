"""Resolve claimed guidance for an in-flight tool without repeating the action."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from ...types import ToolCall, ToolResult, ToolState

if TYPE_CHECKING:
    from ..engine import AgentHarnessEngine

ORCHESTRATION_TOOLS = frozenset({"task", "assign_task"})
_REASON = "Superseded by newer user guidance."


def mark_detached(
    agent: Any,
    tool_call: ToolCall,
    *,
    claimed: list[Any],
    reference: dict[str, Any],
) -> None:
    """Close the provider pair on the parent copy, leaving the execution copy alone."""
    guidance_ids = [item.id for item in claimed]
    tool_call._guidance_claimed_items = claimed
    metadata = dict(getattr(tool_call, "metadata", {}) or {})
    metadata.update(
        {
            "synthetic": True,
            "detached": True,
            "detached_async_job": True,
            "interrupt_requested": False,
            "side_effect_state": "external_work_preserved",
            "guidance_ids": guidance_ids,
            **reference,
        }
    )
    tool_call.state = ToolState.COMPLETED
    tool_call.error = None
    tool_call.output = "The operation was detached from the parent wait and continues in the background."
    tool_call.end_time = agent._current_time()
    tool_call.metadata = metadata


def retain_background_task(
    engine: AgentHarnessEngine,
    tool_call: ToolCall,
    execution_task: asyncio.Task[ToolResult],
    *,
    tool_name: str,
    behavior: str,
) -> ToolResult:
    """Keep a strong reference until completion, even if the parent turn exits first."""
    background_tasks = getattr(engine, "_detached_guidance_tool_tasks", None)
    if background_tasks is None:
        background_tasks = set()
        engine._detached_guidance_tool_tasks = background_tasks
    background_tasks.add(execution_task)

    def consume_background_result(task: asyncio.Task[Any]) -> None:
        background_tasks.discard(task)
        with suppress(asyncio.CancelledError, Exception):
            task.result()

    execution_task.add_done_callback(consume_background_result)
    from ...runtime.telemetry import TelemetryGateway

    TelemetryGateway.emit(
        "guidance.tool_interrupt",
        {
            "tool": tool_name,
            "behavior": ("orchestration_detach" if tool_name in ORCHESTRATION_TOOLS else behavior),
            "result": "detached_async_job",
        },
        session_id=str(getattr(engine.agent, "session_id", "") or ""),
    )
    return ToolResult(
        title=f"{tool_call.tool_name} detached",
        output=tool_call.output,
        metadata=tool_call.metadata,
    )


async def interrupt_process(
    engine: AgentHarnessEngine,
    tool_call: ToolCall,
    execution_task: asyncio.Task[ToolResult],
    *,
    tool_name: str,
    behavior: str,
    claimed: list[Any],
    port: Any,
) -> ToolResult | None:
    """Only the executor owns process cancellation. Otherwise await the original result."""
    interrupt = await engine.agent._tool_executor.interrupt_tool_call(
        tool_call,
        reason=_REASON,
    )
    from ...runtime.telemetry import TelemetryGateway

    TelemetryGateway.emit(
        "guidance.tool_interrupt",
        {
            "tool": tool_name,
            "behavior": behavior,
            "result": interrupt.outcome,
            "confirmed_stopped": interrupt.confirmed_stopped,
            "side_effect_state": interrupt.side_effect_state,
        },
        session_id=str(getattr(engine.agent, "session_id", "") or ""),
    )
    if interrupt.outcome.startswith("cancelled_"):
        with suppress(asyncio.CancelledError):
            await execution_task
        guidance_ids = [item.id for item in claimed]
        tool_call._guidance_claimed_items = claimed
        tool_call.state = ToolState.INTERRUPTED
        tool_call.error = None
        tool_call.output = ""
        tool_call.end_time = engine.agent._current_time()
        metadata = dict(getattr(tool_call, "metadata", {}) or {})
        metadata.update(
            {
                "synthetic": True,
                "interrupted": True,
                "interrupt_requested": True,
                "interrupt_confirmed": interrupt.confirmed_stopped,
                "side_effect_state": interrupt.side_effect_state,
                "guidance_ids": guidance_ids,
                "superseded_by_guidance": True,
                "semantic_disposition": "superseded_neutral",
            }
        )
        tool_call.metadata = metadata
        engine._close_interrupted_tool_runtime(
            tool_call,
            reason=_REASON,
        )
        return ToolResult(
            title=f"{tool_call.tool_name} interrupted",
            output=(
                "Execution was interrupted by newer user guidance. "
                f"Termination confirmed: {interrupt.confirmed_stopped}. "
                f"Side effects: {interrupt.side_effect_state}. "
                "Inspect the current state before rerunning."
            ),
            metadata=metadata,
        )

    # The body either completed first or could not be safely
    # interrupted. Put the claimed batch back behind the current
    # atomic tool action and consume it at after_tool_result.
    for item in claimed:
        with suppress(Exception):
            await port.mark_deferred(item=item, reason="waiting_current_tool")
    tool_call._release_deferred_guidance = True
    return None
