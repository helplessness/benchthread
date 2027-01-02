"""工具执行器。

这层负责把一次 ToolCall 落到真正的执行路径上，
包含权限、上下文组装、内建工具与 MCP 工具桥接，
以及工具执行结果的自动结构化记忆采集。
"""

from __future__ import annotations

import asyncio
import json  # noqa: F401 - historical module export
import os
import re
from dataclasses import dataclass
from typing import Any, Optional

from ..mcp.agent_integration import MCPTool  # noqa: F401
from ..mcp.manager_auto import MCPManager  # noqa: F401
from ..runtime.sandbox import load_sandbox_config
from ..runtime.task_runtime import task_runtime_status_for_tool_result  # noqa: F401
from ..runtime.tool_arguments import validate_tool_arguments
from ..runtime.tool_pipeline import ToolExecutionPipeline, ToolPipelineStage, advance_tool_pipeline_stage
from ..tools.base import ToolContext
from ..tools.capabilities import get_tool_capability
from ..tools.registry import ToolRegistry
from ..types import ToolCall, ToolResult, ToolState  # noqa: F401
from .events import research_tools
from .policy import ToolPolicyDecision, ToolPolicyEngine
from .tools import admission, approval, dispatch, finalization, interrupt, mcp, results, runtime, sandbox
from .tools import context as tool_context
from .tools.admission import NATIVE_SANDBOX_TOOLS as _TOOLS_WITH_NATIVE_SANDBOX_HANDLING

# 保留原模块的导入路径，供已有适配器和插件使用。
from ..runtime import RuntimeArtifactManager  # noqa: F401
from ..runtime.desktop_permissions import ApprovalReview  # noqa: F401
from ..runtime.output_budget import bound_text, project_tool_output  # noqa: F401
from ..runtime.task_runtime import TaskRuntimeStore, compact_runtime_text, task_runtime_id_for_tool_call  # noqa: F401
from ..runtime.tool_progress import coerce_tool_progress_event  # noqa: F401
from .events.research_tools import _RESEARCH_DOCUMENT_METADATA_TOOLS, _RESEARCH_READ_ONLY_ARTIFACT_TOOLS  # noqa: F401
from .tools.delegation import (  # noqa: F401
    _PLUGIN_DELEGATED_FORBIDDEN_KEY_PARTS,
    _PLUGIN_DELEGATED_METADATA_KEYS,
    _plugin_delegated_error,
    _plugin_delegated_metadata,
    _plugin_delegated_value,
)
from .tools.resources import merge_resource_context_patch as _merge_resource_context_patch  # noqa: F401
from .tools.resources import merge_resource_items as _merge_resource_items  # noqa: F401
from .tools.results import _compact_metadata, _dict_value, _text_value, _truthy  # noqa: F401


def public_tool_error(tool_name: str, error: str, metadata: Any = None) -> str:
    """Convert internal diagnostics into a stable, user-facing error."""

    details = dict(metadata or {}) if isinstance(metadata, dict) else {}
    if user_error := str(details.get("user_error") or "").strip():
        return user_error[:2000]
    raw = str(error or "").strip()
    lowered = raw.lower()
    if "repository not found" in lowered or (
        "github" in lowered and "http 404" in lowered
    ):
        return "找不到远程代码仓库。请检查仓库地址是否正确，以及当前账号是否有访问权限。"
    if "remote branch" in lowered or "couldn't find remote ref" in lowered:
        return "远程仓库中不存在指定的分支或标签，请检查地址中的版本信息。"
    if "permission denied" in lowered or "access denied" in lowered:
        return "工具没有完成操作所需的权限，请检查文件、账号或执行权限。"
    if "timed out" in lowered or "timeout" in lowered:
        return "工具执行超时。请稍后重试，或缩小本次操作范围。"
    if "connection refused" in lowered or "could not resolve host" in lowered:
        return "无法连接到目标服务。请检查网络、服务地址或服务状态。"
    internal = (
        "traceback (most recent call last)" in lowered
        or "cloning into '" in lowered
        or bool(re.search(r"/(?:private/)?var/folders/|/tmp/", raw))
    )
    if internal:
        label = str(tool_name or "工具").strip() or "工具"
        return f"{label} 执行失败。详细诊断已记录在本次任务日志中，请检查输入或运行环境后重试。"
    return raw[:2000]


