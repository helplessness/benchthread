"""Publish task runtime metadata and rate-limited progress."""

from __future__ import annotations

import asyncio
import os
from typing import TYPE_CHECKING, Any

from ...runtime.task_runtime import (
    TaskRuntimeStore,
    compact_runtime_text,
    task_runtime_id_for_tool_call,
)
from ...runtime.tool_progress import coerce_tool_progress_event
from ...tools.base import ToolContext
from ...types import ToolCall, ToolResult, ToolState

if TYPE_CHECKING:
    from ..tool_executor import AgentToolExecutor


async def start(
    executor: AgentToolExecutor,
    tool_call: ToolCall,
    context: ToolContext,
    *,
    source: str,
    mcp_server: str = "",
    mcp_tool_name: str = "",
) -> None:
    """Publish one start in the same order for every admitted execution route."""
    tool_call.state = ToolState.RUNNING
    tool_call.start_time = executor.agent._current_time()
    remote = {"mcp_server": mcp_server, "mcp_tool_name": mcp_tool_name} if source == "mcp" else {}
    executor._append_research_tool_event(
        tool_call=tool_call,
        context=context,
        event_type="mcp.called" if source == "mcp" else "tool.started",
        source=source,
        **remote,
    )
    executor._record_tool_runtime(
        tool_call=tool_call,
        context=context,
        status="running",
        phase="execute" if source == "builtin" else source,
        source=source,
        **remote,
    )
    await executor._emit_realtime_tool_progress(tool_call=tool_call, status="running")


