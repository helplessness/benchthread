"""Run one model decision with the existing GUI shortcuts, timeout and guidance priority."""

from __future__ import annotations

import asyncio
import os
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from ..core import guidance

if TYPE_CHECKING:
    from ..engine import AgentHarnessEngine

ModelResult = tuple[str, list[dict] | None, Any]


def timeout_seconds(provider: Any, *, iteration: int) -> float:
    provider_timeout = getattr(provider, "_timeout_seconds", None)
    raw = provider_timeout
    if raw in (None, ""):
        raw = os.environ.get(
            "TCODE_HARNESS_LLM_TIMEOUT_SECONDS",
            os.environ.get("TCODE_LLM_TIMEOUT", "300"),
        )
    parsed = 300.0
    with suppress(Exception):
        parsed = float(raw)
    if iteration > 1:
        final_response_timeout = 180.0
        with suppress(Exception):
            final_response_timeout = float(
                os.environ.get(
                    "TCODE_FINAL_RESPONSE_LLM_TIMEOUT_SECONDS",
                    "180",
                )
            )
        if final_response_timeout > 0:
            parsed = min(parsed, final_response_timeout)
    if parsed <= 0:
        return 0.0
    return max(5.0, min(parsed, 3600.0))


async def _next_decision(engine: AgentHarnessEngine, tools: list[Any], iteration: int) -> ModelResult:
    """Restore any deferred compaction and catalog in place before a general model step."""
    gui = getattr(engine, "_gui_plan", None)
    if gui and not gui.disabled:
        proposal = await gui.propose(tools)
        if engine.agent._abort_event.is_set():
            raise asyncio.CancelledError
        if proposal is not None:
            gui.deferred_catalog = False
            return proposal
    if gui and getattr(gui, "deferred_catalog", False):
        # A new instruction or lost scope can invalidate the lane between
        # preparation and dispatch. Never pass its restricted catalog on.
        gui.deferred_catalog = False
        await engine._compact_turn_context(turn_id=gui.turn_id, user_message_id=gui.user_id, iteration=iteration)
        tools[:] = await engine._safe_get_tool_definitions()
    shortcut = getattr(engine, "_browser_shortcut", None)
    if shortcut and not shortcut.disabled:
        proposal = await shortcut.propose(tools)
        if engine.agent._abort_event.is_set():
            raise asyncio.CancelledError
        if proposal is not None:
            return proposal
    browser = getattr(engine, "_browser_loop", None)
    if browser and not browser.disabled:
        proposal = await browser.propose(tools)
        if engine.agent._abort_event.is_set():
            raise asyncio.CancelledError
        if proposal is not None:
            return proposal
    if getattr(engine.agent, "_browser_envelope", None) and not getattr(
        engine.agent, "_browser_allow_handoff", False
    ):
        # A closed program must never fall through to an open-ended
        # continuation after a stale page, ambiguity or cancellation.
        from ...providers.base import ChatResponse

        text = "浏览器流程在未能核验的步骤处停止，未继续执行。"
        return text, None, ChatResponse(content=text)
    if browser and getattr(browser, "deferred_turn", None):
        # No abbreviated tool catalog may escape into an ordinary
        # model step. Restore compaction and routing on this iteration.
        turn_id, user_id = browser.deferred_turn
        browser.deferred_turn = None
        await engine._compact_turn_context(turn_id=turn_id, user_message_id=user_id, iteration=iteration)
        tools[:] = await engine._safe_get_tool_definitions()
    from ..window_replan import with_window_guard

    return await with_window_guard(engine, tools, lambda: _desktop_or_general(engine, tools, iteration))


async def _desktop_or_general(engine: AgentHarnessEngine, tools: list[Any], iteration: int) -> ModelResult:
    loop = getattr(engine, "_computer_loop", None)
    if loop and not loop.disabled:
        suggestion = await loop.decide(tools)
        if engine.agent._abort_event.is_set():
            raise asyncio.CancelledError
        if suggestion is not None:
            return suggestion
        if loop.deferred_catalog:
            # The compact planner did not need the main history
            # or MCP catalog. Restore both on this same iteration.
            await engine._compact_turn_context(
                turn_id=loop.intent["turn_id"],
                user_message_id=loop.intent["user_message_id"],
                iteration=iteration,
            )
            tools[:] = await engine._safe_get_tool_definitions()
            loop.deferred_catalog = False
    return await engine.agent._call_llm(tools)


