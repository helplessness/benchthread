"""Admit, execute and checkpoint a single tool in the current ordered batch."""

from __future__ import annotations

import json

from ...browser.fallback import desktop_public_read
from ...runtime.computer import is_computer_tool
from ...types import Message, ToolCall, ToolResult, ToolState
from ..tools import loop_guard
from . import observations, recovery, sources
from .policy import _ACCEPTED_WORK_HINT, _PUBLIC_QUEUE_RECEIPT, _ordinary_queue_receipt
from .state import Receipt, ToolBatch


def _skip_before_budget(batch: ToolBatch, tool_index: int, tool_call: ToolCall) -> Message | None:
    """Stale GUI actions and disallowed preparation siblings do not spend tool budget."""
    turn, step, assistant_msg = batch.turn, batch.step, batch.assistant
    engine = turn.engine
    if tool_index and turn.progress.gui_rounds.skip_tail:
        return engine._append_skipped_tool_result(
            tool_call,
            parent_id=assistant_msg.id,
            guidance_ids=[],
            boundary_kind="gui_failed_step",
            boundary_reason="此前的界面操作失败或结果未知，已取消这批后续操作。先核对最新证据，勿重放已投递的操作。",
        )
    if is_computer_tool(tool_call.tool_name) and any(
        is_computer_tool(prior.tool_name)
        and (
            (prior.metadata or {}).get("computer_observation")
            or (prior.metadata or {}).get("computer_discovery")
            or (prior.metadata or {}).get("computer_feedback_error")
        )
        for prior in assistant_msg.tool_calls[:tool_index]
    ):
        # These calls were authored before the fresh feedback existed.
        # Only the desktop loop can rebind a conditional next step.
        return engine._append_skipped_tool_result(
            tool_call,
            parent_id=assistant_msg.id,
            guidance_ids=[],
            boundary_kind="computer_feedback",
            boundary_reason="已跳过按旧画面规划的后续调用，请先检查最新回执。",
        )
    submit = tool_call.tool_name == "mcp_job-protocol-mcp_submit_job"
    fingerprint = engine._tool_call_fingerprint(tool_call) if submit else ""
    if (
        turn.preparing_local
        and tool_call.tool_name not in step.preparation_names
        and not (not turn.goal_preparation and submit and batch.submits and fingerprint not in batch.submits)
    ):
        return engine._append_skipped_tool_result(
            tool_call,
            parent_id=assistant_msg.id,
            guidance_ids=[],
            boundary_kind="async_preparation",
            boundary_reason="已受理，跳过非本地准备调用；不轮询或重提。",
        )
    if submit:
        batch.submits.add(fingerprint)

    return None


async def _dispatch(batch: ToolBatch, tool_call: ToolCall, *, checkpointed=False) -> tuple[ToolResult, ToolResult | None]:
    turn, step, assistant_msg = batch.turn, batch.step, batch.assistant
    engine = turn.engine
    print(f"└─ 工具: {tool_call.tool_name}")
    if not getattr(engine, "approved_context", False) and not is_computer_tool(tool_call.tool_name):
        print(f"参数: {json.dumps(tool_call.arguments, ensure_ascii=False)[:100]}...")
    intercepted = (
        engine._tool_call_limit_result(tool_call, limit=turn.max_tools)
        if turn.tool_count > turn.max_tools
        else await engine._maybe_intercept_duplicate_tool_retry(
            user_message=turn.user_message,
            tool_call=tool_call,
            turn_start_index=turn.start,
        )
    )
    if intercepted is not None:
        result = await engine.agent._tool_executor.record_synthetic_result(
            tool_call,
            intercepted,
        )
    elif step.browser_route == "task" and step.browser_block:
        if step.browser_reused:
            turn.sources.queued_read = None
            tool_call.state = ToolState.SKIPPED
            result = await engine.agent._tool_executor.record_synthetic_result(
                tool_call,
                ToolResult(
                    title="已保留读取记录",
                    output=step.browser_block,
                    metadata={"execution_skipped": True},
                ),
            )
            turn.progress.synthesis = True
        else:
            turn.sources.fallback, turn.sources.queued_read = turn.sources.queued_read, None
            turn.sources.fallback.restricted = True
            tool_call.state, tool_call.error = ToolState.ERROR, step.browser_block
            result = await engine.agent._tool_executor.record_synthetic_result(
                tool_call,
                ToolResult(
                    title="网页访问受限",
                    output="",
                    error=step.browser_block,
                    metadata={"execution_skipped": True, "source_route_unavailable": True},
                ),
            )
    else:
        turn.recovery.attempted.add(tool_call.tool_name)
        if step.lookup_active and tool_call.tool_name == "websearch":
            turn.sources.search_count += 1
            batch.search_started = True
        fallback_token = None
        if step.browser_route == "task":
            turn.sources.fallback = turn.sources.queued_read
            fallback_token = desktop_public_read.set(turn.sources.fallback)
            turn.sources.queued_read = None
        try:
            if checkpointed:
                # The complete wave already owns a single pending checkpoint.
                result = await engine._execute_tool_with_heartbeat(tool_call, iteration=turn.iteration)
            else:
                result = await engine._execute_turn_tool(
                    tool_call,
                    assistant_msg=assistant_msg,
                    turn_id=turn.turn_id,
                    user_message_id=turn.user.id,
                    iteration=turn.iteration,
                )
        finally:
            if fallback_token is not None:
                desktop_public_read.reset(fallback_token)

    return result, intercepted