@dataclass(frozen=True)
class ToolInterruptResult:
    """Result of a tool-specific interruption request."""

    outcome: str
    confirmed_stopped: bool = False
    side_effect_state: str = "possible"
    detail: str = ""


def _inner_timeout_message(exc: BaseException) -> str:
    return dispatch.inner_timeout_message(exc)


def _auto_memory_enabled() -> bool:
    from ..memory.scoped import auto_memory_enabled
    return auto_memory_enabled()


class AgentToolExecutor:
    """给 Agent 提供一个更清晰的工具执行边界。"""

    def __init__(self, agent: Any):
        """绑定 Agent 与唯一生产工具管线。

        参数:
            agent: 提供上下文、权限、Hook 和工具注册表的 Agent。
        """

        self.agent = agent
        self._pipeline = ToolExecutionPipeline(agent)
        self._active_calls: dict[str, asyncio.Task[ToolResult]] = {}

    def _builtin_tool_timeout_seconds(self, tool_name: str) -> float:
        """Return a hard wall-clock limit for one builtin tool call.

        Subagent tools get a larger budget because they emit their own progress
        events, while ordinary builtins should fail before the websocket's idle
        watchdog turns the whole turn into an opaque stream-stalled error.
        A value <= 0 disables the hard limit.
        """

        normalized = str(tool_name or "").strip().lower()
        if normalized == "question" and callable(getattr(self.agent, "_question_handler", None)):
            # The interaction transport owns its timeout and cancellation.
            return 0.0
        if normalized in {"task", "assign_task"}:
            env_name = "TCODE_SUBAGENT_TOOL_TIMEOUT_SECONDS"
            default = 1800.0
        elif normalized == "workflow_run":
            # One call may execute several model-driven stages. Keep its
            # bounded budget separate from short ordinary builtin calls.
            env_name = "TCODE_WORKFLOW_TOOL_TIMEOUT_SECONDS"
            default = 1800.0
        elif normalized == "paper_library_ingest_pdf":
            env_name = "TCODE_PAPER_LIBRARY_INGEST_TIMEOUT_SECONDS"
            default = 3600.0
        elif normalized == "read":
            env_name = "TCODE_READ_TIMEOUT_SECONDS"
            default = 30.0
        elif normalized in {
            "computer", "computer_discover", "computer_observe",
            "computer_element_action", "computer_pointer_action",
            "computer_input_action", "computer_control",
            "computer_type_text", "computer_press_key", "computer_scroll",
        }:
            # Broker approvals expire at ten minutes and own cancellation.
            # Keep the outer tool wall-clock beyond the broker/client deadline
            # so normal expiry can return a terminal response instead of
            # abandoning a still-live Host approval.
            env_name = "TCODE_COMPUTER_TOOL_TIMEOUT_SECONDS"
            # Discovery may now perform two bounded listing calls before the
            # first authorized observation. Its approval has its own deadline.
            default = {"computer_observe": 1810.0, "computer_discover": 710.0}.get(normalized, 660.0)
        else:
            env_name = "TCODE_BUILTIN_TOOL_TIMEOUT_SECONDS"
            default = 540.0
        try:
            raw = float(os.environ.get(env_name, str(default)))
        except Exception:
            raw = default
        if raw <= 0:
            return 0.0
        return max(1.0, min(raw, 24 * 3600.0))

    @staticmethod
    def _serialize_frontend_tool_call(tool_call: ToolCall) -> dict[str, Any]:
        state_obj = getattr(tool_call, "state", None)
        state = getattr(state_obj, "value", state_obj)
        return {
            "tool_name": str(getattr(tool_call, "tool_name", "") or ""),
            "arguments": dict(getattr(tool_call, "arguments", {}) or {}),
            "call_id": str(getattr(tool_call, "call_id", "") or ""),
            "state": str(state or "").strip().lower(),
            "output": getattr(tool_call, "output", None),
            "error": getattr(tool_call, "error", None),
            "metadata": dict(getattr(tool_call, "metadata", {}) or {}),
        }

    @staticmethod
    def _policy_metadata(decision: ToolPolicyDecision) -> dict[str, Any]:
        metadata = {
            "action": decision.action,
            "source": decision.source,
        }
        if decision.reason:
            metadata["reason"] = decision.reason
        for key in (
            "capability",
            "execution_profile",
            "sandbox_mode",
            "sandbox_policy_blocked",
            "goal_review_id",
        ):
            if key in decision.metadata:
                metadata[key] = decision.metadata[key]
        return metadata

    def _set_tool_policy_metadata(
        self,
        tool_call: ToolCall,
        decision: ToolPolicyDecision,
    ) -> dict[str, Any]:
        policy_metadata = self._policy_metadata(decision)
        metadata = dict(getattr(tool_call, "metadata", {}) or {})
        metadata["policy"] = policy_metadata
        tool_call.metadata = metadata
        return policy_metadata

    def _task_runtime_workdir(self, context: ToolContext | None = None) -> str:
        extra = getattr(context, "extra", None) if context is not None else None
        return str(
            (extra or {}).get("control_workdir", "")
            or (extra or {}).get("workdir", "")
            if isinstance(extra, dict)
            else ""
        ).strip() or str(getattr(self.agent, "workdir", "") or "").strip()

    def _research_trace_payload(self, context: ToolContext) -> dict[str, str]:
        return research_tools.research_trace_payload(self, context)

    def _append_research_tool_event(
        self,
        *,
        tool_call: ToolCall,
        context: ToolContext,
        event_type: str,
        source: str,
        result: ToolResult | None = None,
        mcp_server: str = "",
        mcp_tool_name: str = "",
    ) -> None:
        return research_tools.append_research_tool_event(
            self,
            tool_call=tool_call,
            context=context,
            event_type=event_type,
            source=source,
            result=result,
            mcp_server=mcp_server,
            mcp_tool_name=mcp_tool_name,
        )

    def _append_research_artifact_events(
        self,
        *,
        tool_call: ToolCall,
        context: ToolContext,
        result: ToolResult,
    ) -> None:
        return research_tools.append_research_artifact_events(
            self, tool_call=tool_call, context=context, result=result
        )

    def _append_research_file_events(
        self,
        *,
        tool_call: ToolCall,
        context: ToolContext,
        result: ToolResult,
    ) -> None:
        return research_tools.append_research_file_events(
            self, tool_call=tool_call, context=context, result=result
        )

    def _append_research_subagent_events(
        self,
        *,
        tool_call: ToolCall,
        context: ToolContext,
        result: ToolResult,
    ) -> None:
        return research_tools.append_research_subagent_events(
            self, tool_call=tool_call, context=context, result=result
        )

    def _tool_runtime_metadata(
        self,
        *,
        tool_call: ToolCall,
        result: ToolResult | None = None,
        source: str = "",
        mcp_server: str = "",
        mcp_tool_name: str = "",
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return runtime.tool_runtime_metadata(
            self,
            tool_call=tool_call,
            result=result,
            source=source,
            mcp_server=mcp_server,
            mcp_tool_name=mcp_tool_name,
            extra=extra,
        )

    def _record_tool_runtime(
        self,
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
        return runtime.record_tool_runtime(
            self,
            tool_call=tool_call,
            context=context,
            status=status,
            phase=phase,
            source=source,
            result=result,
            mcp_server=mcp_server,
            mcp_tool_name=mcp_tool_name,
            extra=extra,
        )

    @staticmethod
    def _mark_approved_tool_started(tool_call: ToolCall, context: ToolContext) -> None:
        if review_id := (tool_call.metadata.get('policy') or {}).get('goal_review_id'):
            from ..server.goal_tool_review import mark_review_started
            try:
                mark_review_started(review_id, context)
            except Exception:
                import logging
                logging.getLogger(__name__).exception('Failed to record approved tool start')

    async def _emit_realtime_tool_progress(
        self,
        *,
        tool_call: ToolCall,
        status: str,
    ) -> None:
        # 流式模式本身已由 websocket 主循环逐步发送，避免重复推送。
        return await runtime.emit_realtime_tool_progress(self, tool_call=tool_call, status=status)

    def _tool_progress_min_interval_seconds(self) -> float:
        return runtime.tool_progress_min_interval_seconds(self)

    async def _report_tool_runtime_progress(
        self,
        tool_call: ToolCall,
        value: Any,
    ) -> None:
        """Project a tool's semantic progress into the existing public event stream."""
        return await runtime.report_tool_runtime_progress(self, tool_call, value)

    async def _read_image(self, reader, **kwargs):
        """Record the separate, tool-free recognition call and its usage."""
        from ..session.usage import normalize_usage
        from ..types import Usage

        response = await self.agent._prompt_builder._provider_chat(_desktop_provider=reader, **kwargs)
        if response.usage:
            self.agent.total_usage = self.agent.total_usage + Usage(**normalize_usage(response.usage))
        return response

    def _computer_read_allowed(self, context: ToolContext, arguments: dict) -> bool:
        """Compound desktop steps cannot turn a denied or ask-only read into an implicit one."""
        name = "computer_observe"
        tool = ToolRegistry.get(name)
        if (not tool or not tool.available_to_agent(context.agent)
                or not self.agent._is_tool_enabled_for_agent(name)):
            return False
        decision = ToolPolicyEngine.evaluate(
            tool_name=name, context=context, tool_arguments=arguments, resolved_tool=tool,
            execution_profile=getattr(self.agent, "_execution_profile", None),
            permission_action=self.agent._resolve_permission_action(name),
            native_sandbox_tools=set(_TOOLS_WITH_NATIVE_SANDBOX_HANDLING),
        )
        return decision.action == "allow"

    def _build_tool_context(self, tool_call: ToolCall) -> ToolContext:
        # 这里统一拼上下文，避免内建工具和 MCP 工具各自塞一遍运行时字段。
        return tool_context.build(self, tool_call)

    def _sandbox_config_snapshot(self) -> dict[str, str]:
        try:
            cfg = load_sandbox_config()
        except Exception:
            return {}
        return {
            "backend": str(cfg.backend or ""),
            "docker_runtime": str(cfg.docker_runtime or ""),
            "image": str(cfg.image or ""),
            "runner_url": str(cfg.runner_url or ""),
            "network": str(cfg.network or ""),
            "container_workspace": str(cfg.container_workspace or ""),
            "profile": str(cfg.profile_name or ""),
        }

    def _attach_execution_environment(
        self,
        tool_call: ToolCall,
        metadata: dict[str, Any],
    ) -> dict[str, Any]:
        return results.attach_execution_environment(self, tool_call, metadata)

    async def _finalize_tool_result(
        self,
        tool_call: ToolCall,
        result: ToolResult,
    ) -> ToolResult:
        return await results.finalize_tool_result(self, tool_call, result)

    async def _record_tool_execution(
        self,
        *,
        tool_call: ToolCall,
        result: ToolResult,
        context: ToolContext,
        source: str,
        mcp_server: str = "",
        mcp_tool_name: str = "",
    ) -> ToolResult:
        return await results.record_tool_execution(
            self,
            tool_call=tool_call,
            result=result,
            context=context,
            source=source,
            mcp_server=mcp_server,
            mcp_tool_name=mcp_tool_name,
        )

    async def _finalize_and_record(
        self,
        *,
        tool_call: ToolCall,
        result: ToolResult,
        context: ToolContext,
        source: str,
        mcp_server: str = "",
        mcp_tool_name: str = "",
    ) -> ToolResult:
        return await finalization.finish(
            self,
            tool_call=tool_call,
            result=result,
            context=context,
            source=source,
            mcp_server=mcp_server,
            mcp_tool_name=mcp_tool_name,
        )

    async def _maybe_auto_memory(
        self,
        *,
        tool_call: ToolCall,
        result: ToolResult,
        context: ToolContext,
        source: str,
        mcp_server: str = "",
    ) -> None:
        await finalization.maybe_auto_memory(
            self, tool_call=tool_call, result=result, context=context, source=source, mcp_server=mcp_server,
        )

    async def record_synthetic_result(
        self,
        tool_call: ToolCall,
        result: ToolResult,
    ) -> ToolResult:
        # A rejected child call still owns a request/trace. In particular, it
        # must not finalize an inherited workflow_run trace from its parent.
        async def finalize_rejection(call: ToolCall) -> ToolResult:
            context = self._build_tool_context(call)
            advance_tool_pipeline_stage(ToolPipelineStage.CONTEXT_BUILT)
            return await self._finalize_and_record(
                tool_call=call,
                result=result,
                context=context,
                source="synthetic",
            )

        return await self._pipeline.execute(tool_call, finalize_rejection)

    async def _execute_in_sandbox(
        self,
        tool_call: ToolCall,
        context: ToolContext,
    ) -> Optional[ToolResult]:
        return await sandbox.execute(self, tool_call, context)

    @staticmethod
    def _extract_tool_command(tool_call: ToolCall) -> str:
        return sandbox.extract_command(tool_call)

    async def execute(self, tool_call: ToolCall) -> ToolResult:
        """通过唯一生产管线执行工具调用。

        参数:
            tool_call: 当前未经隐式参数写回的原始工具调用。

        返回:
            完成参数校验、安全策略、路由、工具体和最终化后的结果。
        """

        call_id = str(tool_call.call_id or "").strip()
        body_task = asyncio.create_task(
            self._pipeline.execute(tool_call, self._execute_pipeline)
        )
        if call_id:
            self._active_calls[call_id] = body_task
        try:
            return await interrupt.run_body(body_task)
        finally:
            if call_id and self._active_calls.get(call_id) is body_task:
                self._active_calls.pop(call_id, None)

    async def interrupt_tool_call(
        self,
        tool_call: ToolCall,
        *,
        reason: str,
    ) -> ToolInterruptResult:
        """Interrupt one active call through its declared capability contract.

        The executor owns cancellation of the tool body. Shell tools already
        implement ``CancelledError`` cleanup that terminates their subprocess
        or managed sandbox job, so the hook waits for that cleanup before it
        confirms the interruption to the Harness.
        """

        capability = get_tool_capability(str(tool_call.tool_name or ""))
        behavior = str(capability.interrupt_behavior or "best_effort")
        if behavior == "async_job":
            return ToolInterruptResult(
                outcome="not_supported",
                confirmed_stopped=False,
                side_effect_state="confirmed",
                detail="The external job remains owned by its durable runtime.",
            )
        if behavior != "cancel_process":
            return ToolInterruptResult(
                outcome="not_supported",
                detail=f"interrupt_behavior={behavior}",
            )

        call_id = str(tool_call.call_id or "").strip()
        active = self._active_calls.get(call_id)
        if active is None or active.done():
            return ToolInterruptResult(
                outcome="completed_before_interrupt",
                confirmed_stopped=True,
                side_effect_state="possible",
            )

        metadata = dict(getattr(tool_call, "metadata", {}) or {})
        metadata.update(
            {
                "interrupt_requested": True,
                "interrupt_reason": str(reason or "")[:500],
            }
        )
        tool_call.metadata = metadata
        if not active.cancelling():
            active.cancel()
        return await interrupt.wait_for_stop(active)

    async def _execute_pipeline(self, tool_call: ToolCall) -> ToolResult:
        """按单轨顺序执行工具的全部生产阶段。

        参数:
            tool_call: 当前工具调用，before hook 仍可按旧规则原地更新
            其参数。

        返回:
            Policy、Approval、Sandbox、Builtin 或 MCP 生成的最终结果。
        """
        phone = getattr(self.agent, "_phone_turn", None)
        if phone is not None:
            await phone.before_tool(tool_call)
        mcp_tool, mcp_admitted = await admission.resolve_mcp(self, tool_call)
        context = self._build_tool_context(tool_call)
        gui = getattr(getattr(self.agent, "_engine", None), "_gui_plan", None)
        if gui is not None:
            gui.bind(tool_call, context)
        advance_tool_pipeline_stage(ToolPipelineStage.CONTEXT_BUILT)

        argument_parse_error = dict(
            (getattr(tool_call, "metadata", {}) or {}).get("argument_parse_error") or {}
        )
        if argument_parse_error:
            return await admission.reject_parse_error(self, tool_call, context, argument_parse_error)

        advance_tool_pipeline_stage(ToolPipelineStage.BEFORE_HOOK_ENTERED)
        await self.agent._apply_plugin_before_tool_execute(tool_call)
        advance_tool_pipeline_stage(ToolPipelineStage.BEFORE_HOOK_COMPLETED)

        local_tool = (
            None if tool_call.tool_name.startswith("mcp_") else ToolRegistry.get(tool_call.tool_name)
        )
        report = getattr(self.agent, "_exclusive_report", None)
        if report is not None:
            # A hook or custom registration cannot widen a site suggestion
            # to another action after the local user inspected its arguments.
            from ..tools.builtin.write import WriteTool

            if (
                type(local_tool) is not WriteTool
                or tool_call.tool_name != "write"
                or tool_call.arguments != {"filePath": report[0], "content": report[1]}
            ):
                return ToolResult(title="write", output="", error="报告操作已改变，请重新确认。")
        validation = validate_tool_arguments(local_tool or mcp_tool, tool_call.arguments)
        if not validation.accepted:
            return await admission.reject_arguments(self, tool_call, context, validation)
        advance_tool_pipeline_stage(
            ToolPipelineStage.ARGUMENT_VALIDATION_PASSED,
            outcome="skipped" if validation.skipped else "accepted",
        )

        policy = await admission.evaluate(
            self,
            tool_call,
            context,
            local_tool=local_tool,
            mcp_tool=mcp_tool,
            mcp_admitted=mcp_admitted,
        )
        if isinstance(policy, ToolResult):
            return policy
        advance_tool_pipeline_stage(
            ToolPipelineStage.POLICY_EVALUATED,
            route=policy.action,
        )
        self._set_tool_policy_metadata(tool_call, policy)
        self._record_tool_runtime(
            tool_call=tool_call,
            context=context,
            status="submitted",
            phase="policy",
            source="policy",
            extra={"policy_action": policy.action, "policy_source": policy.source},
        )

        if tool_call.tool_name in getattr(self.agent, "_rate_limited_tools", set()):
            self.agent._emit_agent_hook(
                "tool.rate.limit",
                {
                    "agent": self.agent.agent_info.name,
                    "session_id": self.agent.session_id,
                    "tool": tool_call.tool_name,
                },
            )
        if policy.action == "deny":
            return await approval.deny(self, tool_call, context, policy)
        if policy.action == "ask":
            policy = await approval.request(self, tool_call, context, policy)
            if isinstance(policy, ToolResult):
                return policy

        if phone is not None:
            # The user can revoke or pause during a plugin hook or approval.
            await phone.before_tool(tool_call)
        return await dispatch.execute_approved(
            self,
            tool_call,
            context,
            policy=policy,
            local_tool=local_tool,
            mcp_tool=mcp_tool,
        )

    async def _execute_mcp_tool(
        self,
        *,
        tool_call: ToolCall,
        server_name: str,
        mcp_tool_name: str,
        description: str,
        input_schema: dict[str, Any],
        metadata: dict[str, Any],
        context: ToolContext,
    ) -> ToolResult:
        return await mcp.execute(
            self,
            tool_call=tool_call,
            server_name=server_name,
            mcp_tool_name=mcp_tool_name,
            description=description,
            input_schema=input_schema,
            metadata=metadata,
            context=context,
        )
