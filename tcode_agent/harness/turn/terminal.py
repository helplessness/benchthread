"""Terminal tool policies and direct deliveries. The batch owns all stream yields."""

from __future__ import annotations

from typing import Any

from ...types import Message, ToolResult
from . import recovery
from .policy import _completed_workflow_report
from .state import Receipt, ToolBatch


def browser_restricted(batch: ToolBatch, receipt: Receipt) -> bool:
    turn, step = batch.turn, batch.step
    engine = turn.engine
    if step.browser_route == "task" and turn.sources.fallback and turn.sources.fallback.restricted:
        stop = ToolResult(
            title="网页访问受限",
            output="",
            error="页面访问受限，已停止自动读取。",
            metadata={"goal_tool_recovery_boundary": True},
        )
        receipt.call.metadata["goal_tool_recovery_boundary"] = True
        turn.terminal_summary, turn.terminal_result = True, stop
        engine._queue_terminal_summary_request(stop, parent_id=receipt.message.id)

        return True
    return False


async def workflow_delivery(batch: ToolBatch, index: int, receipt: Receipt) -> Message | None:
    turn = batch.turn
    engine = turn.engine
    workflow_report = _completed_workflow_report(
        receipt.call,
        receipt.result,
        pending_tools=index + 1 < len(batch.assistant.tool_calls),
    )
    if workflow_report:
        # The declared stage report is the deliverable. A second
        # parent-model rewrite/semantic judge can invent a human
        # acceptance gate after the Workflow has already completed.
        # Do not award a generic VERIFIED/P2 badge for scientific
        # hypotheses; keep the Workflow's own checks and caveats.
        engine.agent._last_outcome_status = ""
        engine.agent._last_outcome_validation = {}
        final_msg = Message(
            role="assistant",
            content=workflow_report,
            id=engine.agent._generate_id(),
            parent_id=turn.user.id,
            metadata={
                "completion_source": "workflow_validated_report",
                "workflow_run_id": (receipt.result.metadata or {}).get("run_id"),
            },
        )
        engine.agent.messages.append(final_msg)

        await turn.finalize(final_msg, "completed")
        return final_msg
    return None


def should_end(batch: ToolBatch, index: int, receipt: Receipt) -> bool:
    turn, step = batch.turn, batch.step
    engine = turn.engine
    if step.memory_request:
        return True
    should_end_turn = engine._should_end_turn_for_tool_result(
        receipt.call,
        receipt.result,
    )
    if step.browser_route == "browser":
        # The delegated renderer gets exactly one open, never a second model-directed action.
        should_end_turn = True
    if receipt.allow_preparation:
        should_end_turn = turn.iteration >= turn.max_iterations and index + 1 == len(
            batch.assistant.tool_calls
        )

    return should_end_turn


def replan_or_summarize(batch: ToolBatch, receipt: Receipt) -> None:
    turn, step = batch.turn, batch.step
    if recovery.try_alternative(turn, step, receipt.result, receipt.call, receipt.message.id):
        return
    key = receipt.recovery_boundary
    receipt.result.metadata[key] = receipt.call.metadata[key] = True
    turn.terminal_summary, turn.terminal_result = True, receipt.result
    turn.engine._queue_terminal_summary_request(receipt.result, parent_id=receipt.message.id)


def requires_fence(batch: ToolBatch, receipt: Receipt, terminal_metadata: dict[str, Any]) -> bool:
    deterministic_control_stop = bool(
        terminal_metadata.get("tool_call_limit_exceeded")
        or terminal_metadata.get("gui_refused_rounds")
        or (terminal_metadata.get("computer_audit") and terminal_metadata.get("outcome_unknown"))
        or (terminal_metadata.get("computer_audit") and receipt.result.error == "screen_locked")
        or terminal_metadata.get("consecutive_tool_failure_limit_exceeded")
    )
    # Loop guards finalize immediately; other terminal results
    # still pass through synthesis and the guidance fence.

    return not deterministic_control_stop and batch.step.browser_route != "browser"


async def queue_error_summary(batch: ToolBatch, receipt: Receipt, terminal_metadata: dict[str, Any]) -> bool:
    if batch.step.memory_request:
        return False
    turn, assistant_msg = batch.turn, batch.assistant
    engine = turn.engine
    result = receipt.result
    if (
        not receipt.blocked_open
        and (
            str(result.error or "").strip()
            or str(terminal_metadata.get("status") or "") in {"blocked", "failed", "terminated"}
        )
        and not bool(dict(result.metadata or {}).get("human_review_required"))
    ):
        turn.terminal_summary = True
        turn.terminal_result = result
        turn.max_iterations = max(turn.max_iterations, turn.iteration + 1)
        summary_request = engine._queue_terminal_summary_request(
            result,
            parent_id=receipt.message.id,
        )
        await engine._persist_turn_state(
            turn_id=turn.turn_id,
            state="summarizing_terminal_error",
            user_message_id=turn.user.id,
            assistant_message_id=assistant_msg.id,
            iteration=turn.iteration,
            extra={
                "terminal_summary_request_id": summary_request.id,
                "terminal_error": str(result.error or "")[:1200],
            },
        )

        return True
    return False


async def deliver(batch: ToolBatch, receipt: Receipt, terminal_metadata: dict[str, Any]) -> Message:
    turn, step, assistant_msg = batch.turn, batch.step, batch.assistant
    engine = turn.engine
    tool_call, result, blocked_open = receipt.call, receipt.result, receipt.blocked_open
    if step.memory_request and not terminal_metadata.get("human_review_required"):
        from .memory import confirmation
        text, verified = confirmation(step.memory_request, receipt)
        final_msg = Message(role="assistant", content=text, id=engine.agent._generate_id(),
                            parent_id=turn.user.id, metadata={"memory_verified": verified})
        engine.agent.messages.append(final_msg)
        return await turn.finalize(final_msg, "completed" if verified else "blocked")
    final_msg = engine._goal_checkpoint_chat_delivery(
        assistant_msg,
        tool_call,
        result,
        user_message_id=turn.user.id,
    ) or Message(
        role="assistant",
        content=engine._append_downloaded_pdf_paths(
            (
                result.error or result.output
                if step.browser_route == "browser"
                else blocked_open or engine._build_terminal_turn_response(result)
            ),
            turn_start_index=turn.start,
            contract=turn.contract,
        ),
        id=engine.agent._generate_id(),
        parent_id=turn.user.id,
    )
    if blocked_open and final_msg.content == blocked_open:
        engine.agent._blocked_browser_open = (engine._browser_loop.request, blocked_open)
    relay = terminal_metadata.get("side_chat_relay") if tool_call.tool_name == "relay_to_main" else None
    if relay:
        final_msg.metadata["side_chat_relay"] = relay
    engine.agent.messages.append(final_msg)

    completed = not result.error and (
        (
            tool_call.tool_name == "computer_observe"
            and terminal_metadata.get("computer_local_wait") == "matched"
        )
        or (tool_call.tool_name == "goal_checkpoint" and terminal_metadata.get("goal_checkpoint"))
        or (relay and relay.get("state") in {"saved", "sent"})
        or step.browser_route == "browser"
    )
    await turn.finalize(final_msg, "completed" if completed else "blocked")
    return final_msg
