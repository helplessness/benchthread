"""Project tool, artifact, file and subagent activity into research events."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ...message_context import SESSION_ACTIVITY_READERS
from ...tools.base import ToolContext
from ...types import ToolCall, ToolResult

if TYPE_CHECKING:
    from ..tool_executor import AgentToolExecutor


# 这些工具只把既有文件路径作为导航信息；如果误判为新产物，一次读取会被
# 放大为多条研究事件，并无意义地重建 Topic、Activity 和 Episode 投影。
_RESEARCH_READ_ONLY_ARTIFACT_TOOLS = {
    *SESSION_ACTIVITY_READERS,
    "read",
    "inspect_file",
    "glob",
    "grep",
    "session_search",
    "result_item_read",
    "memory_read",
    "evidence_search",
    "evidence_graph",
    "paper_library_lookup_pdf",
    "paper_library_query",
    "paper_library_stats",
    "paper_library_count",
    "paper_library_get_record",
}

# 只有这些受信任文档工具可以把语义身份提升到研究日志；普通工具标题仍然
# 只是实现细节。
_RESEARCH_DOCUMENT_METADATA_TOOLS = {
    "paper_library_ingest_pdf",
    "paper_library_lookup_pdf",
    "paper_library_get_record",
}


def research_trace_payload(executor: AgentToolExecutor, context: ToolContext) -> dict[str, str]:
    extra = dict(context.extra or {}) if isinstance(context.extra, dict) else {}
    session = getattr(executor.agent, "_existing_session", None)
    turn_id = str(extra.get("turn_id") or getattr(executor.agent, "_active_research_turn_id", "") or "")
    trace_id = str(extra.get("trace_id") or getattr(executor.agent, "_active_research_trace_id", "") or "")
    if turn_id and not trace_id:
        try:
            from ...research import trace_id_for_turn

            trace_id = trace_id_for_turn(
                str(getattr(executor.agent, "session_id", "") or ""),
                turn_id,
            )
        except Exception:
            trace_id = ""
    session_metadata = dict(getattr(session, "metadata", {}) or {})
    return {
        "tenant_id": str(extra.get("tenant_id") or getattr(session, "tenant_id", "") or ""),
        "user_id": str(extra.get("user_id") or getattr(session, "user_id", "") or ""),
        "workspace_id": str(extra.get("workspace_id") or getattr(session, "workspace_id", "") or ""),
        "session_id": str(getattr(executor.agent, "session_id", "") or ""),
        "turn_id": turn_id,
        "trace_id": trace_id,
        "research_id": str(session_metadata.get("active_research_id") or ""),
        "candidate_id": str(session_metadata.get("active_candidate_id") or ""),
    }


def append_research_tool_event(
    executor: AgentToolExecutor,
    *,
    tool_call: ToolCall,
    context: ToolContext,
    event_type: str,
    source: str,
    result: ToolResult | None = None,
    mcp_server: str = "",
    mcp_tool_name: str = "",
) -> None:
    try:
        from ...research import ResearchEventInput, ResearchEventSink

        tool_name = str(getattr(tool_call, "tool_name", "") or "").strip().lower()
        if tool_name in SESSION_ACTIVITY_READERS:
            return
        trace = executor._research_trace_payload(context)
        result_metadata = dict(getattr(result, "metadata", {}) or {}) if result else {}
        selected_metadata = {
            key: result_metadata.get(key)
            for key in (
                "identifier",
                "job_id",
                "process_id",
                "run_id",
                "workflow_run_id",
                "accepted_async",
                "human_review_required",
                "output_path",
                "truncated",
                "execution_environment",
                "policy",
            )
            if result_metadata.get(key) not in (None, "", {}, [])
        }
        paper_title = ""
        if tool_name in _RESEARCH_DOCUMENT_METADATA_TOOLS:
            paper_title = str(
                result_metadata.get("paper_title")
                or result_metadata.get("document_title")
                or result_metadata.get("title")
                or ""
            ).strip()[:300]
            for key in ("doc_id", "doi", "pmid"):
                value = result_metadata.get(key)
                if value not in (None, "", {}, []):
                    selected_metadata[key] = value
            if paper_title:
                selected_metadata["title"] = paper_title
        state_obj = getattr(tool_call, "state", None)
        payload = {
            "tool_name": str(getattr(tool_call, "tool_name", "") or ""),
            "call_id": str(getattr(tool_call, "call_id", "") or ""),
            "state": str(getattr(state_obj, "value", state_obj) or ""),
            "source": source,
            "mcp_server": mcp_server,
            "mcp_tool_name": mcp_tool_name,
            "arguments": dict(getattr(tool_call, "arguments", {}) or {}),
            "start_time": getattr(tool_call, "start_time", None),
            "end_time": getattr(tool_call, "end_time", None),
            "research_id": trace.get("research_id", ""),
            "candidate_id": trace.get("candidate_id", ""),
        }
        if result is not None:
            payload.update(
                {
                    "title": str(getattr(result, "title", "") or ""),
                    "output_preview": str(getattr(result, "output", "") or ""),
                    "error_preview": str(
                        getattr(result, "error", "") or getattr(tool_call, "error", "") or ""
                    ),
                    "output_path": str(getattr(result, "output_path", "") or ""),
                    "metadata": selected_metadata,
                }
            )
            if paper_title:
                payload["paper_title"] = paper_title
        source_id = str(
            getattr(tool_call, "call_id", "")
            or f"{trace.get('turn_id', '')}:{getattr(tool_call, 'tool_name', '')}"
        )
        ResearchEventSink.append(
            ResearchEventInput(
                event_type=event_type,
                tenant_id=trace["tenant_id"],
                user_id=trace["user_id"],
                workspace_id=trace["workspace_id"],
                session_id=trace["session_id"],
                turn_id=trace["turn_id"],
                trace_id=trace["trace_id"],
                actor_type="tool",
                actor_id=(mcp_server or str(getattr(tool_call, "tool_name", "") or "")),
                source_kind="mcp_tool" if source == "mcp" else "tool_call",
                source_id=source_id,
                source_ref=(f"session:{trace['session_id']}/tool:{source_id}"),
                payload=payload,
                privacy_state="private",
                stable_state_version=event_type,
            ),
            workdir=executor._task_runtime_workdir(context) or None,
        )
    except Exception:
        pass


def append_research_artifact_events(
    executor: AgentToolExecutor,
    *,
    tool_call: ToolCall,
    context: ToolContext,
    result: ToolResult,
) -> None:
    try:
        from ...research import ResearchEventInput, ResearchEventSink
        from ...research.models import sha256_text

        tool_name = str(getattr(tool_call, "tool_name", "") or "").strip()
        if tool_name in _RESEARCH_READ_ONLY_ARTIFACT_TOOLS:
            return
        trace = executor._research_trace_payload(context)
        metadata = dict(getattr(result, "metadata", {}) or {})
        candidates: list[str] = []

        def add_paths(value: Any) -> None:
            if isinstance(value, str):
                text = value.strip()
                if text:
                    candidates.append(text)
            elif isinstance(value, dict):
                for item in value.values():
                    add_paths(item)
            elif isinstance(value, (list, tuple, set)):
                for item in value:
                    add_paths(item)

        add_paths(getattr(result, "output_path", ""))
        add_paths(metadata.get("output_path"))
        add_paths(metadata.get("artifact_paths"))
        add_paths(metadata.get("artifacts"))
        seen: set[str] = set()
        call_id = str(getattr(tool_call, "call_id", "") or "")
        for path in candidates:
            if path in seen or len(seen) >= 32:
                continue
            seen.add(path)
            ResearchEventSink.append(
                ResearchEventInput(
                    event_type="artifact.created",
                    tenant_id=trace["tenant_id"],
                    user_id=trace["user_id"],
                    workspace_id=trace["workspace_id"],
                    session_id=trace["session_id"],
                    turn_id=trace["turn_id"],
                    trace_id=trace["trace_id"],
                    actor_type="tool",
                    actor_id=tool_name,
                    source_kind="tool_artifact",
                    source_id=f"{call_id}:{sha256_text(path)}",
                    source_ref=path,
                    payload={
                        "path": path,
                        "tool_name": tool_name,
                        "call_id": call_id,
                    },
                    privacy_state="private",
                ),
                workdir=executor._task_runtime_workdir(context) or None,
            )
    except Exception:
        pass


def append_research_file_events(
    executor: AgentToolExecutor,
    *,
    tool_call: ToolCall,
    context: ToolContext,
    result: ToolResult,
) -> None:
    try:
        from ...research import ResearchEventInput, ResearchEventSink
        from ...research.models import sha256_text

        trace = executor._research_trace_payload(context)
        tool_name = str(getattr(tool_call, "tool_name", "") or "").strip()
        arguments = dict(getattr(tool_call, "arguments", {}) or {})
        metadata = dict(getattr(result, "metadata", {}) or {})
        call_id = str(getattr(tool_call, "call_id", "") or "")
        records: list[tuple[str, str, dict[str, Any]]] = []

        if tool_name in {"read", "write", "edit"}:
            path = str(
                arguments.get("path") or arguments.get("file_path") or arguments.get("file") or ""
            ).strip()
            if path:
                event_type = "file.read" if tool_name == "read" else "file.written"
                records.append(
                    (
                        event_type,
                        path,
                        {
                            "path": path,
                            "operation": tool_name,
                            "call_id": call_id,
                            "content_chars": len(str(arguments.get("content") or "")),
                        },
                    )
                )

        if tool_name == "import_resource":
            for item in list(metadata.get("imported_resources") or []):
                if not isinstance(item, dict):
                    continue
                path = str(
                    item.get("path") or item.get("container_path") or item.get("mount_target_path") or ""
                ).strip()
                if not path:
                    continue
                records.append(
                    (
                        "file.uploaded",
                        path,
                        {
                            "path": path,
                            "container_path": str(item.get("container_path") or ""),
                            "name": str(item.get("name") or ""),
                            "kind": str(item.get("kind") or ""),
                            "mounted": bool(item.get("mounted")),
                            "imported": bool(item.get("imported")),
                            "call_id": call_id,
                        },
                    )
                )

        seen: set[tuple[str, str]] = set()
        for event_type, path, payload in records[:32]:
            key = (event_type, path)
            if key in seen:
                continue
            seen.add(key)
            ResearchEventSink.append(
                ResearchEventInput(
                    event_type=event_type,
                    tenant_id=trace["tenant_id"],
                    user_id=trace["user_id"],
                    workspace_id=trace["workspace_id"],
                    session_id=trace["session_id"],
                    turn_id=trace["turn_id"],
                    trace_id=trace["trace_id"],
                    actor_type="tool",
                    actor_id=tool_name,
                    source_kind="file_tool",
                    source_id=f"{call_id}:{sha256_text(path)}",
                    source_ref=path,
                    payload=payload,
                    privacy_state="private",
                ),
                workdir=executor._task_runtime_workdir(context) or None,
            )
    except Exception:
        pass


def append_research_subagent_events(
    executor: AgentToolExecutor,
    *,
    tool_call: ToolCall,
    context: ToolContext,
    result: ToolResult,
) -> None:
    if str(getattr(tool_call, "tool_name", "") or "") not in {
        "task",
        "assign_task",
    }:
        return
    try:
        from ...research import ResearchEventInput, ResearchEventSink

        trace = executor._research_trace_payload(context)
        metadata = dict(getattr(result, "metadata", {}) or {})
        arguments = dict(getattr(tool_call, "arguments", {}) or {})
        default_agent = str(
            metadata.get("subagent")
            or metadata.get("worker_name")
            or arguments.get("worker_name")
            or arguments.get("subagent_type")
            or arguments.get("agent")
            or ""
        ).strip()
        default_task = str(
            arguments.get("task") or arguments.get("prompt") or arguments.get("description") or ""
        ).strip()
        default_handoff = (
            dict(metadata.get("subtask_handoff") or {})
            if isinstance(metadata.get("subtask_handoff"), dict)
            else {}
        )

        def work_items(value: Any) -> list[Any]:
            return list(value)[:64] if isinstance(value, (list, tuple)) else []

        candidates: list[dict[str, Any]] = []
        if str(metadata.get("session_id") or metadata.get("task_id") or "").strip():
            candidates.append(
                {
                    "session_id": str(metadata.get("session_id") or metadata.get("task_id") or ""),
                    "agent": default_agent,
                    "task_id": str(metadata.get("task_id") or getattr(tool_call, "call_id", "") or ""),
                    "task": default_task,
                    "status": str(
                        metadata.get("outcome_status")
                        or metadata.get("child_outcome_status")
                        or metadata.get("status")
                        or "completed"
                    ),
                    "handoff": default_handoff,
                    "completed_work": work_items(metadata.get("completed_subtask_work")),
                    "failed_work": work_items(metadata.get("failed_subtask_work")),
                }
            )
        for item in list(metadata.get("tasks") or []):
            if isinstance(item, dict):
                candidates.append(
                    {
                        "session_id": str(item.get("session_id") or ""),
                        "agent": str(item.get("agent") or item.get("worker_name") or default_agent or ""),
                        "task_id": str(
                            item.get("task_id") or item.get("id") or getattr(tool_call, "call_id", "") or ""
                        ),
                        "task": str(item.get("task") or item.get("prompt") or default_task or ""),
                        "status": str(
                            item.get("outcome_status")
                            or item.get("child_outcome_status")
                            or item.get("status")
                            or "completed"
                        ),
                        "handoff": (
                            dict(item.get("subtask_handoff") or {})
                            if isinstance(item.get("subtask_handoff"), dict)
                            else {}
                        ),
                        "completed_work": work_items(item.get("completed_subtask_work")),
                        "failed_work": work_items(item.get("failed_subtask_work")),
                    }
                )
        seen: set[tuple[str, str]] = set()
        for item in candidates[:64]:
            child_session_id = item["session_id"].strip()
            assignment_id = str(
                item.get("task_id") or getattr(tool_call, "call_id", "") or child_session_id
            ).strip()
            identity = (child_session_id, assignment_id)
            if not child_session_id or identity in seen:
                continue
            seen.add(identity)
            status = item["status"].strip().lower()
            has_error = bool(str(getattr(result, "error", "") or "").strip())
            if status == "partial":
                terminal_event_type = "agent.partial"
            elif status in {
                "awaiting_input",
                "waiting_for_user",
                "needs_parent_input",
                "needs_user_input",
            }:
                terminal_event_type = "agent.waiting"
            elif status in {"cancelled", "canceled"}:
                terminal_event_type = "agent.cancelled"
            elif has_error or status in {"failed", "error", "blocked"}:
                terminal_event_type = "agent.failed"
            else:
                terminal_event_type = "agent.completed"
            source_id = assignment_id or child_session_id
            handoff = dict(item.get("handoff") or {}) if isinstance(item.get("handoff"), dict) else {}
            base_payload = {
                "assignment_id": assignment_id,
                "task_id": assignment_id,
                "task": str(item.get("task") or "")[:1600],
                "subagent_session_id": child_session_id,
                "subagent_name": str(item.get("agent") or ""),
                "status": status,
                "parent_session_id": trace["session_id"],
                "parent_tool_call_id": str(getattr(tool_call, "call_id", "") or ""),
                "scheduler_mode": str(metadata.get("scheduler_mode") or ""),
                "result_summary": str(handoff.get("result_text") or metadata.get("result_summary") or "")[
                    :2000
                ],
                "completed_work": work_items(handoff.get("completed_work") or item.get("completed_work")),
                "failed_work": work_items(handoff.get("failed_work") or item.get("failed_work")),
                "review_verdict": str(handoff.get("review_verdict") or "")[:1200],
                "recovery_required": bool(
                    handoff.get("recovery_required") or metadata.get("recovery_required")
                ),
            }
            for event_type in ("agent.started", terminal_event_type):
                payload = dict(base_payload)
                if event_type != "agent.started":
                    payload["error_preview"] = str(getattr(result, "error", "") or "")[:1200]
                    payload["blocker"] = str(metadata.get("blocker") or "")[:1200]
                    payload["next_action"] = str(metadata.get("next_action") or "")[:1200]
                ResearchEventSink.append(
                    ResearchEventInput(
                        event_type=event_type,
                        tenant_id=trace["tenant_id"],
                        user_id=trace["user_id"],
                        workspace_id=trace["workspace_id"],
                        session_id=trace["session_id"],
                        turn_id=trace["turn_id"],
                        trace_id=trace["trace_id"],
                        actor_type="agent",
                        actor_id=str(item.get("agent") or "").strip() or "subagent",
                        source_kind="subagent",
                        source_id=source_id,
                        source_ref=(
                            f"session:{trace['session_id']}/assignment:{assignment_id}"
                            f"/subagent:{child_session_id}"
                        ),
                        payload=payload,
                        privacy_state="private",
                        stable_state_version=f"{event_type}:{status}",
                    ),
                    workdir=executor._task_runtime_workdir(context) or None,
                )
    except Exception:
        pass
