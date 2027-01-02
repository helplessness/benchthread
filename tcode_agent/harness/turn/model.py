"""Model waiting and recovery. Setup and publishing stay outside the model error boundary."""

from __future__ import annotations

import json
import time
from contextlib import nullcontext
from typing import Any

from ...browser import fallback
from ...context.builder import UserDirectiveBudgetExceeded
from ...presentation.public_progress import private_note
from ...providers.base import (
    ChatResponse,
    ContextLimitError,
    ModelOutputBudgetError,
    ProviderConnectionError,
    ProviderRequestError,
)
from ...runtime.async_resume import before_next_model
from ...runtime.goal_source_followup import followup_arguments
from ...runtime.guidance import GuidanceSafePoint
from ...types import Message
from ..model.invocation import ModelResult
from ..model.images import ImageAnswer, answering_image
from ..model.response import coalesce_file_reads
from .policy import _PUBLIC_QUEUE_RECEIPT, _model_output_budget_partial
from .memory import requested_save
from .state import Iteration, Reply, TurnState


def _host_decision(turn: TurnState, step: Iteration) -> ModelResult | None:
    """Build a synthetic proposal only. Normal recording and tool checks still follow."""
    engine = turn.engine
    if step.image_request:
        return "", [{
            "id": turn.image_call_id,
            "function": {"name": "look_at", "arguments": step.image_request},
        }], ChatResponse(content="")
    if step.browser_route:
        action = (
            {"action": "open", "url": turn.sources.desktop_read.url}
            if step.browser_route == "browser"
            else fallback.public_browser_task_args()
        )
        text = (
            (
                "正在用浏览器搜索公开来源。"
                if turn.sources.queued_read.search_engine
                else "正在用浏览器读取网页。"
            )
            if step.browser_route == "task"
            else "当前没有获准的浏览器读取入口，未切换。"
            if step.browser_route == "unavailable"
            else ""
        )
        calls = (
            None
            if step.browser_route == "unavailable"
            else [
                {
                    "id": engine.agent._generate_id(),
                    "function": {"name": step.browser_route, "arguments": action},
                }
            ]
        )
        return text, calls, ChatResponse(content=text)
    if step.followup_action:
        name, target = step.followup_action
        args = followup_arguments(name, target)
        if "query" in target:
            notice = "原检索入口无法使用，我会换一个已连接的公开检索服务。"
        else:
            notice = (
                "上一条路径没读到原文，我会换一个尚未尝试的来源入口。"
                if turn.sources.followup_attempts
                else "我会沿着已找到的公开来源补查原文，再重新验收。"
            )
        return (
            notice,
            [
                {
                    "id": engine.agent._generate_id(),
                    "function": {
                        "name": name,
                        "arguments": args,
                    },
                }
            ],
            ChatResponse(content=notice),
        )

    if step.team_request:
        notice = step.team_request["description"] + "。"
        return notice, [{
            "id": engine.agent._generate_id(),
            "function": {"name": "task", "arguments": step.team_request},
        }], ChatResponse(content=notice)
    return None


