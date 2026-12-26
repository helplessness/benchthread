"""Stream a single ordered tool batch. Only the outer driver advances model iterations."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import suppress

from ...runtime.guidance import GuidanceSafePoint
from ...types import Message, ToolCall
from ..gui_recovery import GuiRounds
from . import observations, sources, terminal
from .state import Receipt, ToolBatch
from .tool_call import execute


def _skip_tail(batch: ToolBatch, pending: list[ToolCall], kind: str, reason: str) -> Iterator[Message]:
    """Create each skipped receipt lazily, in case the stream closes mid-batch."""
    for call in pending:
        yield batch.turn.engine._append_skipped_tool_result(
            call,
            parent_id=batch.assistant.id,
            guidance_ids=[],
            boundary_kind=kind,
            boundary_reason=reason,
        )


async def _after_tool_guidance(batch: ToolBatch, tool_index: int, tool_call: ToolCall) -> list[Message]:
    turn = batch.turn
    engine = turn.engine
    guidance_port = getattr(engine.agent, "_guidance_port", None)
    if bool(getattr(tool_call, "_release_deferred_guidance", False)):
        tool_call._release_deferred_guidance = False
        if guidance_port is not None:
            # Failure to release a deferred item must not discard already claimed guidance.
            with suppress(Exception):
                await guidance_port.release_deferred_for_turn(
                    session_id=str(getattr(engine.agent, "session_id", "") or ""),
                    turn_id=turn.turn_id,
                )
    preclaimed_guidance = list(getattr(tool_call, "_guidance_claimed_items", []) or [])
    tool_call._guidance_claimed_items = []

    context = {
        "pending_tool_calls": batch.assistant.tool_calls[tool_index + 1 :],
        "assistant_message_id": batch.assistant.id,
        "previous_tool_call": tool_call,
    }
    if preclaimed_guidance:
        return await turn.claimed(preclaimed_guidance, **context)
    return await turn.pending(GuidanceSafePoint.AFTER_TOOL_RESULT, **context)


async def run(batch: ToolBatch) -> AsyncIterator[Message]:
    """An exhausted batch requests a new model step unless it already delivered a final message."""
    turn, step, assistant_msg = batch.turn, batch.step, batch.assistant
    engine = turn.engine
    # Check the whole published proposal first, then check again at each dispatch boundary.
    guidance = await turn.pending(
        GuidanceSafePoint.BEFORE_FIRST_TOOL,
        pending_tool_calls=assistant_msg.tool_calls,
        assistant_message_id=assistant_msg.id,
    )
    if guidance:
        if gui := getattr(engine, "_gui_plan", None):
            await gui.close()
        if step.browser_route == "task":
            turn.sources.queued_read = None
        for message in guidance:
            yield message
        return

    print(f"\n🔧 第 {turn.iteration} 轮工具调用:")
    turn.progress.gui_rounds.skip_tail = False
    gui = getattr(engine, "_gui_plan", None)
    if gui and gui.pending:
        from .gui_batch import run_wave

        for message in await run_wave(batch, gui):
            yield message
        return
    proposal = object()
    for tool_index, tool_call in enumerate(assistant_msg.tool_calls):
        guidance = await turn.pending(
            GuidanceSafePoint.BEFORE_NEXT_TOOL if tool_index else GuidanceSafePoint.BEFORE_FIRST_TOOL,
            pending_tool_calls=assistant_msg.tool_calls[tool_index:],
            assistant_message_id=assistant_msg.id,
            previous_tool_call=assistant_msg.tool_calls[tool_index - 1] if tool_index else None,
        )
        if guidance:
            for message in guidance:
                yield message
            turn.progress.gui_rounds = GuiRounds()
            return

        if tool_call.tool_name == "mcp_job-protocol-mcp_submit_job":
            from ...mcp.site_targets import submit_proposal

            token = submit_proposal.set(proposal)
            try:
                receipt = await execute(batch, tool_index, tool_call)
            finally:
                submit_proposal.reset(token)
        else:
            receipt = await execute(batch, tool_index, tool_call)
        if not isinstance(receipt, Receipt):
            yield receipt
            continue
        yield receipt.message
        if await observations.observe(batch, tool_index, receipt):
            return
        progress_message = await engine._append_public_tool_progress(
            tool_call,
            assistant_msg=assistant_msg,
            turn_start_index=turn.start,
            turn_id=turn.turn_id,
            user_message_id=turn.user.id,
            iteration=turn.iteration,
        )
        if progress_message is not None:
            yield progress_message

        if (
            turn.terminal_summary
            and turn.terminal_result is not None
            and turn.terminal_result.error == "computer_verification_limit_exceeded"
        ):
            for message in _skip_tail(
                batch,
                assistant_msg.tool_calls[tool_index + 1 :],
                "computer_verification_boundary",
                "Skipped because repeated GUI actions have no verified target-state progress. Report the latest evidence before performing further actions.",
            ):
                yield message
            await engine._persist_turn_state(
                turn_id=turn.turn_id,
                state="summarizing_verification_boundary",
                user_message_id=turn.user.id,
                assistant_message_id=assistant_msg.id,
                iteration=turn.iteration,
            )

            return

        guidance = await _after_tool_guidance(batch, tool_index, tool_call)
        if guidance:
            for message in guidance:
                yield message
            turn.progress.gui_rounds = GuiRounds()
            return

        result = receipt.result
        if sources.queue_fallback(turn, step, tool_call, result):
            for message in _skip_tail(
                batch,
                assistant_msg.tool_calls[tool_index + 1 :],
                "desktop_browser_fallback",
                "先核对需要渲染的公开网页。",
            ):
                yield message
            return
        if terminal.browser_restricted(batch, receipt):
            return

        report = await terminal.workflow_delivery(batch, tool_index, receipt)
        if report is not None:
            batch.finished = True
            yield report
            return

        should_end = terminal.should_end(batch, tool_index, receipt)
        if result.metadata.get("tool_call_limit_exceeded") and engine._can_deliver_interrupted_turn(
            turn.contract
        ):
            remaining = assistant_msg.tool_calls[tool_index + 1 :]
            for message in _skip_tail(batch, remaining, "tool_budget", "本轮工具额度已用完，未执行。"):
                yield message
            batch.finished = True
            yield await turn.interrupt("tool_budget", "执行下一步", skipped=1 + len(remaining))
            return
        if not should_end:
            continue

        collected, extra = await engine.agent._try_async_followup_collect(result, assistant_msg.id)
        for message in extra:
            yield message
        if collected:
            return
        metadata = dict(result.metadata or {})
        if receipt.method_stop and turn.iteration < turn.max_iterations:
            for message in _skip_tail(
                batch,
                assistant_msg.tool_calls[tool_index + 1 :],
                "goal_method_stop",
                "原路线已触发连续失败保护；不执行本批剩余调用。",
            ):
                yield message
            terminal.replan_or_summarize(batch, receipt)
            return
        if terminal.requires_fence(batch, receipt, metadata):
            if await terminal.queue_error_summary(batch, receipt, metadata):
                return
            guidance = await turn.pending(
                GuidanceSafePoint.BEFORE_FINALIZE,
                pending_tool_calls=assistant_msg.tool_calls[tool_index + 1 :],
                assistant_message_id=assistant_msg.id,
            )
            if guidance or not await turn.fence_completion():
                for message in guidance:
                    yield message
                turn.progress.gui_rounds = GuiRounds()
                return
        batch.finished = True
        yield await terminal.deliver(batch, receipt, metadata)
        return