def tool_runtime_metadata(
    executor: AgentToolExecutor,
    *,
    tool_call: ToolCall,
    result: ToolResult | None = None,
    source: str = "",
    mcp_server: str = "",
    mcp_tool_name: str = "",
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    tool_metadata = dict(getattr(tool_call, "metadata", {}) or {})
    result_metadata = dict(getattr(result, "metadata", {}) or {}) if result else {}
    policy = dict(tool_metadata.get("policy") or result_metadata.get("policy") or {})
    capability = dict(policy.get("capability") or {})
    result_budget_tokens = int(capability.get("result_budget_tokens") or 0)
    output_preview = ""
    error_preview = ""
    if result is not None:
        output_preview = compact_runtime_text(
            getattr(result, "output", "") or "",
            result_budget_tokens=result_budget_tokens,
        )
        error_preview = compact_runtime_text(
            getattr(result, "error", "") or "",
            default_chars=2000,
        )

    external_refs = {
        key: value
        for key, value in {
            "identifier": result_metadata.get("identifier"),
            "job_id": result_metadata.get("job_id"),
            "process_id": result_metadata.get("process_id"),
            "sandbox_job_id": result_metadata.get("sandbox_job_id"),
            "workflow_run_id": result_metadata.get("run_id") or result_metadata.get("workflow_run_id"),
            "review_id": result_metadata.get("id"),
            "id": result_metadata.get("task_id")
            if tool_call.tool_name == "task" and result_metadata.get("background")
            else None,
        }.items()
        if str(value or "").strip()
    }
    return {
        "tool_name": str(tool_call.tool_name or ""),
        "call_id": str(tool_call.call_id or ""),
        "source": source,
        "mcp_server": mcp_server,
        "mcp_tool_name": mcp_tool_name,
        "arguments": dict(tool_call.arguments or {}),
        "policy": policy,
        "capability_contract": {
            "supports_async_submit": bool(capability.get("supports_async_submit")),
            "supports_resume": bool(capability.get("supports_resume")),
            "interrupt_behavior": str(capability.get("interrupt_behavior") or ""),
            "result_budget_tokens": result_budget_tokens,
        },
        "external_refs": external_refs,
        "result_flags": {
            "accepted_async": bool(result_metadata.get("accepted_async")),
            "human_review_required": bool(result_metadata.get("human_review_required")),
            "should_end_turn": bool(result_metadata.get("should_end_turn")),
            "sandbox_executed": bool(result_metadata.get("sandbox_executed")),
        },
        "result_metadata": result_metadata,
        "output_preview": output_preview,
        "error_preview": error_preview,
        **dict(extra or {}),
    }


def record_tool_runtime(
    executor: AgentToolExecutor,
    *,
    tool_call: ToolCall,
    context: ToolContext,
    status: str,
    phase: str,
    source: str,
    result: ToolResult | None = None,
    mcp_server: str = "",
    mcp_tool_name: str = "",
    extra: dict[str, Any] | None = None,
) -> None:
    try:
        TaskRuntimeStore.record_event(
            runtime_id=task_runtime_id_for_tool_call(
                executor.agent.session_id,
                tool_call.call_id or tool_call.tool_name,
            ),
            runtime_kind="agent_tool",
            status=status,
            phase=phase,
            source=source,
            session_id=str(getattr(executor.agent, "session_id", "") or ""),
            title=str(tool_call.tool_name or ""),
            external_id=str(tool_call.call_id or ""),
            tool_name=str(tool_call.tool_name or ""),
            metadata=executor._tool_runtime_metadata(
                tool_call=tool_call,
                result=result,
                source=source,
                mcp_server=mcp_server,
                mcp_tool_name=mcp_tool_name,
                extra=extra,
            ),
            workdir=executor._task_runtime_workdir(context),
        )
        if (
            tool_call.tool_name == "task"
            and status == "waiting_external"
            and result
            and result.metadata.get("background")
        ):
            from ...tools.builtin.task import track_background_completion

            track_background_completion(
                str(result.metadata["task_id"]),
                context.session_id,
                executor._task_runtime_workdir(context),
            )
    except Exception:
        pass


async def emit_realtime_tool_progress(
    executor: AgentToolExecutor,
    *,
    tool_call: ToolCall,
    status: str,
) -> None:
    # 流式模式本身已由 websocket 主循环逐步发送，避免重复推送。
    if bool(getattr(executor.agent, "_frontend_stream", True)):
        return

    emitter = getattr(executor.agent, "_agent_event_emitter", None)
    if not callable(emitter):
        return

    payload = {
        "kind": "tool_progress",
        "status": str(status or "").strip().lower(),
        "session_id": str(getattr(executor.agent, "session_id", "") or ""),
        "tool_name": str(getattr(tool_call, "tool_name", "") or ""),
        "tool_args": dict(getattr(tool_call, "arguments", {}) or {}),
        "call_id": str(getattr(tool_call, "call_id", "") or ""),
        "tool_call": executor._serialize_frontend_tool_call(tool_call),
    }

    try:
        result = emitter(payload)
        if hasattr(result, "__await__"):
            await result
    except Exception:
        pass


def tool_progress_min_interval_seconds(executor: AgentToolExecutor) -> float:
    try:
        raw = float(os.environ.get("TCODE_TOOL_PROGRESS_MIN_INTERVAL_SECONDS", "0.75"))
    except Exception:
        raw = 0.75
    return max(0.0, min(raw, 10.0))


async def report_tool_runtime_progress(
    executor: AgentToolExecutor,
    tool_call: ToolCall,
    value: Any,
) -> None:
    """Project a tool's semantic progress into the existing public event stream."""

    event = coerce_tool_progress_event(value)
    if event is None:
        return

    now = asyncio.get_running_loop().time()
    setattr(tool_call, "_last_progress_monotonic", now)
    signature = (
        event.message,
        event.current,
        event.total,
        event.unit,
        event.status,
    )
    if signature == getattr(tool_call, "_last_progress_signature", None):
        return

    last_emitted = float(getattr(tool_call, "_last_progress_emitted_at", 0.0) or 0.0)
    min_interval = executor._tool_progress_min_interval_seconds()
    terminal_progress = (
        event.current is not None and event.total is not None and event.current >= event.total
    ) or event.status in {"completed", "failed", "error", "cancelled", "canceled"}
    if last_emitted and now - last_emitted < min_interval and not terminal_progress:
        return
    setattr(tool_call, "_last_progress_signature", signature)
    setattr(tool_call, "_last_progress_emitted_at", now)

    emitter = getattr(executor.agent, "_agent_event_emitter", None)
    if not callable(emitter):
        return

    payload = {
        "kind": "tool_runtime_progress",
        "phase": "tool_progress",
        "status": event.status or "running",
        "session_id": str(getattr(executor.agent, "session_id", "") or ""),
        "agent_name": str(getattr(getattr(executor.agent, "agent_info", None), "name", "") or ""),
        "tool_name": str(getattr(tool_call, "tool_name", "") or ""),
        "call_id": str(getattr(tool_call, "call_id", "") or ""),
        "message": event.message,
        **event.to_dict(),
    }
    try:
        emitted = emitter(payload)
        if hasattr(emitted, "__await__"):
            await emitted
    except Exception:
        pass
