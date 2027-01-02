"""Run only an exact host-issued wave. Ordinary model batches stay sequential."""
from __future__ import annotations

import asyncio
from functools import partial

from ...runtime.guidance import GuidanceSafePoint
from ...types import ToolResult, ToolState
from ..core import guidance
from . import sources, terminal
from .tool_call import _dispatch, commit


async def _watch(turn, tasks, *, first=False):
    """One abort/steer boundary for tool calls and dependency readiness."""
    agent = turn.engine.agent
    watchers = []
    pending = set(tasks)
    claimed = []
    try:
        abort = asyncio.create_task(agent._abort_event.wait())
        watchers.append(abort)
        port = getattr(agent, "_guidance_port", None)
        steer = (port and getattr(agent, "_guidance_owner_id", None)
                 and guidance.interrupt_enabled("TCODE_STEER_TOOL_INTERRUPT_ENABLED"))
        while pending:
            if steer and len(watchers) == 1:
                watchers.append(guidance.start_steer_wait(port, agent, turn_id=turn.turn_id, timeout_seconds=86400))
            done, _ = await asyncio.wait([*pending, *watchers], return_when=asyncio.FIRST_COMPLETED)
            if abort in done or agent._abort_event.is_set():
                raise asyncio.CancelledError
            progressed = bool(pending.intersection(done))
            pending.difference_update(done)
            if len(watchers) > 1 and watchers[-1] in done:
                if guidance.signal_ready(watchers.pop()):
                    claimed = await turn.engine._claim_pending_guidance(
                        turn_id=turn.turn_id, safe_point=GuidanceSafePoint.AFTER_TOOL_RESULT)
                    if claimed:
                        break
            if first and progressed:
                break
    finally:
        for job in watchers:
            if not job.done():
                job.cancel()
        await asyncio.gather(*watchers, return_exceptions=True)
    return claimed


async def _collect(batch, gui):
    calls = batch.assistant.tool_calls
    tasks = [asyncio.create_task(gui.dispatch(call, partial(_dispatch, batch, call, checkpointed=True)))
             for call in calls]
    try:
        claimed = await _watch(batch.turn, tasks)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    if claimed:
        # Accepted page workers can outlive their dispatch call. Join their
        # cleanup before saving receipts or applying the new instruction.
        await gui.drain_pages()
    return tasks, claimed


async def _wait_for_source(turn, gui):
    """Do not issue a blocking wait for every page when one can unlock a child.

    Wait only for readiness, then collect the normal owner-bound task_wait
    receipt in the next wave. A done event alone never releases a dependency.
    """
    if not any(not lane.done and lane.route.after for lane in gui.lanes.values()):
        return []
    ready = gui.ready()
    if len(ready) < 2 or any(not lane.page or not lane.page.job or lane.page.job.done() for lane in ready):
        return []
    try:
        return await asyncio.wait_for(_watch(turn, [lane.page.job for lane in ready], first=True), timeout=90)
    except TimeoutError:
        for lane in ready:
            if not lane.page.job.done():
                lane.failure = "等待网页回执超时，已停止。"
        await gui.drain_pages(failed_only=True)
        return []


async def run_wave(batch, gui):
    turn, step, assistant = batch.turn, batch.step, batch.assistant
    engine, calls = turn.engine, assistant.tool_calls
    turn.progress.desktop_only = False
    def admitted():
        return (gui.current() and [c.call_id for c in calls] == list(gui.pending)
                and all(gui.matches(c) for c in calls) and gui.admitted(step.tools))

    origins = [sources.check_request(turn, step, c, search_started=False) for c in calls]
    if not admitted() or turn.tool_count + len(calls) > turn.max_tools or any(reason for _, reason in origins):
        # A loading page may be absent from this wave. An invalid batch
        # revokes the shared admission, including those in-flight pages.
        for lane in gui.lanes.values():
            if not lane.done:
                lane.failure = "任务范围、工具权限或预算发生变化，已停止。"
        gui.pending.clear()
        await gui.drain_pages()
        return [engine._append_skipped_tool_result(
            c, parent_id=assistant.id, guidance_ids=[], boundary_kind="gui_scope",
            boundary_reason="计划与当前任务不符，未投递。") for c in calls]

    # Atomically checkpoint this exact set before any tool body can start.
    turn.tool_count += len(calls)
    for call in calls:
        call.start_time = engine.agent._current_time()
        call.state = ToolState.RUNNING
    stamp = dict(turn_id=turn.turn_id, user_message_id=turn.user.id, assistant_message_id=assistant.id,
                 iteration=turn.iteration, pending_tool_calls=calls)
    await engine._persist_turn_state(state="executing_tool", **stamp)
    messages = []
    stop = False
    try:
        if not admitted() or turn.tool_count > turn.max_tools:
            raise asyncio.CancelledError
        tasks, claimed = await _collect(batch, gui)
        for i, (call, job) in enumerate(zip(calls, tasks)):
            if job.cancelled() and not claimed:
                raise asyncio.CancelledError
            if job.cancelled() or job.exception() is not None:
                # A fault is never permission to resend a write. Don't publish
                # raw transport exceptions or use them as a navigation result.
                call.state, call.end_time = ToolState.ERROR, engine.agent._current_time()
                call.error = "操作中断，结果未经核实。"
                result = ToolResult(title="后台核验", output="", error=call.error,
                                    metadata={"outcome_unknown": True, "retryable": False})
                intercepted = None
            else:
                result, intercepted = job.result()
            lane = gui.pending[call.call_id][0]
            result.metadata["gui_lane"] = {"index": list(gui.lanes).index(lane.route.index) + 1,
                                           "width": len(calls), "kind": lane.route.kind}
            if call.tool_name == "computer_discover" and lane.prepared_at is not None:
                result.metadata["gui_lane"]["phase"] = "prepare"
            if lane.route.after:
                positions = {key: n for n, key in enumerate(gui.lanes, 1)}
                result.metadata["gui_lane"].update(
                    after=sorted(positions[k] for k in lane.route.after),
                    inputs=[{"from": positions[r.source], "field": r.field, "sink": r.sink}
                            for r in lane.route.inputs])
            receipt = await commit(batch, i, call, result, intercepted, origins[i][0])
            gui.record(call, receipt.result)
            messages.append(receipt.message)
            stop |= bool(terminal.should_end(batch, i, receipt) or receipt.method_stop or receipt.recovery_boundary)
    except (asyncio.CancelledError, KeyboardInterrupt):
        for call in calls:
            if not engine._has_tool_result_for_call(call.call_id):
                engine._append_interrupted_tool_result(call, parent_id=assistant.id,
                                                       reason="并行任务已中断，未核实的操作不可重放。")
        await engine._persist_turn_state(state="interrupted", clear_active=True, **stamp)
        raise
    finally:
        gui.pending.clear()

    if stop:
        for lane in gui.lanes.values():
            if not lane.done:
                lane.failure = "本轮遇到停止条件，未继续。"
    await gui.drain_pages(failed_only=True)
    context = dict(assistant_message_id=assistant.id, previous_tool_call=calls[-1], pending_tool_calls=[])
    if claimed:
        await gui.close()
    updates = (await turn.claimed(claimed, **context) if claimed else
               await turn.pending(GuidanceSafePoint.AFTER_TOOL_RESULT, **context))
    if updates and not claimed:
        await gui.close()
    if not updates and not claimed and not stop and gui.current():
        if claimed := await _wait_for_source(turn, gui):
            await gui.close()
            updates = await turn.claimed(claimed, **context)
    return messages + updates
