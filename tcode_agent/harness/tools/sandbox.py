"""Generic command sandbox. Tools with native handling keep their own route."""

from __future__ import annotations

from typing import TYPE_CHECKING, Optional

from ...runtime.tool_pipeline import ToolPipelineStage, advance_tool_pipeline_stage
from ...types import ToolCall, ToolResult, ToolState
from .runtime import start as start_tool

if TYPE_CHECKING:
    from ...tools.base import ToolContext
    from ..tool_executor import AgentToolExecutor


def extract_command(tool_call: ToolCall) -> str:
    """Extract the shell command from a tool call for sandbox execution."""
    # Only these tools define a shell-command contract. A similarly named
    # field on a read, glue-code or MCP tool is data, not permission to run it.
    if tool_call.tool_name not in {"bash", "exec"}:
        return ""
    args = dict(tool_call.arguments or {})
    cmd = str(args.get("command", "") or "").strip()
    if cmd:
        return cmd
    cmd = str(args.get("cmd", "") or "").strip()
    if cmd:
        return cmd
    return ""


async def execute(
    executor: AgentToolExecutor,
    tool_call: ToolCall,
    context: ToolContext,
) -> Optional[ToolResult]:
    """Execute a command-like tool in the sandbox and fail closed on errors."""
    result = await _run(executor, tool_call, context)
    if result is None:
        return None
    return await executor._finalize_and_record(
        tool_call=tool_call,
        result=result,
        context=context,
        source="sandbox",
    )


async def _run(
    executor: AgentToolExecutor,
    tool_call: ToolCall,
    context: ToolContext,
) -> ToolResult | None:
    body_entered = False
    body_completed = False
    try:
        from ...runtime.sandbox import (
            build_tool_sandbox_spec,
            get_sandbox_runtime,
        )

        command = executor._extract_tool_command(tool_call)
        if not command:
            return None

        spec = build_tool_sandbox_spec(
            tool_name=tool_call.tool_name,
            command=command,
            requested_workdir=getattr(executor.agent, "workdir", "") or None,
            timeout_seconds=None,
            context=context,
        )

        runtime = get_sandbox_runtime()
        await start_tool(executor, tool_call, context, source="sandbox")
        body_entered = True
        advance_tool_pipeline_stage(
            ToolPipelineStage.TOOL_BODY_ENTERED,
            route="sandbox",
        )
        executor._mark_approved_tool_started(tool_call, context)
        result = await runtime.run_once(spec)
        body_completed = True
        advance_tool_pipeline_stage(
            ToolPipelineStage.TOOL_BODY_COMPLETED,
            route="sandbox",
            outcome=str(result.status or "unknown"),
        )
        tool_call.end_time = executor.agent._current_time()

        metadata = {
            "sandbox_executed": True,
            "sandbox_job_id": result.sandbox_job_id,
            "container_id": result.container_id,
            "container_name": result.container_name,
            "exit_code": result.exit_code,
        }
        if result.status == "completed":
            tool_call.state = ToolState.COMPLETED
            tool_call.output = result.stdout
            error = result.stderr or None
        else:
            tool_call.state = ToolState.ERROR
            error = f"sandbox {result.status}: {result.stderr or result.stdout}"
            tool_call.error = error
            metadata["sandbox_status"] = result.status
        return ToolResult(
            title=f"{tool_call.tool_name} [sandbox]",
            output=result.stdout,
            error=error,
            metadata={**metadata, **dict(result.metadata or {})},
        )
    except Exception as exc:
        if body_entered and not body_completed:
            advance_tool_pipeline_stage(
                ToolPipelineStage.TOOL_BODY_COMPLETED,
                route="sandbox",
                outcome="error",
                failure_type=type(exc).__name__,
            )
        tool_call.state = ToolState.ERROR
        tool_call.end_time = executor.agent._current_time()
        detail = str(exc or "").strip() or "no exception message"
        tool_call.error = f"Sandbox execution failed: {type(exc).__name__}: {detail}"
        return ToolResult(
            title=f"{tool_call.tool_name} [sandbox]",
            output="",
            error=tool_call.error,
            metadata={
                "sandbox_executed": False,
                "sandbox_fail_closed": True,
                "exception_type": type(exc).__name__,
            },
        )
