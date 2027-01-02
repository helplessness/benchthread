"""Project execution environments and persist tool receipts and resource changes."""

from __future__ import annotations

import asyncio
import os
from typing import TYPE_CHECKING, Any

from ...runtime import RuntimeArtifactManager
from ...runtime.output_budget import bound_text, project_tool_output
from ...runtime.tool_pipeline import ToolPipelineStage, advance_tool_pipeline_stage
from ...tools.base import ToolContext
from ...tools.capabilities import get_tool_capability
from ...types import ToolCall, ToolResult
from .resources import merge_resource_context_patch

if TYPE_CHECKING:
    from ..tool_executor import AgentToolExecutor


def _truthy(value: Any) -> bool:
    if value is True:
        return True
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _text_value(*values: Any) -> str:
    for value in values:
        text = str(value or "").strip()
        if text:
            return text
    return ""


def _dict_value(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {}


def _compact_metadata(value: dict[str, Any]) -> dict[str, Any]:
    compacted: dict[str, Any] = {}
    for key, item in dict(value or {}).items():
        if item is None:
            continue
        if isinstance(item, str) and not item.strip():
            continue
        compacted[key] = item
    return compacted


def attach_execution_environment(
    executor: AgentToolExecutor,
    tool_call: ToolCall,
    metadata: dict[str, Any],
) -> dict[str, Any]:
    metadata = dict(metadata or {})
    existing = _dict_value(metadata.get("execution_environment"))
    sandbox_meta = _dict_value(metadata.get("sandbox"))
    existing_location = str(existing.get("location") or "").strip().lower()
    if tool_call.tool_name == "browser" and metadata.get("desktop_browser") is True:
        metadata["execution_environment"] = {**existing, "tool_name": "browser"}
        return metadata
    if _truthy(metadata.get("execution_skipped")) or existing_location in {
        "not_executed",
        "blocked",
    }:
        metadata["execution_environment"] = _compact_metadata(
            {
                **existing,
                "location": "not_executed",
                "label": "Not executed",
                "sandboxed": False,
                "tool_name": str(tool_call.tool_name or ""),
            }
        )
        metadata["execution_skipped"] = True
        metadata.setdefault("sandbox_executed", False)
        return metadata
    sandbox_signal = (
        _truthy(existing.get("sandboxed"))
        or str(existing.get("location") or "").strip().lower() == "sandbox"
        or _truthy(metadata.get("sandbox"))
        or _truthy(metadata.get("sandbox_executed"))
        or _truthy(metadata.get("sandbox_worker"))
        or _truthy(sandbox_meta.get("enabled"))
        or _truthy(sandbox_meta.get("sandbox_worker"))
        or bool(
            _text_value(
                metadata.get("sandbox_job_id"),
                metadata.get("container_id"),
                metadata.get("container_name"),
                sandbox_meta.get("sandbox_job_id"),
                sandbox_meta.get("container_id"),
                sandbox_meta.get("container_name"),
            )
        )
    )

    if sandbox_signal:
        cfg = executor._sandbox_config_snapshot()
        env = {
            **existing,
            "location": "sandbox",
            "label": "Sandbox",
            "sandboxed": True,
            "tool_name": str(tool_call.tool_name or ""),
            "sandbox_tool": _text_value(
                existing.get("sandbox_tool"),
                metadata.get("sandbox_tool"),
                metadata.get("sandbox_tool_name"),
                metadata.get("runtime_tool"),
                "plugin_runtime" if metadata.get("plugin_tool_id") else "",
            ),
            "runner_url": _text_value(
                existing.get("runner_url"), metadata.get("sandbox_runner_url"), cfg.get("runner_url")
            ),
            "backend": _text_value(
                existing.get("backend"),
                metadata.get("sandbox_backend"),
                sandbox_meta.get("backend"),
                metadata.get("backend"),
                cfg.get("backend"),
            ),
            "runtime": _text_value(
                existing.get("runtime"),
                metadata.get("sandbox_runtime"),
                metadata.get("docker_runtime"),
                sandbox_meta.get("runtime"),
                cfg.get("docker_runtime"),
            ),
            "image": _text_value(
                existing.get("image"),
                metadata.get("sandbox_image"),
                sandbox_meta.get("image"),
                metadata.get("image"),
                cfg.get("image"),
            ),
            "network": _text_value(
                existing.get("network"),
                metadata.get("sandbox_network"),
                sandbox_meta.get("network"),
                metadata.get("network_policy"),
                metadata.get("network"),
                cfg.get("network"),
            ),
            "profile": _text_value(
                existing.get("profile"),
                metadata.get("sandbox_profile"),
                sandbox_meta.get("sandbox_profile"),
                metadata.get("profile"),
                cfg.get("profile"),
            ),
            "status": _text_value(
                existing.get("status"),
                metadata.get("sandbox_status"),
                metadata.get("status"),
                sandbox_meta.get("status"),
            ),
            "exit_code": _text_value(
                existing.get("exit_code"),
                metadata.get("exit_code"),
                metadata.get("returncode"),
                sandbox_meta.get("exit_code"),
            ),
            "sandbox_job_id": _text_value(
                existing.get("sandbox_job_id"),
                metadata.get("sandbox_job_id"),
                sandbox_meta.get("sandbox_job_id"),
            ),
            "container_id": _text_value(
                existing.get("container_id"), metadata.get("container_id"), sandbox_meta.get("container_id")
            ),
            "container_name": _text_value(
                existing.get("container_name"),
                metadata.get("container_name"),
                sandbox_meta.get("container_name"),
            ),
            "worker_input": _text_value(
                existing.get("worker_input"), metadata.get("worker_input"), sandbox_meta.get("input_path")
            ),
            "worker_output": _text_value(
                existing.get("worker_output"),
                metadata.get("worker_output"),
                sandbox_meta.get("output_path"),
            ),
        }
        metadata["execution_environment"] = _compact_metadata(env)
        metadata.setdefault("sandbox_executed", True)
        for field in ("sandbox_job_id", "container_id", "container_name"):
            value = metadata["execution_environment"].get(field)
            if value:
                metadata.setdefault(field, value)
        metadata.setdefault("sandbox_backend", metadata["execution_environment"].get("backend", ""))
        metadata.setdefault("sandbox_runtime", metadata["execution_environment"].get("runtime", ""))
        metadata.setdefault("sandbox_image", metadata["execution_environment"].get("image", ""))
        metadata.setdefault("sandbox_runner_url", metadata["execution_environment"].get("runner_url", ""))
        return metadata

    env = {
        **existing,
        "location": "host",
        "label": "Host",
        "sandboxed": False,
        "tool_name": str(tool_call.tool_name or ""),
        "process_id": str(os.getpid()),
        "workdir": str(getattr(executor.agent, "workdir", "") or ""),
    }
    metadata["execution_environment"] = _compact_metadata(env)
    metadata.setdefault("sandbox_executed", False)
    if "sandbox" not in metadata:
        metadata["sandbox"] = False
    return metadata


async def finalize_tool_result(
    executor: AgentToolExecutor,
    tool_call: ToolCall,
    result: ToolResult,
) -> ToolResult:
    advance_tool_pipeline_stage(ToolPipelineStage.AFTER_HOOK_ENTERED)
    final_result = await executor.agent._apply_plugin_after_tool_execute(
        tool_call,
        result,
    )
    advance_tool_pipeline_stage(ToolPipelineStage.AFTER_HOOK_COMPLETED)
    metadata = dict(final_result.metadata or {})

    try:
        global_limit = int(os.environ.get("TCODE_TOOL_RESULT_MAX_CHARS", "120000"))
    except Exception:
        global_limit = 120000
    global_limit = max(1000, min(global_limit, 2_000_000))
    capability = get_tool_capability(str(tool_call.tool_name or ""))
    capability_limit = max(0, int(capability.result_budget_tokens or 0)) * 4
    result_limit = min(global_limit, capability_limit) if capability_limit else global_limit
    # Preserve full observations before the pre-existing hard output cap.
    # Enforce snapshots only explicitly admitted tools. Shadow may inspect
    # unknown/new tools, but stores only aggregate metrics and never content.
    metadata.pop("context_source_id", None)
    metadata.pop("context_source_complete", None)
    metadata.pop("context_compression_shadow", None)
    from ...context.compression.contracts import Owner, Policy

    policy = Policy.from_env().restricted(
        (getattr(getattr(executor.agent, "_existing_session", None), "metadata", {}) or {}).get(
            "context_compression"
        ),
        (getattr(getattr(executor.agent, "agent_info", None), "options", {}) or {}).get(
            "context_compression"
        ),
    )
    compression_safe = (
        policy.admits(tool_call.tool_name)
        and metadata.get("compression_risk") not in {"high", "critical"}
        and not metadata.get("compression_disabled")
    )
    if policy.mode == "shadow" and compression_safe:
        from ...context.compression.service import shadow_measurement

        try:
            prompt_limit = int(os.environ.get("TCODE_LLM_TOOL_RESULT_MAX_CHARS", "40000"))
        except Exception:
            prompt_limit = 40000
        prompt_limit = max(1000, min(prompt_limit, 2_000_000))
        measured = await asyncio.to_thread(
            shadow_measurement,
            final_result.output,
            tool_call.tool_name,
            policy,
            prompt_limit,
        )
        if measured is not None:
            measured["source_complete"] = not final_result.truncated
            metadata["context_compression_shadow"] = measured

    if len(final_result.output) > result_limit and policy.mode == "enforce":
        from ...context.compression.store import CapsuleStore

        if compression_safe:
            try:
                session = executor.agent._existing_session
                owner = Owner(
                    *(str(getattr(session, k, "") or "") for k in ("tenant_id", "user_id", "workspace_id")),
                    executor.agent.session_id,
                )

                def capture():
                    return CapsuleStore(executor.agent.workdir, owner, policy).put(
                        final_result.output,
                        {
                            "tool_call_id": tool_call.call_id,
                            "tool": tool_call.tool_name,
                            "source_complete": not final_result.truncated,
                        },
                    )

                metadata["context_source_id"] = await asyncio.to_thread(capture)
                metadata["context_source_complete"] = not final_result.truncated
            except Exception as exc:
                metadata["context_capture_error"] = type(exc).__name__
    projected = project_tool_output(final_result.output, max_chars=result_limit)
    if projected.truncated:
        metadata.update(
            {
                "toolResultHardLimited": True,
                "toolResultOriginalChars": projected.original_chars,
                "toolResultShownChars": projected.shown_chars,
                "toolResultLimitChars": result_limit,
            }
        )
        final_result.output = projected.text
        final_result.truncated = True

    error_projection = bound_text(
        final_result.error or "",
        max_chars=min(16_000, result_limit),
        label="tool error truncated",
    )
    if error_projection.truncated:
        final_result.error = error_projection.text
        metadata.update(
            {
                "toolErrorHardLimited": True,
                "toolErrorOriginalChars": error_projection.original_chars,
            }
        )

    existing_tool_metadata = dict(getattr(tool_call, "metadata", {}) or {})
    # A tool may also use the name "policy" for a free-form status. Keep
    # the host decision available to the review and journal in that case.
    if not isinstance(metadata.get("policy"), dict):
        if isinstance(existing_tool_metadata.get("policy"), dict):
            metadata["policy"] = existing_tool_metadata["policy"]
        else:
            metadata.pop("policy", None)
    patch = metadata.get("resource_context_patch")
    if isinstance(patch, dict) and patch:
        merged_context = merge_resource_context_patch(
            dict(getattr(executor.agent, "_session_resource_context", {}) or {}),
            patch,
        )
        executor.agent._session_resource_context = merged_context
        metadata["resource_context"] = dict(merged_context)
    metadata = executor._attach_execution_environment(tool_call, metadata)
    if "argument_transport_envelope" in existing_tool_metadata:
        metadata["argument_transport_envelope"] = existing_tool_metadata["argument_transport_envelope"]
    if final_result.output_path:
        metadata.setdefault("output_path", str(final_result.output_path))
    if final_result.truncated:
        metadata["truncated"] = True
    final_result.metadata = metadata
    tool_call.output = final_result.output
    if final_result.error:
        tool_call.error = str(final_result.error)
    tool_call.metadata = dict(final_result.metadata or {})
    return final_result


async def record_tool_execution(
    executor: AgentToolExecutor,
    *,
    tool_call: ToolCall,
    result: ToolResult,
    context: ToolContext,
    source: str,
    mcp_server: str = "",
    mcp_tool_name: str = "",
) -> ToolResult:
    trace_context = {}
    if isinstance(context.extra, dict):
        trace_context = dict(context.extra.get("tool_trace_context") or {})
    try:
        paths = RuntimeArtifactManager.append_tool_execution_log(
            session_id=executor.agent.session_id,
            agent_name=executor.agent.agent_info.name,
            tool_name=tool_call.tool_name,
            call_id=tool_call.call_id,
            arguments=dict(tool_call.arguments or {}),
            result={
                "title": result.title,
                "output": result.output,
                "error": result.error,
                "output_path": result.output_path,
                "metadata": dict(result.metadata or {}),
            },
            state=getattr(tool_call.state, "value", tool_call.state) or "",
            source=source,
            workdir=getattr(executor.agent, "workdir", "") or None,
            workflow_run_id=str(trace_context.get("workflow_run_id") or "").strip(),
            workflow_stage_id=str(trace_context.get("workflow_stage_id") or "").strip(),
            parent_session_id=str(trace_context.get("parent_session_id") or "").strip(),
            subagent_session_id=str(trace_context.get("subagent_session_id") or "").strip(),
            workflow_template_key=str(trace_context.get("workflow_template_key") or "").strip(),
            workflow_owner_session_id=str(trace_context.get("workflow_owner_session_id") or "").strip(),
            worker_name=str(trace_context.get("worker_name") or "").strip(),
            mcp_server=mcp_server,
            mcp_tool_name=mcp_tool_name,
            turn_message_id=context.message_id,
            start_time=tool_call.start_time,
            end_time=tool_call.end_time,
        )
    except Exception:
        return result

    metadata = dict(result.metadata or {})
    metadata.setdefault("tool_execution_log_paths", paths)
    result.metadata = metadata
    tool_call.metadata = dict(tool_call.metadata or {})
    tool_call.metadata.setdefault("tool_execution_log_paths", paths)
    return result
