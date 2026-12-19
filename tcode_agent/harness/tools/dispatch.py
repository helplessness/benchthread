"""Route a policy-approved call inside the existing ToolExecutionPipeline."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import TYPE_CHECKING

from ...runtime.tool_pipeline import ToolPipelineStage, advance_tool_pipeline_stage
from ...types import ToolCall, ToolResult, ToolState

if TYPE_CHECKING:
    from ...mcp.agent_integration import MCPTool
    from ...tools.base import Tool, ToolContext
    from ..policy import ToolPolicyDecision
    from ..tool_executor import AgentToolExecutor


async def execute_approved(
    executor: AgentToolExecutor,
    tool_call: ToolCall,
    context: ToolContext,
    *,
    policy: ToolPolicyDecision,
    local_tool: Tool | None,
    mcp_tool: MCPTool | None,
) -> ToolResult:
    """Use the resolved tools and preserve the executor's final MCP admission check."""
    # Approval must precede every sandbox body, including generic routing.
    if policy.action == "route_sandbox":
        # Non-command tools retain their own validated execution semantics.
        if executor._extract_tool_command(tool_call):
            advance_tool_pipeline_stage(ToolPipelineStage.ROUTE_SELECTED, route="sandbox")
            sandbox_result = await executor._execute_in_sandbox(tool_call, context)
            if sandbox_result is not None:
                return sandbox_result
        policy = replace(
            policy,
            action="allow",
            source="policy",
            metadata={**policy.metadata, "native_tool_handling": True},
        )
        executor._set_tool_policy_metadata(tool_call, policy)

    executor.agent._emit_agent_hook(
        "tool.validate.before",
        {
            "agent": executor.agent.agent_info.name,
            "session_id": executor.agent.session_id,
            "tool": tool_call.tool_name,
            "call_id": tool_call.call_id,
        },
    )

    if mcp_tool is not None:
        advance_tool_pipeline_stage(ToolPipelineStage.ROUTE_SELECTED, route="mcp")
        return await executor._execute_mcp_tool(
            tool_call=tool_call,
            server_name=mcp_tool.server_name,
            mcp_tool_name=mcp_tool._tool_name,
            description=mcp_tool.description,
            input_schema=mcp_tool._input_schema,
            metadata=mcp_tool._metadata,
            context=context,
        )

    if not local_tool:
        advance_tool_pipeline_stage(
            ToolPipelineStage.ROUTE_SELECTED,
            route="missing",
            outcome="not-found",
        )
        return await executor._finalize_and_record(
            tool_call=tool_call,
            result=ToolResult(
                title="",
                output="",
                error=f"Tool not found: {tool_call.tool_name}",
            ),
            context=context,
            source="missing",
        )

    return await _execute_builtin(executor, tool_call, context, local_tool)


def inner_timeout_message(exc: BaseException) -> str:
    text = str(exc or "").strip()
    lowered = text.lower()
    if text and (
        "llm request timed out" in lowered
        or "subagent turn timed out" in lowered
        or "provider request timed out" in lowered
    ):
        return text
    return ""


def _timeout_result(
    executor: AgentToolExecutor,
    tool_call: ToolCall,
    timeout_seconds: float,
    exc: TimeoutError,
) -> ToolResult:
    """Keep upstream timeouts retryable and distinguish them from the local wall clock."""
    inner_timeout_text = inner_timeout_message(exc)
    timeout_text = inner_timeout_text or (
        f"Tool execution timed out after {timeout_seconds:g}s: {tool_call.tool_name}"
    )
    tool_call.state = ToolState.ERROR
    tool_call.error = timeout_text
    tool_call.end_time = executor.agent._current_time()
    metadata = {
        "tool_timeout": not bool(inner_timeout_text),
        "timeout_seconds": timeout_seconds,
        "terminal_tool_error": True,
        "retryable": bool(inner_timeout_text),
        "should_end_turn": True,
    }
    if inner_timeout_text:
        metadata["upstream_timeout"] = True
    return ToolResult(title=tool_call.tool_name, output="", error=timeout_text, metadata=metadata)


async def _execute_builtin(
    executor: AgentToolExecutor,
    tool_call: ToolCall,
    context: ToolContext,
    tool: Tool,
) -> ToolResult:
    advance_tool_pipeline_stage(
        ToolPipelineStage.ROUTE_SELECTED,
        route="builtin",
    )
    body_entered = False
    body_completed = False
    try:
        tool_call.state = ToolState.RUNNING
        tool_call.start_time = executor.agent._current_time()
        executor._append_research_tool_event(
            tool_call=tool_call,
            context=context,
            event_type="tool.started",
            source="builtin",
        )
        executor._record_tool_runtime(
            tool_call=tool_call,
            context=context,
            status="running",
            phase="execute",
            source="builtin",
        )
        await executor._emit_realtime_tool_progress(
            tool_call=tool_call,
            status="running",
        )
        timeout_seconds = executor._builtin_tool_timeout_seconds(tool_call.tool_name)
        try:
            advance_tool_pipeline_stage(
                ToolPipelineStage.TOOL_BODY_ENTERED,
                route="builtin",
            )
            body_entered = True
            executor._mark_approved_tool_started(tool_call, context)
            if timeout_seconds > 0:
                result = await asyncio.wait_for(
                    tool.execute(tool_call.arguments, context),
                    timeout=timeout_seconds,
                )
            else:
                result = await tool.execute(tool_call.arguments, context)
        except TimeoutError as exc:
            timeout_result = _timeout_result(executor, tool_call, timeout_seconds, exc)
            body_completed = True
            advance_tool_pipeline_stage(
                ToolPipelineStage.TOOL_BODY_COMPLETED,
                route="builtin",
                outcome="timeout",
                failure_type=type(exc).__name__,
            )
            return await executor._finalize_and_record(
                tool_call=tool_call,
                result=timeout_result,
                context=context,
                source="builtin",
            )
        body_completed = True
        advance_tool_pipeline_stage(
            ToolPipelineStage.TOOL_BODY_COMPLETED,
            route="builtin",
            outcome="error" if result.error else "completed",
        )
        if result.error:
            tool_call.state = ToolState.ERROR
            tool_call.error = str(result.error)
        else:
            tool_call.state = ToolState.COMPLETED
        tool_call.output = result.output
        tool_call.end_time = executor.agent._current_time()
        return await executor._finalize_and_record(
            tool_call=tool_call,
            result=result,
            context=context,
            source="builtin",
        )
    except Exception as exc:  # noqa: BLE001 - surface tool exceptions through the result pipeline
        if body_entered and not body_completed:
            advance_tool_pipeline_stage(
                ToolPipelineStage.TOOL_BODY_COMPLETED,
                route="builtin",
                outcome="error",
                failure_type=type(exc).__name__,
            )
        inner_timeout_text = inner_timeout_message(exc)
        tool_call.state = ToolState.ERROR
        tool_call.error = inner_timeout_text or str(exc)
        tool_call.end_time = executor.agent._current_time()
        metadata = None
        if inner_timeout_text:
            metadata = {
                "tool_timeout": False,
                "upstream_timeout": True,
                "terminal_tool_error": True,
                "retryable": True,
                "should_end_turn": True,
            }
        return await executor._finalize_and_record(
            tool_call=tool_call,
            result=ToolResult(
                title="",
                output="",
                error=inner_timeout_text or str(exc),
                metadata=metadata,
            ),
            context=context,
            source="builtin",
        )
