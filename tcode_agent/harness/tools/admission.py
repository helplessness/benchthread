"""MCP discovery, argument rejections and pre-dispatch policy checks."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ...mcp.agent_integration import MCPTool
from ...mcp.manager_auto import MCPManager
from ...runtime.tool_pipeline import ToolPipelineStage, advance_tool_pipeline_stage
from ...tools.base import ToolContext
from ...types import ToolCall, ToolResult, ToolState
from ..policy import ToolPolicyDecision, ToolPolicyEngine

if TYPE_CHECKING:
    from ...runtime.tool_arguments import ToolArgumentValidation
    from ...tools.base import Tool
    from ..tool_executor import AgentToolExecutor


NATIVE_SANDBOX_TOOLS = {
    "bash",
    "exec",
    "import_resource",
    "process",
    "browser",
    "skill_run",
}


async def published_mcp_tool(name: str) -> MCPTool | None:
    """Build from the raw catalog each time, including after a wait for approval."""
    try:
        info = (await MCPManager.get_tools()).get(name)
        return MCPTool.from_definition(name, info) if info else None
    except Exception:
        return None


async def resolve_mcp(executor: AgentToolExecutor, tool_call: ToolCall) -> tuple[MCPTool | None, bool]:
    mcp_tool = None
    mcp_admitted = True
    if tool_call.tool_name.startswith("mcp_"):
        # Resolve exact published definitions, never guess a server/tool
        # from a name or trust an old process-global MCP registration.
        from ...mcp.agent_specific_mcp import AgentSpecificMCPManager

        mcp_tool = await published_mcp_tool(tool_call.tool_name)
        mcp_admitted = bool(
            mcp_tool
            and mcp_tool.id == tool_call.tool_name
            and AgentSpecificMCPManager()._filter_tools_by_agent(executor.agent.agent_info, [mcp_tool])
        )
    if mcp_admitted and mcp_tool is not None and set(tool_call.arguments or {}) == {"arguments"}:
        executor.agent._unwrap_tool_argument_envelope(tool_call, mcp_tool)
    return mcp_tool, mcp_admitted


def _validation_failure(tool_call: ToolCall, details: dict[str, Any]) -> ToolResult:
    return ToolResult(
        title=f"{tool_call.tool_name} [参数校验未通过]",
        output="",
        error=tool_call.error,
        metadata={
            **details,
            "execution_skipped": True,
            "retryable": True,
            "terminal_tool_error": False,
            "should_end_turn": False,
            "execution_environment": {
                "location": "not_executed",
                "label": "Not executed",
                "sandboxed": False,
            },
        },
    )


async def reject_parse_error(
    executor: AgentToolExecutor,
    tool_call: ToolCall,
    context: ToolContext,
    argument_parse_error: dict[str, Any],
) -> ToolResult:
    advance_tool_pipeline_stage(
        ToolPipelineStage.ARGUMENT_VALIDATION_REJECTED,
        outcome="rejected",
    )
    line = int(argument_parse_error.get("line", 0) or 0)
    column = int(argument_parse_error.get("column", 0) or 0)
    location = f"（第 {line} 行，第 {column} 列）" if line and column else ""
    tool_call.state = ToolState.ERROR
    tool_call.end_time = executor.agent._current_time()
    tool_call.error = (
        "模型生成的工具参数不是完整有效的 JSON"
        f"{location}，为避免误执行已阻止本次调用。"
        "请重新生成完整参数；不要复用被截断或缺少分隔符的片段。"
    )
    return await executor._finalize_and_record(
        tool_call=tool_call,
        result=_validation_failure(tool_call, {"argument_parse_error": argument_parse_error}),
        context=context,
        source="llm_argument_validation",
    )


async def reject_arguments(
    executor: AgentToolExecutor,
    tool_call: ToolCall,
    context: ToolContext,
    validation: ToolArgumentValidation,
) -> ToolResult:
    advance_tool_pipeline_stage(
        ToolPipelineStage.ARGUMENT_VALIDATION_REJECTED,
        outcome="rejected",
    )
    error = f"工具参数未通过 {validation.validator} 校验：{validation.location}: {validation.reason}"
    tool_call.state = ToolState.ERROR
    tool_call.end_time = executor.agent._current_time()
    tool_call.error = error
    details = {
        "validator": validation.validator,
        "location": validation.location,
        "accepted": False,
        "arguments_written_back": False,
    }
    if tool_call.tool_name in {
        "computer_input_action",
        "computer_type_text",
        "computer_press_key",
        "computer_scroll",
    }:
        from ...tools.builtin.computer import computer_input_argument_rejection

        rejected = computer_input_argument_rejection(tool_call.tool_name)
        rejected.metadata["argument_validation"] = details
        tool_call.error = rejected.error
    else:
        rejected = _validation_failure(tool_call, {"argument_validation": details})
    return await executor._finalize_and_record(
        tool_call=tool_call,
        result=rejected,
        context=context,
        source="argument-validation",
    )


async def evaluate(
    executor: AgentToolExecutor,
    tool_call: ToolCall,
    context: ToolContext,
    *,
    local_tool: Tool | None,
    mcp_tool: MCPTool | None,
    mcp_admitted: bool,
) -> ToolPolicyDecision | ToolResult:
    """Keep the policy inputs live across risk review and finalize a human review exactly once."""
    permission_action = executor.agent._resolve_permission_action(tool_call.tool_name)
    always_allowed = tool_call.tool_name in getattr(
        executor.agent,
        "_always_allowed_tools",
        set(),
    )

    def current_policy() -> ToolPolicyDecision:
        return ToolPolicyEngine.evaluate(
            tool_name=tool_call.tool_name,
            context=context,
            execution_profile=getattr(executor.agent, "_execution_profile", None),
            permission_action=permission_action,
            native_sandbox_tools=set(NATIVE_SANDBOX_TOOLS),
            always_allowed=always_allowed,
            tool_arguments=tool_call.arguments,
            resolved_tool=local_tool or mcp_tool,
        )

    policy = current_policy()
    if not mcp_admitted:
        policy = ToolPolicyDecision(
            action="deny",
            source="mcp-admission",
            reason=f"MCP tool is unavailable or not admitted for this Agent: {tool_call.tool_name}",
            capability=policy.capability,
            metadata=policy.metadata,
        )
    goal_risk_review = getattr(executor.agent, "_goal_risk_reviewer", None)
    if policy.source == "biosafety-policy" and callable(goal_risk_review):
        await goal_risk_review(tool_call, context)
        # A review is evidence, not permission. Re-run the complete existing
        # policy chain, including explicit denies, sandbox and approvals.
        policy = current_policy()
    if (
        local_tool is not None
        and mcp_tool is None
        and callable((context.extra or {}).get("__goal_checkpoint__"))
    ):
        from ...server.goal_tool_review import review_tool_call

        reviewed = await review_tool_call(
            tool_call, context, policy, native_sandbox_tools=set(NATIVE_SANDBOX_TOOLS)
        )
        if isinstance(reviewed, ToolResult):
            tool_call.state = ToolState.ERROR if reviewed.error else ToolState.COMPLETED
            tool_call.error = reviewed.error
            tool_call.end_time = executor.agent._current_time()
            return await executor._finalize_and_record(
                tool_call=tool_call, result=reviewed, context=context, source="human-review"
            )
        policy = reviewed
    return policy
