"""One ordered handoff for every tool result, including refusals and synthetic receipts."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from ...message_context import SESSION_ACTIVITY_READERS
from ...runtime.tool_pipeline import ToolPipelineStage, advance_tool_pipeline_stage
from ...runtime.task_runtime import task_runtime_status_for_tool_result
from ...types import ToolCall, ToolResult

if TYPE_CHECKING:
    from ...tools.base import ToolContext
    from ..tool_executor import AgentToolExecutor


async def maybe_auto_memory(
    executor: AgentToolExecutor,
    *,
    tool_call: ToolCall,
    result: ToolResult,
    context: ToolContext,
    source: str,
    mcp_server: str = "",
) -> None:
    """Try to extract structured knowledge from tool results and write to memory."""
    if not result.output:
        return

    # 跳过只读工具和记忆工具，避免递归写入。
    if tool_call.tool_name in {
        "read", "glob", "grep", "todo", "todo_read", "task_graph_read",
        "memory", "memory_read", "memory_write", "memory_cleanup", "team_memory_read", "team_memory_write",
        "list_workers", "list_teams", *SESSION_ACTIVITY_READERS,
    }:
        return

    try:
        from ...task.summary_schema import SubagentSummaryValidator

        # 尝试提取结构化摘要。
        validation = SubagentSummaryValidator.validate_raw_output(result.output)
        if not validation.get("valid"):
            return

        # 解析摘要。
        try:
            data = json.loads(result.output.strip())
        except (json.JSONDecodeError, TypeError):
            return

        if not isinstance(data, dict):
            return

        confidence = float(data.get("confidence", 0.0) or 0.0)

        verdict = str(data.get("verdict", "") or "").strip()
        summary_text = str(data.get("summary", "") or "").strip()
        if not summary_text:
            return

        # 从工具名称建立任务类型。
        task_type = mcp_server or tool_call.tool_name

        from .context import memory_goal

        if hasattr(context, "_auto_memory_goal"):
            goal = context._auto_memory_goal
        else:
            # Compatibility for callers that construct their own ToolContext.
            messages = getattr(context, "messages", None) or getattr(executor.agent, "messages", [])
            goal = memory_goal(messages, message_id=getattr(context, "message_id", ""))
        if goal is None:
            return

        from ...memory.scoped import collect_global_memory

        await collect_global_memory(
            agent=context.agent,
            workdir=getattr(executor.agent, "workdir", "") or None,
            source=f"auto:{tool_call.tool_name}",
            idempotency_key=(f"tool:{context.session_id}:{context.message_id}:{tool_call.call_id}"
                             if tool_call.call_id else ""),
            tags=["auto_collected", tool_call.tool_name],
            task_type=task_type,
            goal=goal,
            outcome=summary_text,
            confidence=confidence,
            decision=verdict,
            failure_reason="" if verdict not in {"fail", "blocked"} else summary_text[:200],
        )

    except Exception:
        pass  # Best-effort — never block tool execution on memory write failure


def _project_error(tool_call: ToolCall, recorded: ToolResult) -> bool:
    from ..tool_executor import public_tool_error

    # The execution log keeps the original diagnostic for debugging;
    # everything after this boundary receives only the public projection.
    if str(recorded.error or "").strip():
        recorded.error = public_tool_error(
            tool_call.tool_name,
            str(recorded.error),
            recorded.metadata,
        )
        metadata = dict(recorded.metadata or {})
        metadata["error_projected_for_user"] = True
        recorded.metadata = metadata
        tool_call.error = recorded.error
        tool_call.metadata = dict(metadata)

    return bool(
        str(getattr(recorded, "error", "") or "").strip()
        or str(getattr(tool_call, "error", "") or "").strip()
    )


def _record_events(
    executor: AgentToolExecutor,
    tool_call: ToolCall,
    recorded: ToolResult,
    context: ToolContext,
    *,
    source: str,
    failed: bool,
    mcp_server: str,
    mcp_tool_name: str,
) -> None:
    if source == "mcp":
        journal_event_type = "mcp.failed" if failed else "mcp.completed"
    else:
        journal_event_type = "tool.failed" if failed else "tool.completed"
    executor._append_research_tool_event(
        tool_call=tool_call,
        context=context,
        event_type=journal_event_type,
        source=source,
        result=recorded,
        mcp_server=mcp_server,
        mcp_tool_name=mcp_tool_name,
    )
    executor._append_research_subagent_events(
        tool_call=tool_call,
        context=context,
        result=recorded,
    )
    if not failed:
        executor._append_research_artifact_events(
            tool_call=tool_call,
            context=context,
            result=recorded,
        )
        executor._append_research_file_events(
            tool_call=tool_call,
            context=context,
            result=recorded,
        )


async def finish(
    executor: AgentToolExecutor,
    *,
    tool_call: ToolCall,
    result: ToolResult,
    context: ToolContext,
    source: str,
    mcp_server: str = "",
    mcp_tool_name: str = "",
) -> ToolResult:
    from ..tool_executor import _auto_memory_enabled

    advance_tool_pipeline_stage(ToolPipelineStage.FINALIZE_ENTERED, route=source)
    final_result = await executor._finalize_tool_result(tool_call, result)
    recorded = await executor._record_tool_execution(
        tool_call=tool_call,
        result=final_result,
        context=context,
        source=source,
        mcp_server=mcp_server,
        mcp_tool_name=mcp_tool_name,
    )

    failed = _project_error(tool_call, recorded)
    policy = tool_call.metadata.get("policy")
    if isinstance(policy, dict) and policy.get("goal_review_id"):
        from ...server.goal_tool_review import finish_review

        try:
            await finish_review(tool_call, recorded, context)
        except Exception:
            import logging

            logging.getLogger(__name__).exception(
                "Failed to record goal tool review outcome"
            )
    _record_events(
        executor,
        tool_call,
        recorded,
        context,
        source=source,
        failed=failed,
        mcp_server=mcp_server,
        mcp_tool_name=mcp_tool_name,
    )

    # 自动记忆：把结构化结果写入持久记忆。
    if (
        _auto_memory_enabled()
        and getattr(executor.agent, "_exclusive_report", None) is None
    ):
        await executor._maybe_auto_memory(
            tool_call=tool_call,
            result=final_result,
            context=context,
            source=source,
            mcp_server=mcp_server,
        )

    executor._record_tool_runtime(
        tool_call=tool_call,
        context=context,
        status=task_runtime_status_for_tool_result(recorded),
        phase="finalize",
        source=source,
        result=recorded,
        mcp_server=mcp_server,
        mcp_tool_name=mcp_tool_name,
    )

    final_status = (
        "error" if str(getattr(tool_call, "error", "") or "").strip() else "completed"
    )
    await executor._emit_realtime_tool_progress(
        tool_call=tool_call,
        status=final_status,
    )

    advance_tool_pipeline_stage(
        ToolPipelineStage.FINALIZE_COMPLETED,
        route=source,
        outcome=final_status,
    )
    return recorded
