"""Resolve MCP admission again at the point of use, then invoke the fresh adapter."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ...mcp.agent_integration import MCPTool
from ...runtime.tool_arguments import validate_tool_arguments
from ...runtime.tool_pipeline import ToolPipelineStage, advance_tool_pipeline_stage
from ...types import ToolCall, ToolResult, ToolState
from .admission import published_mcp_tool
from .runtime import start as start_tool

if TYPE_CHECKING:
    from ...tools.base import ToolContext
    from ..tool_executor import AgentToolExecutor


async def execute(
    executor: AgentToolExecutor,
    *,
    tool_call: ToolCall,
    server_name: str,
    mcp_tool_name: str,
    description: str,
    input_schema: dict[str, Any],
    metadata: dict[str, Any],
    context: ToolContext,
) -> ToolResult:
    # Approval can await user input. Re-read admission/schema at the final
    # execution boundary instead of trusting the pre-approval snapshot.
    from ...mcp.agent_specific_mcp import AgentSpecificMCPManager

    current = await published_mcp_tool(tool_call.tool_name)
    rejection = ""
    if executor.agent._resolve_permission_action(tool_call.tool_name) == "deny":
        rejection = "MCP 工具权限已撤销，未执行本次调用。"
    elif (
        current is None
        or current.id != tool_call.tool_name
        or not AgentSpecificMCPManager()._filter_tools_by_agent(
            executor.agent.agent_info, [current]
        )
    ):
        rejection = "MCP tool admission changed or the tool is unavailable."
    elif (
        current.server_name != server_name
        or current._tool_name != mcp_tool_name
        or current._input_schema != input_schema
        or current._metadata != metadata
        or current.description != description
    ):
        rejection = "MCP 工具定义已变化，未执行旧调用；请按新的工具定义重新判断。"
    else:
        validation = validate_tool_arguments(current, tool_call.arguments)
        if not validation.accepted:
            rejection = f"MCP argument validation failed: {validation.location}: {validation.reason}"
    if rejection or current is None:
        tool_call.state = ToolState.ERROR
        tool_call.end_time = executor.agent._current_time()
        tool_call.error = rejection
        return await executor._finalize_and_record(
            tool_call=tool_call,
            result=ToolResult(
                title=tool_call.tool_name,
                output="",
                error=rejection,
                metadata={"execution_skipped": True, "retryable": False},
            ),
            context=context,
            source="mcp-admission",
        )
    result = await _invoke(executor, tool_call, context, current)
    return await executor._finalize_and_record(
        tool_call=tool_call,
        result=result,
        context=context,
        source="mcp",
        mcp_server=server_name,
        mcp_tool_name=mcp_tool_name,
    )


async def _invoke(
    executor: AgentToolExecutor,
    tool_call: ToolCall,
    context: ToolContext,
    current: MCPTool,
) -> ToolResult:
    server_name, mcp_tool_name = current.server_name, current._tool_name
    body_entered = False
    body_completed = False
    try:
        await start_tool(
            executor,
            tool_call,
            context,
            source="mcp",
            mcp_server=server_name,
            mcp_tool_name=mcp_tool_name,
        )
        # Reuse the freshly admitted adapter. Its host schema already has
        # dynamic context; constructing it again would treat that as a
        # remote reserved-field collision. Keep the raw-schema guard intact.
        advance_tool_pipeline_stage(
            ToolPipelineStage.TOOL_BODY_ENTERED,
            route="mcp",
        )
        body_entered = True
        result = await current.execute(tool_call.arguments, context)
        body_completed = True
        advance_tool_pipeline_stage(
            ToolPipelineStage.TOOL_BODY_COMPLETED,
            route="mcp",
            outcome="error" if result.error else "completed",
        )

        tool_call.state = ToolState.COMPLETED
        tool_call.end_time = executor.agent._current_time()

        if result.error:
            error_msg = str(result.error)
            tool_call.state = ToolState.ERROR
            tool_call.error = error_msg
            return ToolResult(
                title=tool_call.tool_name,
                output="",
                error=error_msg,
                metadata=dict(result.metadata or {}),
            )

        tool_call.output = result.output
        return result
    except Exception as exc:
        if body_entered and not body_completed:
            advance_tool_pipeline_stage(
                ToolPipelineStage.TOOL_BODY_COMPLETED,
                route="mcp",
                outcome="error",
                failure_type=type(exc).__name__,
            )
        tool_call.state = ToolState.ERROR
        tool_call.end_time = executor.agent._current_time()
        tool_call.error = str(exc)
        return ToolResult(title=tool_call.tool_name, output="", error=str(exc))