async def prepare(turn: TurnState, step: Iteration) -> Any:
    """Persist the calling state and install streaming before the model error boundary."""
    engine = turn.engine
    # Wait outside the tool executor's timeout, after the entire tool
    # batch has been recorded. Keep model access for other deliverables.
    if turn.iteration > 1 and (collect := before_next_model.get()):
        report = await collect(engine.agent)
        if report:
            engine.agent.messages.append(
                Message(
                    role="user",
                    content=report,
                    id=engine.agent._generate_id(),
                    parent_id=turn.user.id,
                    metadata={"internal": True, "purpose": "host_receipt"},
                    presentation="async_hidden_prompt",
                )
            )
    provider_name = str(
        getattr(engine.agent.provider, "name", "") or engine.agent.provider.__class__.__name__
    )
    model_name = str(getattr(engine.agent.provider, "_model", "") or "default")
    step.browser_step = bool(
        engine._browser_shortcut
        and not engine._browser_shortcut.disabled
        or engine._browser_loop
        and not engine._browser_loop.disabled
    )
    phase = "Browser step" if step.browser_step else "Desktop step" if step.desktop_fast else "Calling LLM"
    if step.image_request:
        phase = "Preparing image read"
    print(
        f"[Agent] {phase}: session={engine.agent.session_id}, "
        f"iteration={turn.iteration}, provider={provider_name}, "
        f"model={model_name}, tools={len(step.tools)}"
    )
    await engine._persist_turn_state(
        turn_id=turn.turn_id,
        state="calling_llm",
        user_message_id=turn.user.id,
        iteration=turn.iteration,
    )
    step.stream_id = engine.agent._generate_id()
    step.decision_start = time.monotonic()
    previous_text_delta_handler = getattr(engine.agent, "_llm_text_delta_handler", None)
    tail = ""
    defer_text = False

    async def emit_text_delta(delta: str) -> None:
        nonlocal tail, defer_text
        text = str(delta or "")
        if not text or defer_text:
            return
        step.streamed = True
        # Tool-capable streams can start with unclassified prose. Avoid
        # flashing a private path or credential before the tool call arrives.
        # A real final answer is still published in full by recording.record.
        if step.tools and not step.image_answer:
            sample = tail + text
            if private_note(sample):
                defer_text = True
                return
            tail = sample[-96:]
        await engine._emit_model_output_event(
            status="streaming",
            iteration=turn.iteration,
            message_id=step.stream_id,
            delta=text,
            presentation="image_answer" if step.image_answer else "model_output",
        )

    async def emit_public_note(raw: str) -> None:
        from ...presentation.action_commentary import action_update

        if step.streamed or step.image_answer or getattr(engine, "approved_context", False):
            return
        text, _ = action_update(engine.agent.messages[turn.start:], [], prose=raw, structured="")
        if text and text != step.phase_shown:
            step.phase_shown = text
            await engine._emit_model_output_event(
                status="completed", iteration=turn.iteration, message_id=step.stream_id + "-progress",
                content=text, presentation="commentary",
            )

    step.goal_chat = engine._goal_has_chat_deliverable(turn.contract)
    step.memory_request = requested_save(turn, step)
    if step.memory_request:
        step.tools = [t for t in step.tools if t.name == "memory" and t.provider_id == "tcode.builtin"]
    stream_to_frontend = (
        # A station receipt summary must be checked before showing the first
        # draft. Normal chat, progress and completion answers still stream.
        not turn.station_receipts
        and not step.memory_request
        and not (step.goal_chat or step.lookup_active and not turn.sources.page_read)
        and bool(getattr(engine.agent, "_frontend_stream", False))
        and callable(getattr(engine.agent, "_agent_event_emitter", None))
    )
    if stream_to_frontend:
        engine.agent._llm_text_delta_handler = emit_text_delta
        engine.agent._llm_public_note_handler = emit_public_note
    return previous_text_delta_handler


async def decide(
    turn: TurnState, step: Iteration, previous_text_delta_handler: Any
) -> tuple[Reply | None, list[Message]]:
    """A claimed instruction or an empty decision consumes this iteration."""
    engine = turn.engine
    try:
        claimed_during_model = []
        from ...runtime.verification import VerificationCall

        role_name = str(getattr(engine.agent.agent_info, "name", ""))
        accounting = (
            VerificationCall(
                engine.agent.provider,
                source="automatic_outcome_repair" if turn.repair.attempts else "explicit_review",
                session=await engine._turn_session(),
                included_in_session_usage=True,
                mode=str(turn.contract.metadata.get("verification_mode", "")),
            )
            if turn.repair.attempts or role_name in {"critic", "verifier"}
            else nullcontext()
        )
        async with accounting as call:
            llm_result = _host_decision(turn, step)
            if llm_result is None:
                step.model_call_active = True
                image = None
                if step.image_answer:
                    image = ImageAnswer(id(engine.agent), turn.user.id, direct=not turn.image_call_id)
                scope = answering_image.set(image)
                try:
                    llm_result, claimed_during_model = await engine._call_llm_with_guidance_race(
                        step.tools,
                        iteration=turn.iteration,
                        turn_id=turn.turn_id,
                        stream_message_id=step.stream_id,
                    )
                finally:
                    answering_image.reset(scope)
                step.model_call_active = False
            if call is not None and llm_result is not None:
                call.response = llm_result[2]

    finally:
        engine.agent._llm_text_delta_handler = previous_text_delta_handler
        engine.agent._llm_public_note_handler = None
        turn.refresh_start()
    if claimed_during_model:
        return None, await turn.claimed(claimed_during_model)
    if llm_result is None:
        return None, []
    content, calls, response = llm_result
    if (calls and len(calls) > 1
            and getattr(engine.agent.provider, "coalesce_duplicate_file_reads", False) is True):
        calls = coalesce_file_reads(calls, step.tools)
    step.decision_end = time.monotonic()
    step.desktop_decision = (
        dict(engine._computer_loop.decision)
        if step.desktop_fast and not engine._computer_loop.disabled
        else {}
    )
    if step.desktop_fast and not step.desktop_decision:
        step.desktop_decision = {"source": "handoff"}
    if turn.progress.timer and not calls:
        print(
            "[Computer timing] "
            + json.dumps(
                {
                    **step.desktop_decision,
                    "source": step.desktop_decision.get("source", "finish"),
                    "model_step_ms": round((step.decision_end - step.decision_start) * 1000),
                    "cycle_ms": round((step.decision_end - step.cycle_start) * 1000),
                },
                separators=(",", ":"),
            )
        )
    if turn.text_repair and (calls or engine._repair_protocol_fallback(content, "") is not None):
        # Providers need not honor an empty tool list. Fail the whole batch
        # before recording an action, asking for review or dispatching it.
        raise ValueError("聊天交付修订不允许工具调用，未执行任何操作")
    partial = _model_output_budget_partial(response)

    guidance = await turn.pending(GuidanceSafePoint.AFTER_MODEL_CALL)
    if guidance:
        return None, guidance
    content = engine._consume_research_route_metadata(
        content,
        turn_id=turn.turn_id,
    )
    await engine._capture_research_turn_route(
        user_message=turn.user_message,
        turn_id=turn.turn_id,
    )

    return Reply(content, calls, response, partial), []


