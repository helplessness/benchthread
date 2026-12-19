"""Update GUI and repeated-read progress only after the saved receipt reaches the consumer."""

from __future__ import annotations

import time

from ...runtime.computer import ComputerCycleTimer, is_computer_tool
from ...types import Message, ToolCall, ToolResult
from . import recovery
from .policy import _observe_computer_action_progress, _observe_read_progress
from .state import Iteration, Receipt, ToolBatch, TurnState


def record_timing(turn: TurnState, step: Iteration, tool_call: ToolCall, result: ToolResult) -> None:
    if is_computer_tool(tool_call.tool_name):
        timing = (result.metadata or {}).get("computer_timing")
        if timing is not None:
            finished = time.monotonic()
            elapsed = round((finished - step.cycle_start) * 1000)
            timing.update(
                {
                    "setup_ms": round((step.decision_start - step.cycle_start) * 1000),
                    "tool_setup_ms": step.tool_setup_ms,
                    "model_step_ms": round((step.decision_end - step.decision_start) * 1000),
                    "dispatch_overhead_ms": max(
                        0, round((finished - step.decision_end) * 1000) - timing["total_ms"]
                    ),
                    "cycle_ms": elapsed,
                    **step.desktop_decision,
                }
            )
            turn.progress.timer = turn.progress.timer or ComputerCycleTimer()
            turn.progress.timer.note(result.metadata, finished)
            tool_call.metadata["computer_timing"] = timing
        else:
            turn.progress.timer = None
    else:
        turn.progress.timer = None


async def _update_gui(batch: ToolBatch, tool_call: ToolCall, result: ToolResult) -> str | None:
    turn, step, assistant_msg = batch.turn, batch.step, batch.assistant
    engine = turn.engine
    if engine._browser_shortcut and not engine._browser_shortcut.disabled:
        engine._browser_shortcut.record(tool_call, result)
    if (
        engine._browser_loop
        and not engine._browser_loop.pending
        and len(assistant_msg.tool_calls) == 1
        and tool_call.tool_name == "browser"
    ):
        engine._browser_loop.remember_recovery(tool_call, result)
    blocked_open = None
    if turn.progress.browser_only:
        from ..browser_loop import BrowserExecutionLoop, eligible, receipt

        if (
            engine._browser_loop
            and result.error
            and not turn.goal_id
            and not step.browser_route
            and not turn.terminal_summary
            and len(assistant_msg.tool_calls) == 1
        ):
            blocked_open = engine._browser_loop.blocked_open_notice(tool_call, result)
        turn.progress.browser_only = (
            len(assistant_msg.tool_calls) == 1
            and not result.error
            and tool_call.tool_name == "browser"
            and not turn.terminal_summary
        )
        if engine._browser_loop:
            if not turn.progress.browser_only or not engine._browser_loop.record(tool_call, result):
                await engine._browser_loop.close()
                turn.progress.browser_only = False
        elif (
            turn.progress.browser_only
            and eligible(engine.agent, turn.user, tool_call, step.tools)
            and (view := receipt(result))
        ):
            engine._browser_loop = BrowserExecutionLoop(engine.agent, turn.user, tool_call, result, view)
        else:
            turn.progress.browser_only = False
    if turn.progress.desktop_only:
        turn.progress.desktop_only = (
            len(assistant_msg.tool_calls) == 1
            and is_computer_tool(tool_call.tool_name)
            and any(t.name == tool_call.tool_name and t.provider_id == "tcode.builtin" for t in step.tools)
            and not result.error
            and not turn.terminal_summary
            and not turn.repair.attempts
        )
        if turn.progress.desktop_only and (
            result.metadata.get("computer_observation")
            or (result.metadata.get("computer_audit") or {}).get("operation") == "observe"
        ):
            if engine._computer_loop is None:
                from ..computer_loop import ComputerExecutionLoop

                engine._computer_loop = ComputerExecutionLoop(
                    engine.agent, engine.agent._computer_task_intent, step.tools
                )
            engine._computer_loop.record(tool_call, result)
            if engine._computer_loop.disabled:
                await engine._computer_loop.close()
        elif engine._computer_loop:
            await engine._computer_loop.close()

    return blocked_open


def _request_synthesis(turn: TurnState, parent_id: str, purpose: str, content: str) -> None:
    message = Message(
        role="user",
        content=content,
        id=turn.engine.agent._generate_id(),
        parent_id=parent_id,
        metadata={"internal": True, "purpose": purpose},
    )
    turn.append_hidden(message)