async def call_with_timeout(
    engine: AgentHarnessEngine,
    tools: list[Any],
    *,
    iteration: int,
) -> ModelResult:
    # Pausing a worker must not consume the model timeout.
    gate = getattr(engine.agent, "_execution_gate", None)
    if gate is not None:
        await gate()
    await engine._emit_llm_progress("running", iteration=iteration)
    timeout = engine._llm_call_timeout_seconds(iteration=iteration)
    try:
        call = _next_decision(engine, tools, iteration)
        if timeout > 0:
            result = await asyncio.wait_for(call, timeout=timeout)
        else:
            result = await call
    except TimeoutError as exc:
        await engine._emit_llm_progress("timeout", iteration=iteration)
        raise TimeoutError(f"LLM request timed out after {timeout:g}s in harness") from exc
    except Exception:
        await engine._emit_llm_progress("error", iteration=iteration)
        raise
    await engine._emit_llm_progress("completed", iteration=iteration)
    return result


async def _supersede(
    engine: AgentHarnessEngine,
    llm_task: asyncio.Task[ModelResult],
    *,
    cancel_mode: str,
    turn_id: str,
    stream_message_id: str,
    claimed: list[Any],
) -> None:
    """Retire the old stream only after guidance has actually been claimed."""
    llm_task.cancel()
    cancel_timeout = engine._guidance_model_cancel_timeout_seconds()
    cancel_result = "completed_before_cancel"
    try:
        await asyncio.wait_for(llm_task, timeout=cancel_timeout)
    except asyncio.CancelledError:
        cancel_result = "cancelled"
    except TimeoutError:
        cancel_result = "timeout"
    from ...runtime.telemetry import TelemetryGateway

    TelemetryGateway.emit(
        "guidance.model_cancel",
        {
            "provider": type(engine.agent.provider).__name__,
            "cancel_mode": cancel_mode,
            "result": cancel_result,
        },
        session_id=str(getattr(engine.agent, "session_id", "") or ""),
    )
    engine.agent._guidance_stream_epoch = (
        int(getattr(engine.agent, "_guidance_stream_epoch", 0) or 0) + 1
    )
    emitter = getattr(engine.agent, "_agent_event_emitter", None)
    if callable(emitter):
        event = {
            "type": "agent_event",
            "kind": "model_output.superseded",
            "session_id": str(getattr(engine.agent, "session_id", "") or ""),
            "turn_id": turn_id,
            "message_id": stream_message_id,
            "stream_epoch": engine.agent._guidance_stream_epoch,
            "superseded_by_guidance_ids": [item.id for item in claimed],
        }
        result = emitter(event)
        if hasattr(result, "__await__"):
            await result


async def call_with_guidance(
    engine: AgentHarnessEngine,
    tools: list[Any],
    *,
    iteration: int,
    turn_id: str,
    stream_message_id: str,
) -> tuple[ModelResult | None, list[Any]]:
    port = getattr(engine.agent, "_guidance_port", None)
    enabled = guidance.interrupt_enabled("TCODE_STEER_MODEL_INTERRUPT_ENABLED")
    cancel_mode = str(
        getattr(engine.agent.provider, "stream_cancel_mode", "not_supported") or "not_supported"
    )
    if port is None or not enabled or cancel_mode == "not_supported":
        return await engine._call_llm_with_timeout(tools, iteration=iteration), []

    from ...runtime.guidance import GuidanceSafePoint

    def listen() -> asyncio.Task[bool]:
        return guidance.start_steer_wait(
            port,
            engine.agent,
            turn_id=turn_id,
            timeout_seconds=engine._llm_call_timeout_seconds(iteration=iteration),
        )

    llm_task = asyncio.create_task(engine._call_llm_with_timeout(tools, iteration=iteration))
    steer_task = listen()
    try:
        while True:
            done, _ = await asyncio.wait(
                {llm_task, steer_task},
                timeout=5.0,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                await guidance.heartbeat(port, engine.agent, turn_id=turn_id, phase="calling_llm")
                continue
            # The completed model response wins a tie. Leave pending guidance for the next safe point.
            if llm_task in done:
                if not steer_task.done():
                    steer_task.cancel()
                # A failed notification must not discard a completed reply.
                await asyncio.gather(steer_task, return_exceptions=True)
                return llm_task.result(), []

            if guidance.signal_ready(steer_task):
                await asyncio.sleep(engine._guidance_batch_window_seconds())
                claimed = await engine._claim_pending_guidance(
                    turn_id=turn_id,
                    safe_point=GuidanceSafePoint.AFTER_MODEL_CALL,
                )
                if claimed:
                    await _supersede(
                        engine,
                        llm_task,
                        cancel_mode=cancel_mode,
                        turn_id=turn_id,
                        stream_message_id=stream_message_id,
                        claimed=claimed,
                    )
                    return None, claimed
            steer_task = listen()
    finally:
        for task in (llm_task, steer_task):
            if not task.done():
                task.cancel()
