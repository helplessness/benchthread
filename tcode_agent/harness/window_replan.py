"""Discard proposals based on a superseded, task-bound desktop observation."""

from __future__ import annotations

import asyncio
import re

from ..providers.base import ChatResponse
from ..runtime.computer import COMPUTER_OBSERVATION_REF_PATTERN, computer_broker_client, is_computer_tool
from ..runtime.execution_profile import profile_allows_tool


def _anchor(engine):
    agent = engine.agent
    intent = getattr(agent, "_computer_task_intent", None)
    if not isinstance(intent, dict) or not intent.get("task_id") or intent["task_id"] != getattr(agent, "session_id", None):
        return
    last = agent.messages[-1] if getattr(agent, "messages", None) else None
    calls = getattr(last, "tool_calls", None)
    if not calls or len(calls) != 1 or getattr(last, "role", None) != "tool":
        return
    call = calls[0]
    if not is_computer_tool(getattr(call, "tool_name", "")) or getattr(call, "error", None):
        return
    meta = getattr(call, "metadata", None) or {}
    receipt = meta.get("computer_observation") or meta
    audit = receipt.get("computer_audit") or {}
    if (audit.get("operation") != "observe" or audit.get("status") != "completed_known"
            or audit.get("task_id") != intent.get("task_id") or not (audit.get("timing") or {}).get("perception")
            or meta.get("should_end_turn") or meta.get("outcome_unknown") or meta.get("computer_feedback_error")
            or meta.get("computer_verification_pending") or (call.arguments or {}).get("wait_for")):
        return
    view = receipt.get("computer") or {}
    if (re.fullmatch(r"(?:target|window)_[a-f0-9]{32}", str(view.get("target_ref") or ""))
            and re.fullmatch(COMPUTER_OBSERVATION_REF_PATTERN, str(view.get("observation_ref") or ""))
            and (not audit.get("target_ref") or audit["target_ref"] == view["target_ref"])):
        return intent.copy(), view, last


async def _watch(client, task, view):
    while True:
        state = await client.window_signal(task, view, "plan", 3000)
        if state not in {"timeout", "motion", "idle"}:
            return state


async def with_window_guard(engine, tools, propose):
    """Race the same planner against the broker. No speculative input or extra model."""
    anchor = _anchor(engine)
    client = computer_broker_client() if anchor else None
    if not client or not callable(getattr(client, "window_signal", None)):
        return await propose()
    intent, view, last = anchor
    agent = engine.agent
    loop = getattr(engine, "_computer_loop", None)
    plan = asyncio.create_task(propose())
    watch = asyncio.create_task(_watch(client, intent["task_id"], view))
    try:
        await asyncio.wait((plan, watch), return_when=asyncio.FIRST_COMPLETED)
        # Close the gap for a cached/streamed decision that beats notification.
        state = (watch.result() if watch.done() else
                 await client.window_signal(intent["task_id"], view, "plan", 0))
        if state in {"idle", "motion", "timeout"}:
            return await plan
    finally:
        for job in (plan, watch):
            if not job.done():
                job.cancel()
        await asyncio.gather(plan, watch, return_exceptions=True)

    if loop:
        await loop.close()  # Also drain a speculative command stream.
    if agent._abort_event.is_set():
        raise asyncio.CancelledError
    # Re-enter the normal tool lifecycle. Never author a write or replay the
    # command that was being planned. A changed instruction wins over recovery.
    turn = intent.get("turn_id")
    key, count = getattr(engine, "_window_replans", (None, 0))
    count = count if key == turn else 0
    if (state in {"changed", "layout"} and count < 2 and turn and agent.messages[-1] is last
            and intent == agent._computer_task_intent
            and [t.provider_id for t in tools if t.name == "computer_observe"] == ["tcode.builtin"]
            and agent._is_tool_enabled_for_agent("computer_observe")
            and profile_allows_tool(getattr(agent, "_execution_profile", None), "computer_observe")):
        engine._window_replans = (turn, count + 1)
        args = {"operation": "observe", "target_ref": view["target_ref"], "require_image": False}
        return "", [{"id": agent._generate_id(), "function": {
            "name": "computer_observe", "arguments": args,
        }}], ChatResponse(content="")
    text = "窗口发生变化或观察已失效，已停止基于旧画面的操作，未重放输入。"
    return text, None, ChatResponse(content=text)
