"""Check raw model proposals before constructing executable ToolCall objects."""

from __future__ import annotations

import hashlib
import re

from ...presentation.action_commentary import action_update
from ...types import Message
from ..model.research_sections import active_finding_passage
from . import memory, recovery, sources
from .policy import _PUBLIC_QUEUE_RECEIPT
from .state import Iteration, Reply, TurnState


def _checked_receipt_text(turn: TurnState, text: str) -> str:
    """Never pass off a generated or historical execution id as a new receipt."""
    receipts = turn.station_receipts
    if receipts and any(key not in receipts for key in re.findall(r"exec-[a-zA-Z0-9]{8,}", text or "")):
        # Don't change ids in prose or links: that could retarget a reference
        # to an older job. Use only the server acknowledgements for this turn.
        return "\n\n".join(f"{summary}\n\n本站任务号 `{key}`" for key, summary in receipts.items())
    return text


def interrupted(turn: TurnState, reply: Reply) -> bool:
    return turn.engine._can_deliver_interrupted_turn(turn.contract) and (
        reply.partial
        or str(getattr(reply.response, "finish_reason", "") or "").lower() in {"length", "max_tokens"}
    )


async def deliver_draft(turn: TurnState, step: Iteration, reply: Reply) -> Message:
    engine = turn.engine
    # Do not record incomplete calls as runnable, or spend another call on verification.
    draft = await engine._record_assistant_response(
        response_content="" if reply.calls or step.memory_request else _checked_receipt_text(turn, reply.content),
        tool_calls=None,
        model_response=reply.response,
        stream_message_id=step.stream_id,
        streamed=step.streamed,
        turn_id=turn.turn_id,
        user_message_id=turn.user.id,
        iteration=turn.iteration,
    )
    draft.metadata["output_budget_partial"] = True

    return await turn.interrupt(
        "model_output_budget", "生成最终回复", draft=draft, skipped=len(reply.calls or [])
    )


def _restrict_calls(turn: TurnState, step: Iteration, reply: Reply) -> None:
    engine = turn.engine
    if reply.calls and active_finding_passage(engine.agent, turn.user):
        reply.calls = None
        reply.content = "本轮只起草退修建议，未执行模型请求的操作。请核对原文或补充材料。"
        reply.partial = True
        return
    if step.image_answer and reply.calls:
        reply.calls = None
        reply.content = "未能根据这次识图结果生成可靠回答。请换个问法或重新上传图片。"
        reply.partial = True
    if step.direct_only and reply.calls:
        # Providers can emit calls to schemas not offered for this turn.
        reply.calls = [call for call in reply.calls if (call.get("function") or {}).get("name") != "task"] or None
        if not reply.calls and not reply.content:
            reply.content = "本轮未执行委派，尚未得到可交付的结果。"
            reply.partial = True
    if (
        turn.preparing_local
        and not turn.terminal_summary
        and reply.calls
        and not any((tc.get("function") or {}).get("name") in step.preparation_names for tc in reply.calls)
    ):
        # A provider can return a tool even when its schema wasn't offered.
        reply.content = _PUBLIC_QUEUE_RECEIPT + "未执行额外调用。"
        reply.calls = None
    if turn.repair.source_followup and reply.calls:
        if any((call.get("function") or {}).get("name") not in step.allowed_reads for call in reply.calls):
            reply.content = (
                turn.repair.previous + "\n\n补充核查未完成，不能据此确认：" + turn.repair.source_gap
            )
            reply.calls = None
            turn.terminal_summary = True
    elif turn.repair.attempts > 0 and reply.calls:
        if engine._report_repair_calls_allowed(
            reply.calls,
            turn.repair.paths,
            4 - turn.repair.calls,
            pending_reads=engine._report_repair_readback(turn.start),
            written=turn.repair.written,
        ):
            turn.repair.calls += len(reply.calls)
            turn.repair.written.update(
                str(engine._local_report_repair_path(call["function"]["arguments"]["filePath"]))
                for call in reply.calls
                if call["function"]["name"] == "write"
            )
        else:
            # Reject the entire batch; repair never grants new execution or file targets.
            reply.content = "修订超出已有本地报告范围、重复写入或未预留最终读回额度，未执行该批调用；保留已有结果，仍需修订。"
            reply.calls = None

    if turn.repair.attempts > 0 and not reply.calls:
        protocol_fallback = engine._repair_protocol_fallback(reply.content, turn.repair.previous)
        if protocol_fallback is not None:
            engine._append_session_event(
                "turn.repair_protocol_rejected",
                payload={
                    "reason": "unexecuted_dsml",
                    "repair_attempt": turn.repair.attempts,
                    "raw_response_sha256": hashlib.sha256((reply.content or "").encode()).hexdigest(),
                },
            )
            reply.content = protocol_fallback
            turn.terminal_summary = True

    if turn.terminal_summary and turn.terminal_result is not None and reply.calls:
        reply.content = engine._build_human_terminal_fallback(turn.terminal_result)
        reply.calls = None


