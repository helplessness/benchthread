"""Own one tool task and its heartbeat until completion, cancellation or detachment."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import suppress
from typing import TYPE_CHECKING

from ...types import ToolCall, ToolResult
from ..core import guidance
from . import interrupt

if TYPE_CHECKING:
    from ...tools.capabilities import ToolCapability
    from ..engine import AgentHarnessEngine


async def _heartbeat(
    engine: AgentHarnessEngine,
    tool_call: ToolCall,
    *,
    interval: float,
    started_at: float,
) -> None:
    """Refresh the current owner only after an interval without native tool progress."""
    while True:
        await asyncio.sleep(interval)
        now = asyncio.get_running_loop().time()
        last = float(getattr(tool_call, "_last_progress_monotonic", started_at) or started_at)
        if now - last < interval:
            continue
        port = getattr(engine.agent, "_guidance_port", None)
        owner = str(getattr(engine.agent, "_guidance_owner_id", "") or "")
        turn_id = str(getattr(engine, "_active_guidance_turn_id", "") or "")
        if port is not None and owner and turn_id:
            await guidance.heartbeat(
                port,
                engine.agent,
                turn_id=turn_id,
                owner_id=owner,
                phase="executing_tool",
            )


def _execution_copy(tool_call: ToolCall) -> ToolCall:
    """Detach-capable work needs its own argument and metadata mappings."""
    return ToolCall(
        tool_name=tool_call.tool_name,
        call_id=tool_call.call_id,
        arguments=dict(tool_call.arguments or {}),
        state=tool_call.state,
        output=tool_call.output,
        error=tool_call.error,
        metadata=dict(tool_call.metadata or {}),
        start_time=tool_call.start_time,
        end_time=tool_call.end_time,
        compacted_at=tool_call.compacted_at,
    )


def _copy_result(tool_call: ToolCall, execution_call: ToolCall) -> None:
    if execution_call is tool_call:
        return
    for field in (
        "state",
        "output",
        "error",
        "metadata",
        "start_time",
        "end_time",
        "compacted_at",
    ):
        value = getattr(execution_call, field)
        if field == "metadata":
            value = dict(value or {})
        setattr(tool_call, field, value)


async def run(
    engine: AgentHarnessEngine,
    tool_call: ToolCall,
    *,
    capability_for: Callable[[str], ToolCapability],
) -> ToolResult:
    """Start exactly one tool body. A steering notification only affects the wait."""
    from ...runtime.guidance import GuidanceSafePoint

    interval = engine._tool_heartbeat_interval_seconds()
    started_at = asyncio.get_running_loop().time()
    tool_call._last_progress_monotonic = started_at
    heartbeat_task = None
    if interval > 0:
        heartbeat_task = asyncio.create_task(
            _heartbeat(engine, tool_call, interval=interval, started_at=started_at)
        )

    port = getattr(engine.agent, "_guidance_port", None)
    owner_id = str(getattr(engine.agent, "_guidance_owner_id", "") or "")
    turn_id = str(getattr(engine, "_active_guidance_turn_id", "") or "")
    enabled = guidance.interrupt_enabled("TCODE_STEER_TOOL_INTERRUPT_ENABLED")
    name = str(tool_call.tool_name or "").strip()
    behavior = str(capability_for(name).interrupt_behavior or "best_effort")
    detachable = behavior == "async_job" or name in interrupt.ORCHESTRATION_TOOLS
    # Managed navigation has one cancellation boundary for the whole wave.
    # Its hidden pages must not outlive the turn as detached work.
    gui = getattr(engine, "_gui_plan", None)
    if gui and tool_call.call_id in gui.pending:
        detachable = False
    execution_call = _execution_copy(tool_call) if detachable and enabled else tool_call
    execution_task = asyncio.create_task(engine.agent._execute_tool(execution_call))
    detached = False
    steer_task = None

    def listen() -> asyncio.Task[bool]:
        return guidance.start_steer_wait(port, engine.agent, turn_id=turn_id, timeout_seconds=24 * 3600)

    if (
        enabled
        and (behavior == "cancel_process" or detachable)
        and port is not None
        and owner_id
        and turn_id
    ):
        steer_task = listen()
    try:
        while steer_task is not None:
            done, _ = await asyncio.wait(
                {execution_task, steer_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if execution_task in done:
                result = execution_task.result()
                _copy_result(tool_call, execution_call)
                return result

            if not guidance.signal_ready(steer_task):
                steer_task = listen()
                continue
            claimed = await engine._claim_pending_guidance(
                turn_id=turn_id,
                safe_point=GuidanceSafePoint.AFTER_TOOL_RESULT,
            )
            if not claimed:
                steer_task = listen()
                continue
            if detachable:
                reference = await engine._detached_tool_reference(execution_call)
                interrupt.mark_detached(engine.agent, tool_call, claimed=claimed, reference=reference)
                detached = True
                return interrupt.retain_background_task(
                    engine,
                    tool_call,
                    execution_task,
                    tool_name=name,
                    behavior=behavior,
                )
            interrupted = await interrupt.interrupt_process(
                engine,
                tool_call,
                execution_task,
                tool_name=name,
                behavior=behavior,
                claimed=claimed,
                port=port,
            )
            if interrupted is not None:
                return interrupted
            steer_task = None

        result = await execution_task
        _copy_result(tool_call, execution_call)
        return result
    finally:
        if steer_task is not None:
            steer_task.cancel()
            await asyncio.gather(steer_task, return_exceptions=True)
        if heartbeat_task is not None:
            heartbeat_task.cancel()
            with suppress(asyncio.CancelledError):
                await heartbeat_task
        if not detached and not execution_task.done():
            execution_task.cancel()
            with suppress(asyncio.CancelledError):
                await execution_task