async def execute(batch: ToolBatch, tool_index: int, tool_call: ToolCall) -> Receipt | Message:
    """A skipped call has a synthetic message and no post-execution side effects."""
    turn, step, assistant_msg = batch.turn, batch.step, batch.assistant
    engine = turn.engine
    skipped = _skip_before_budget(batch, tool_index, tool_call)
    if skipped is not None:
        return skipped
    turn.tool_count += 1
    origin, refusal = sources.check_request(turn, step, tool_call, search_started=batch.search_started)
    if refusal:
        kind, reason = refusal
        return engine._append_skipped_tool_result(
            tool_call,
            parent_id=assistant_msg.id,
            guidance_ids=[],
            boundary_kind=kind,
            boundary_reason=reason,
        )

    result, intercepted = await _dispatch(batch, tool_call)
    return await commit(batch, tool_index, tool_call, result, intercepted, origin)


async def commit(batch, tool_index, tool_call, result, intercepted, origin):
    """Apply policies, append and checkpoint in declaration order, including concurrent calls."""
    turn, step, assistant_msg = batch.turn, batch.step, batch.assistant
    engine = turn.engine
    sources.record_result(turn, step, tool_call, result, intercepted=intercepted, origin=origin)
    if tool_call.tool_name == "task":
        turn.consecutive_failures = 0
    elif str(result.error or "").strip():
        turn.consecutive_failures += 1
    else:
        turn.consecutive_failures = 0

    observations.record_timing(turn, step, tool_call, result)
    turn.progress.gui_rounds.record(tool_call.tool_name, result, first=tool_index == 0)
    result = loop_guard.apply_policy(
        engine,
        tool_call,
        result,
        retries=turn.retries,
        consecutive_failures=turn.consecutive_failures,
        turn_start_index=turn.start,
    )

    method_stop, recovery_boundary = recovery.record_failure(turn, step, tool_call, result)
    if is_computer_tool(tool_call.tool_name):
        if result.metadata.get("computer_timing"):
            print(
                "[Computer timing] " + json.dumps(result.metadata["computer_timing"], separators=(",", ":"))
            )
    elif not getattr(engine, "approved_context", False):
        print(engine._tool_result_console_line(result))

    allow_preparation = _ordinary_queue_receipt(engine.agent, tool_call, result)
    content = result.output or result.error or ""
    if allow_preparation:
        turn.preparing_local = True
        if result.metadata.get("identifier_kind") == "site_execution_id":
            key = result.metadata["execution_id"]
            turn.station_receipts[key] = content
            content += (
                f"\n本站本轮受理编号为 {key}。仅在需要时原样引用，不使用其他轮次的编号。"
                "请结合原始需求简要说明提交了什么、还在等待什么以及结果将如何处理。"
                "结果保留在本站。只做与计算结果无关且已获授权的准备工作，不轮询、不取结果、不重提，不假设结果。"
            )
        else:
            content = _PUBLIC_QUEUE_RECEIPT + "\n" + _ACCEPTED_WORK_HINT
    tool_result_msg = Message(
        role="tool",
        content=content,
        id=engine.agent._generate_id(),
        parent_id=assistant_msg.id,
    )
    tool_result_msg.tool_calls = [tool_call]
    if not intercepted and not allow_preparation:
        from ...presentation.comparison_data import record_receipt
        record_receipt(tool_result_msg, tool_call, result)
    engine.agent.messages.append(tool_result_msg)
    turn.recovery.last_failure = (result, tool_call, tool_result_msg.id) if recovery_boundary else None
    await engine._persist_turn_state(
        turn_id=turn.turn_id,
        state="tool_result_recorded",
        user_message_id=turn.user.id,
        assistant_message_id=assistant_msg.id,
        iteration=turn.iteration,
        pending_tool_calls=assistant_msg.tool_calls,
    )

    return Receipt(tool_call, result, tool_result_msg, allow_preparation, method_stop, recovery_boundary)
