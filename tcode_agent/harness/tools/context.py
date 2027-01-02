"""Build the runtime context shared by builtin, MCP and plugin tools."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from ...tools.base import ToolContext
from ...types import ToolCall
from .delegation import plugin_invoker
from .resources import merge_resource_context_patch

if TYPE_CHECKING:
    from ..tool_executor import AgentToolExecutor


def _resources(agent: Any) -> dict[str, Any]:
    from ...runtime.async_resume import active_resume

    restore_resources = dict(
        ((active_resume.get() or {}).get("task_context") or {}).get("resource_context") or {}
    )
    return merge_resource_context_patch(
        dict(agent._session_resource_context or {}),
        {
            key: value
            for key, value in restore_resources.items()
            if key in {"uploaded_files", "external_mounts"}
        },
    )


def _configuration(config_snapshot: Any) -> dict[str, Any]:
    return {
        "config_snapshot_id": str(getattr(config_snapshot, "snapshot_id", "") or ""),
        "config_snapshot_workdir": str(getattr(config_snapshot, "workdir", "") or ""),
        "config_fingerprint": str(getattr(config_snapshot, "config_fingerprint", "") or ""),
        "config_policy_fingerprint": str(getattr(config_snapshot, "policy_fingerprint", "") or ""),
        "config_summary": dict(getattr(config_snapshot, "summary", {}) or {}),
        "command_policy": dict(getattr(config_snapshot, "command_policy", {}) or {}),
    }


def _routing(agent: Any) -> dict[str, Any]:
    return {
        "execution_profile": getattr(agent, "_execution_profile", None),
        "__tool_discovery_catalog__": getattr(agent, "_discoverable_tool_definitions", None),
        "__tool_discovery_activate__": getattr(agent, "_activate_discovered_tools", None),
        "__tool_discovery_status__": getattr(agent, "_tool_discovery_status", None),
        "selected_workflow_key": agent._selected_workflow_key(),
        "current_tool_ids": list(
            dict(getattr(agent, "_last_tool_routing", {}) or {}).get("selected_tools", [])
        ),
        "scheduler_mode": agent._scheduler_mode,
        "use_swarms": agent._use_swarms,
        "swarm_topology": agent._swarm_topology,
        "external_swarm_communication_mode": agent._external_swarm_communication_mode,
        "external_swarm_bus": agent._external_swarm_bus,
        "external_swarm_rounds": agent._external_swarm_rounds,
        "external_swarm_agent_timeout_seconds": agent._external_swarm_agent_timeout_seconds,
        "external_swarm_max_retries": agent._external_swarm_max_retries,
        "external_swarm_fallback_on_error": agent._external_swarm_fallback_on_error,
        "route_symphony_on_mcp_tool": agent._route_symphony_on_mcp_tool,
    }


def _permissions(
    agent: Any, invoke_plugin_tool: Callable[..., Awaitable[dict[str, Any]]]
) -> dict[str, Any]:
    return {
        "__permission_ask__": agent._ask_permission_from_context,
        "__exclusive_report__": getattr(agent, "_exclusive_report", None),
        "__goal_checkpoint__": getattr(agent, "_goal_checkpoint_callback", None),
        "__goal_question__": getattr(agent, "_goal_question_callback", None),
        "__goal_authorization_blocked__": getattr(agent, "_goal_authorization_blocked_callback", None),
        "__plugin_tool_invoke__": invoke_plugin_tool,
        "__permission_prompt__": getattr(agent, "_request_permission_decision", None),
        "__permission_remember__": getattr(agent, "_remember_permission_patterns", None),
        "__permission_resolve__": agent._resolve_permission_action,
        "__question_ask__": agent._ask_question_from_context,
        "paper_ingest_decision": getattr(agent, "_paper_ingest_decision", None),
        "__question_resolve__": agent._resolve_question_from_context,
        "__question_policy__": getattr(agent, "_question_policy", "ask"),
        "__set_plan_mode__": agent._set_plan_mode,
        "agent_permission": dict(agent.agent_info.permission or {}),
        "__agent_permission_layers__": getattr(agent.agent_info, "permission_layers", ()),
        "__agent_tool_scopes__": getattr(agent.agent_info, "tool_scopes", ()),
    }


def _task_settings(agent: Any) -> dict[str, Any]:
    return {
        "shared_memory_key": getattr(agent, "_shared_memory_key", ""),
        "shared_memory_source": getattr(agent, "_shared_memory_source", ""),
        "task_child_policy": getattr(agent, "_task_child_policy", "persistent"),
        "resident_generalist": bool(getattr(agent, "_resident_generalist", False)),
        "direct_execution_mode": bool(getattr(agent, "_direct_execution_mode", False)),
        "direct_execution_scope": str(getattr(agent, "_direct_execution_scope", "") or ""),
        "default_skill_enabled": bool(getattr(agent, "_default_skill_enabled", lambda: False)()),
        "default_skill_roots": [
            str(item) for item in getattr(agent, "_candidate_default_skill_roots", lambda: [])()
        ],
        "default_skill_patterns": list(getattr(agent, "_default_skill_patterns", lambda: [])()),
        "tool_trace_context": dict(getattr(agent, "_active_tool_trace_context", {}) or {}),
        "skill_routing_trace": dict(getattr(agent, "_skill_routing_trace", {}) or {}),
        "skill_composite_plan": dict(getattr(agent, "_skill_composite_plan", {}) or {}),
    }


async def _emit_agent_event(executor: AgentToolExecutor, tool_call: ToolCall, value: Any) -> None:
    payload = dict(value) if isinstance(value, dict) else {}
    if str(tool_call.tool_name or "") in {"task", "assign_task"}:
        child_session_id = str(payload.get("session_id") or "").strip()
        if child_session_id and child_session_id != str(getattr(executor.agent, "session_id", "") or ""):
            metadata = dict(getattr(tool_call, "metadata", {}) or {})
            metadata["child_session_id"] = child_session_id
            tool_call.metadata = metadata
    emitter = getattr(executor.agent, "_agent_event_emitter", None)
    if not callable(emitter):
        return
    emitted = emitter(value)
    if hasattr(emitted, "__await__"):
        await emitted


def memory_goal(messages: list, *, message_id: str = "") -> str | None:
    """Bind the real request at dispatch, applying the full transient-request policy first."""
    from ...memory.conventions import transient_request
    from ...message_context import latest_user_goal

    if message_id:
        # Older contexts only have the dispatch message ID and a shared, mutable history.
        for i in range(len(messages) - 1, -1, -1):
            if getattr(messages[i], "id", "") == message_id:
                messages = messages[:i + 1]
                break
    goal = latest_user_goal(messages)
    return None if transient_request(goal) else goal[:200]


def build(executor: AgentToolExecutor, tool_call: ToolCall) -> ToolContext:
    """Bind callbacks to this call only. All routes receive the same resource and permission scope."""
    loop = getattr(getattr(executor.agent, "_engine", None), "_computer_loop", None)
    read_guard = (
        loop.read_guard(tool_call) if loop and tool_call.tool_name == "computer_element_action" else None
    )
    browser = getattr(getattr(executor.agent, "_engine", None), "_browser_loop", None)
    shortcut = getattr(getattr(executor.agent, "_engine", None), "_browser_shortcut", None)

    async def read_browser(**kwargs):
        from ...browser.vision import read_screenshot

        return await read_screenshot(executor.agent, **kwargs)

    active_turn_id = str(getattr(executor.agent, "_active_research_turn_id", "") or "")
    active_trace_id = str(getattr(executor.agent, "_active_research_trace_id", "") or "")

    async def report_progress(value: Any) -> None:
        await executor._report_tool_runtime_progress(tool_call, value)

    async def emit_agent_event(value: Any) -> None:
        await _emit_agent_event(executor, tool_call, value)

    invoke_plugin_tool = plugin_invoker(executor, tool_call)
    session_metadata = dict(getattr(executor.agent._existing_session, "metadata", {}) or {})
    config_snapshot = getattr(executor.agent, "_config_snapshot", None)
    workspace_metadata = session_metadata.get("agent_workspace")
    workspace_metadata = dict(workspace_metadata) if isinstance(workspace_metadata, dict) else {}
    control_workdir = str(
        workspace_metadata.get("control_workdir")
        or session_metadata.get("control_workdir")
        or executor.agent.workdir
        or ""
    ).strip()
    from ...message_context import request_denied_tools

    denied_tools = sorted(
        set(session_metadata.get("request_denied_tools") or [])
        | set(request_denied_tools(executor.agent.messages))
    )
    effective_resources = _resources(executor.agent)
    vision = {}
    if tool_call.tool_name == "look_at":
        vision = {
            "__upload_hashes__": getattr(tool_call, "_upload_hashes", None),
            "__image_observations__": getattr(getattr(executor.agent, "_engine", None), "_image_observations", None),
            "__vision_chat__": executor._read_image,
        }
    context = ToolContext(
        session_id=executor.agent.session_id,
        message_id=executor.agent.messages[-1].id,
        agent=executor.agent.agent_info.name,
        abort=executor.agent._abort_event,
        call_id=tool_call.call_id,
        messages=executor.agent.messages,
        progress_callback=report_progress,
        desktop_permissions=executor.agent.desktop_permissions,
        extra={
            "computer_task_intent": getattr(executor.agent, "_computer_task_intent", None),
            "__computer_read_allowed__": executor._computer_read_allowed,
            "__computer_read_image__": executor._read_image,
            **vision,
            "__computer_turn_vision__": getattr(executor.agent, "_computer_turn_vision", None),
            "__computer_read_guard__": read_guard,
            "__browser_guard__": browser.guard(tool_call)
            if browser and tool_call.tool_name == "browser"
            else None,
            "__browser_program__": shortcut.ticket(tool_call)
            if shortcut and tool_call.tool_name == "task"
            else None,
            "__host_team_request__": getattr(tool_call, "_host_team_request", False) is True,
            "__memory_request__": getattr(tool_call, "_memory_request", None),
            "__browser_open_sent__": (lambda: browser.on_open_sent(tool_call))
            if browser and tool_call.tool_name == "browser"
            else None,
            "__browser_read_image__": read_browser if tool_call.tool_name == "browser" else None,
            "workdir": executor.agent.workdir,
            **_configuration(config_snapshot),
            "control_workdir": control_workdir,
            # Descendants share the side's private scope, not the main
            # workspace that owns its sandbox registration/configuration.
            "side_chat_workdir": str(
                session_metadata.get("side_chat_workdir")
                or (executor.agent.workdir if session_metadata.get("side_question") else "")
            ),
            "request_denied_tools": denied_tools,
            "agent_workspace": workspace_metadata,
            "provider": executor.agent.provider,
            "parent_session_id": str(getattr(executor.agent._existing_session, "parent_id", "") or ""),
            "tenant_id": str(getattr(executor.agent._existing_session, "tenant_id", "") or ""),
            "user_id": str(getattr(executor.agent._existing_session, "user_id", "") or ""),
            "workspace_id": str(getattr(executor.agent._existing_session, "workspace_id", "") or ""),
            "wiki_context": (
                dict(session_metadata.get("wiki_context") or {})
                if isinstance(session_metadata.get("wiki_context"), dict)
                else {}
            ),
            "turn_id": active_turn_id,
            "trace_id": active_trace_id,
            "request_id": str(getattr(executor.agent, "_active_client_request_id", "") or ""),
            "resource_context": effective_resources,
            "model_context_snapshot": dict(getattr(executor.agent, "_async_submission_context", {}) or {}),
            **_routing(executor.agent),
            "__agent_event_emit__": emit_agent_event,
            "__tool_progress_report__": report_progress,
            "__computer_stream_wait__": getattr(executor.agent, "_computer_stream_wait", None),
            **_permissions(executor.agent, invoke_plugin_tool),
            **_task_settings(executor.agent),
        },
    )
    # Keep this host-only snapshot out of plugin extras and persisted tool arguments.
    context._auto_memory_goal = memory_goal(context.messages)
    if tool_call.tool_name == "research_read":
        context.extra["exclusive_pack_ids"] = executor.agent._exclusive_pack_ids()
    return context