async def recover(turn: TurnState, step: Iteration, exc: Exception) -> Message | None:
    """Return a final fallback if supported. The caller re-raises unhandled failures."""
    engine = turn.engine
    if isinstance(exc, (ContextLimitError, UserDirectiveBudgetExceeded)):
        await engine._persist_turn_state(
            turn_id=turn.turn_id, state="failed", user_message_id=turn.user.id,
            iteration=turn.iteration, clear_active=True, error=str(exc),
            extra={"code": "context_length_exceeded"},
        )
        return None
    if turn.text_repair:
        await engine._persist_turn_state(
            turn_id=turn.turn_id,
            state="failed",
            user_message_id=turn.user.id,
            iteration=turn.iteration,
            error=str(exc),
            clear_active=True,
        )
        return None
    interruption = (
        "model_connection"
        if isinstance(exc, (ProviderConnectionError, ConnectionError))
        else "model_output_budget"
        if isinstance(exc, ModelOutputBudgetError)
        else "model_timeout"
        if engine._is_llm_timeout_error(exc)
        else ""
    )

    if interruption and engine._can_deliver_interrupted_turn(turn.contract):
        return await turn.interrupt(
            interruption,
            "证据补查"
            if turn.repair.source_followup
            else "结果收尾"
            if turn.terminal_summary or turn.repair.attempts
            else "接收模型回复"
            if step.streamed
            else "主模型响应",
            error=exc,
        )
    if turn.preparing_local and not turn.terminal_summary and isinstance(exc, TimeoutError):
        final = Message(
            role="assistant",
            content=_PUBLIC_QUEUE_RECEIPT + "\n未能继续核对本地准备工作；远程结果仍由后台回传。",
            id=engine.agent._generate_id(),
            parent_id=turn.user.id,
        )
        engine.agent.messages.append(final)

        await turn.finalize(final, "partial")
        return final
    if turn.terminal_summary and turn.terminal_result is not None:
        return await engine._finalize_terminal_summary_fallback(
            result=turn.terminal_result,
            user_message=turn.user_message,
            turn_start_index=turn.start,
            turn_id=turn.turn_id,
            user_message_id=turn.user.id,
            parent_id=turn.user.id,
            contract=turn.contract,
            synthesis_error=exc,
        )
    if (
        turn.contract is not None
        and (isinstance(exc, ProviderRequestError) or engine._is_llm_timeout_error(exc))
        and not engine._task_result_timeout_fallback_block_reason(turn_start_index=turn.start)
    ):
        from ...guard.deterministic_verifiers import verified_publication_links
        from ...runtime.evidence_ledger import EvidenceLedger

        messages = engine.agent.messages[turn.start :]
        links = verified_publication_links(
            turn.contract, EvidenceLedger.from_messages(messages), engine.agent.workdir
        )
        if links:
            final = Message(
                role="assistant",
                content=f"文件已生成并通过完整性校验。模型响应中断，任务的其他要求仍待验收。\n\n{links}",
                id=engine.agent._generate_id(),
                parent_id=turn.user.id,
            )
            engine.agent.messages.append(final)
            engine.agent._last_outcome_validation = {
                "verdict": "partial",
                "validator": "deterministic_file_recovery",
                "warnings": [str(exc)[:1000]],
            }

            return await turn.finalize(final, "partial")
    task_reply = await engine._finalize_from_task_result_after_llm_timeout(
        user_message=turn.user_message,
        turn_start_index=turn.start,
        turn_id=turn.turn_id,
        user_message_id=turn.user.id,
        parent_id=turn.user.id,
        error=exc,
        contract=turn.contract,
    )
    if task_reply is not None:
        return task_reply
    await engine._persist_turn_state(
        turn_id=turn.turn_id,
        state="failed",
        user_message_id=turn.user.id,
        iteration=turn.iteration,
        # The goal supervisor can resume a lost final answer only
        # for this exact turn, never from provider error prose.
        extra={"model_interruption": interruption}
        if (
            turn.goal_id
            and step.model_call_active
            and interruption
            and isinstance(exc, (ConnectionError, ModelOutputBudgetError, TimeoutError))
        )
        else None,
        error=str(exc),
        clear_active=True,
    )

    return None