async def discard_preview(turn: TurnState, step: Iteration) -> None:
    """Withdraw a transient phase if the decision was cancelled or superseded."""
    if step.phase_shown:
        step.phase_shown = ""
        await turn.engine._emit_model_output_event(
            status="completed", iteration=turn.iteration, message_id=step.stream_id + "-progress",
            content="", presentation="commentary",
        )


async def preceding_note(turn: TurnState, step: Iteration, reply: Reply) -> Message | None:
    """A provider may return separate progress and answer items in a single step."""
    raw = getattr(reply.response, "native_commentary", "")
    engine = turn.engine
    if (not raw or reply.calls or getattr(reply.response, "commentary_only", False)
            or not reply.content or step.memory_request or step.image_answer or step.goal_chat
            or getattr(engine, "approved_context", False)):
        return None
    text, metadata = action_update(engine.agent.messages[turn.start:], [],
                                   prose=_checked_receipt_text(turn, raw), structured="")
    if not text or text == reply.content.strip():
        return None
    note = Message(role="assistant", content=text, presentation="commentary",
                   id=step.stream_id + "-progress", parent_id=turn.user.id,
                   metadata={**metadata, "phase_note": True})
    engine.agent.messages.append(note)
    if text != step.phase_shown:
        await engine._emit_model_output_event(status="completed", iteration=turn.iteration,
                                              message_id=note.id, content=text, presentation="commentary")
    step.phase_shown = ""
    return note


async def publish(turn: TurnState, step: Iteration, reply: Reply) -> Message | None:
    """If recovery or fallback needs another decision, publish no provisional answer."""
    engine = turn.engine
    if not (getattr(reply.response, "commentary_only", False) and not reply.calls):
        if not recovery.check_reply(turn, step, reply):
            return None
        _restrict_calls(turn, step, reply)
        if not await sources.route_reply(turn, step, reply):
            return None
        if step.memory_request:
            memory.bind(turn, step, reply)

    if step.phase_shown and reply.calls and not step.streamed:
        # The same persisted row carries both the note and the real actions.
        step.stream_id += "-progress"
        step.phase_shown = ""
    assistant_msg = await engine._record_assistant_response(
        response_content=_checked_receipt_text(turn, reply.content),
        tool_calls=reply.calls,
        model_response=reply.response,
        stream_message_id=step.stream_id,
        streamed=step.streamed,
        turn_id=turn.turn_id,
        user_message_id=turn.user.id,
        iteration=turn.iteration,
        goal_chat=step.goal_chat,
        image_answer=step.image_answer,
        turn_start_index=turn.start,
        host_tool_dispatch=bool(
            step.browser_route
            or step.memory_request
            or step.image_request
            or step.team_request
            or step.followup_action
            or (getattr(engine, "_gui_plan", None) and engine._gui_plan.pending and not engine._gui_plan.disabled)
            or (
                engine._browser_shortcut
                and engine._browser_shortcut.pending
                and not engine._browser_shortcut.disabled
            )
            or (engine._browser_loop and engine._browser_loop.pending)
            or step.desktop_decision.get("source") in {"decision", "stream", "conditional"}
        ),
    )
    if step.memory_request:
        if not assistant_msg.tool_calls:
            assistant_msg.metadata["memory_verified"] = False
        for call in assistant_msg.tool_calls:
            if call.tool_name == "memory":
                call._memory_request = step.memory_request
    if step.image_request:
        for call in assistant_msg.tool_calls:
            if call.call_id == turn.image_call_id and call.tool_name == "look_at":
                # Host-only binding; never take hashes from provider arguments.
                call._upload_hashes = tuple(item["sha256"] for item in turn.user.input_images)
    if step.team_request:
        for call in assistant_msg.tool_calls or []:
            if call.tool_name == "task" and call.arguments == step.team_request:
                # Transient host provenance. Never accept this flag from tool arguments or history.
                call._host_team_request = True
    if step.browser_route == "task" and turn.goal_id:
        marker = (
            "browser_search_goal_id" if turn.sources.queued_read.search_engine else "browser_fallback_goal_id"
        )
        assistant_msg.metadata[marker] = turn.goal_id
    if reply.partial:
        assistant_msg.metadata["output_budget_partial"] = True

    return assistant_msg