async def observe(batch: ToolBatch, tool_index: int, receipt: Receipt) -> bool:
    """True means a different admitted method is already queued; end this batch."""
    turn, step, assistant_msg = batch.turn, batch.step, batch.assistant
    engine = turn.engine
    tool_call, result = receipt.call, receipt.result
    turn.progress.repeats = _observe_read_progress(
        tool_call.tool_name,
        result,
        turn.progress.seen_reads,
        turn.progress.repeats,
    )
    unchanged_actions, computer_progress = _observe_computer_action_progress(
        result,
        turn.progress.actions,
        requested_click_position=(
            engine._computer_loop.requested_click_position(tool_call) if engine._computer_loop else None
        ),
    )

    receipt.blocked_open = await _update_gui(batch, tool_call, result)
    if turn.progress.repeats >= 6 and tool_index + 1 == len(assistant_msg.tool_calls):
        turn.progress.repeats = 0
        if recovery.try_alternative(turn, step, result, tool_call, receipt.message.id):
            # Keep the repeat guard, but allow a different admitted way to inspect the object.
            return True
        # One normal synthesis call: guards and outcome validation still run.
        # No synthetic tool success/error and no cached evidence is substituted.
        turn.progress.synthesis = True
        turn.max_iterations = max(turn.max_iterations, turn.iteration + 1)
        _request_synthesis(
            turn,
            receipt.message.id,
            "read_progress_synthesis",
            (
                "[READ_PROGRESS_BOUNDARY] Six consecutive successful read observations "
                "repeat the same semantic state already obtained in this turn. Stop repeating retrieval. "
                "For discovery, select a returned candidate, narrow with query, or follow next_cursor; otherwise "
                "summarize the evidence actually returned, with its citations and scope. "
                "Distinguish supported facts from unknowns; do not claim missing work succeeded. "
                "This next call is synthesis-only; normal acceptance checks still apply."
            ),
        )
    elif (
        unchanged_actions >= 2
        and computer_progress == "repeated_observe"
        and tool_index + 1 == len(assistant_msg.tool_calls)
    ):
        turn.progress.synthesis = True
        turn.max_iterations = max(turn.max_iterations, turn.iteration + 1)
        turn.progress.actions["passive_observe_repeats"] = 0
        _request_synthesis(
            turn,
            receipt.message.id,
            "computer_observe_synthesis",
            (
                "[COMPUTER_OBSERVE_BOUNDARY] Three successful observations of the same "
                "GUI target returned the same complete semantic state without an intervening "
                "action. Stop requesting approval for the same observation. Use the exact "
                "target_ref, observation_ref, and element tokens already returned to perform "
                "the requested action, or report the concrete reason no safe action is supported. "
                "This next call is synthesis-only; do not claim the application changed."
            ),
        )
    elif (
        unchanged_actions >= 3
        and computer_progress == "unchanged"
        and tool_index + 1 == len(assistant_msg.tool_calls)
    ):
        # Keep this guard independent from repeated-read discovery:
        # these are completed actions followed by fresh observations,
        # but the application semantics did not change.
        turn.progress.synthesis = True
        turn.max_iterations = max(turn.max_iterations, turn.iteration + 1)
        turn.progress.actions["unchanged"] = 0
        _request_synthesis(
            turn,
            receipt.message.id,
            "computer_no_progress_synthesis",
            (
                "[COMPUTER_NO_PROGRESS_BOUNDARY] Three completed GUI actions, each followed "
                "by a fresh observation, produced no verified semantic state change. "
                "Stop blind repetition. Report that the intended application change is not "
                "verified and distinguish it from successful tool delivery. Do not claim goal "
                "success; this next call is synthesis-only and normal acceptance checks apply."
            ),
        )
    elif (
        unchanged_actions >= 3
        and computer_progress == "unverified"
        and tool_index + 1 == len(assistant_msg.tool_calls)
    ):
        turn.max_iterations = max(turn.max_iterations, turn.iteration + 1)
        turn.progress.actions["unverified"] = 0
        _request_synthesis(
            turn,
            receipt.message.id,
            "computer_visual_replan",
            (
                "[COMPUTER_REPLAN_BOUNDARY] The same GUI action family/target/region was "
                "repeated three times without verified target-state progress. Fresh screenshots are "
                "available to compare, but semantic coverage is insufficient, so the outcome "
                "is unknown rather than success or no-progress. Do not repeat that identical "
                "action again. Inspect the newest screenshot and report what is verified and "
                "what remains uncertain. This next call is synthesis-only; no further actions are allowed in this turn."
            ),
        )
    if unchanged_actions >= 3 and computer_progress in {"unchanged", "unverified"}:
        turn.terminal_summary = True
        turn.max_iterations = max(turn.max_iterations, turn.iteration + 1)
        turn.terminal_result = ToolResult(
            title="Computer verification boundary",
            output="Repeated actions have no verified target-state progress. Inspect the latest evidence and report what is verified and what remains uncertain. Do not perform more actions or claim that delivery proves task success.",
            error="computer_verification_limit_exceeded",
            metadata={"verification_required": True, "should_end_turn": True},
        )

    return False
