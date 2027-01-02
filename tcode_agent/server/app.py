"""Application assembly, lifecycle hooks and compatibility exports.

Domain routers own their endpoints. Existing native adapters and Python callers
can still import entry points here; new code should import the owning module.
"""

if __name__ == "__main__":
    # Do not import the application when the module is an offline entry point.
    from .launcher import main
    raise SystemExit(main())

import asyncio as asyncio
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager
from ..maintenance import runtime as maintenance
import hashlib as hashlib
import json as json
import os as os
import sqlite3
import stat as stat
from dataclasses import (
    fields as fields,
    replace as replace,
)
from datetime import (
    datetime as datetime,
    timezone as timezone,
)
from pathlib import (
    Path as Path,
)

from ..browser import (
    browser_live_paths as browser_live_paths,
    read_browser_live_state as read_browser_live_state,
    safe_browser_session_id as safe_browser_session_id,
)
from ..guard.outcome_guard import (
    validate_outcome as validate_outcome,
)
from ..presentation import (
    normalize_content_blocks as normalize_content_blocks,
)
from ..protocol import (
    permission_request_event as permission_request_event,
    tool_using_event as tool_using_event,
    usage_status_event as usage_status_event,
)
from ..protocol.v2 import (
    RuntimeEventEmitter as RuntimeEventEmitter,
    runtime_message_from_legacy as runtime_message_from_legacy,
)
from ..protocol.v2.adapters import (
    TCodeWebSocketAdapter as TCodeWebSocketAdapter,
)
from ..session.store_sqlite import SessionSQLiteStore
from ..research import (
    ResearchDeadLetterReplayer as ResearchDeadLetterReplayer,
    ResearchEventStore as ResearchEventStore,
    ResearchPackIndexScheduler as ResearchPackIndexScheduler,
    load_research_settings as load_research_settings,
    normalize_research_chat_context as normalize_research_chat_context,
    selected_asset_ids as selected_asset_ids,
)
from ..runtime.agent_backend import (
    NormalizedMessage as NormalizedMessage,
    NormalizedRunInput as NormalizedRunInput,
    RunContext as RunContext,
)
from ..runtime.capacity import (
    CapacityRejected as CapacityRejected,
    ExecutionCapacityController as ExecutionCapacityController,
)
from ..runtime.evidence_ledger import (
    EvidenceLedger as EvidenceLedger,
)
from ..runtime.gateway import (
    agent_backend_registry as agent_backend_registry,
    guidance_mode_for_runtime as guidance_mode_for_runtime,
    run_coordinator as run_coordinator,
    runtime_registry as runtime_registry,
)
from ..runtime.guidance_store import (
    GuidanceSQLiteStore as GuidanceSQLiteStore,
)
from ..runtime.interaction_store import (
    InteractionConflictError as InteractionConflictError,
    InteractionNotFoundError as InteractionNotFoundError,
)
from ..runtime.model_policy import (
    ModelPolicyError as ModelPolicyError,
    native_model_ids as native_model_ids,
    resolve_runtime_model as resolve_runtime_model,
)
from ..runtime.run_coordinator import (
    RunConflictError as RunConflictError,
    RunUnavailableError as RunUnavailableError,
)
from ..runtime.sandbox import (
    get_sandbox_runtime as get_sandbox_runtime,
    load_sandbox_config as load_sandbox_config,
    sandbox_enabled as sandbox_enabled,
)
from ..runtime.telemetry import (
    TelemetryGateway as TelemetryGateway,
    redact_telemetry_text as redact_telemetry_text,
)
from ..scheduled_tasks import (
    get_scheduled_task_service as get_scheduled_task_service,
)
from ..session.events import (
    SessionEventStore as SessionEventStore,
)
from ..session.transcript import (
    without_legacy_native_agui_user_echoes as without_legacy_native_agui_user_echoes,
)
from ..task.outcome_contract import (
    OutcomeContract as OutcomeContract,
)
from ..task.outcome_revision import (
    OutcomeContractRevisionPlanner as OutcomeContractRevisionPlanner,
    invalidate_superseded_message_verifications as invalidate_superseded_message_verifications,
)
from ..workflow import (
    WorkflowStageState as WorkflowStageState,
)
from ..workflow.applicability import (
    assess_workflow_applicability as assess_workflow_applicability,
    workflow_original_request as workflow_original_request,
)
from . import (
    agui_api as agui_api,
    auth_api as auth_api,
    browser_live_api as browser_live_api,
    catalog_api as catalog_api,
    chat_control_api as chat_control_api,
    chat_socket as chat_socket,
    evidence_api as evidence_api,
    files_api as files_api,
    structure_api as structure_api,
    harness_api as harness_api,
    human_review_api as human_review_api,
    intelligent_ui_api as intelligent_ui_api,
    job_artifacts_api as job_artifacts_api,
    kanban_api as kanban_api,
    mcp_apps_api as mcp_apps_api,
    outcome_api as outcome_api,
    paper_library_api as paper_library_api,
    sandbox_api as sandbox_api,
    sessions_api as sessions_api,
    skills_api as skills_api,
    subagents_api as subagents_api,
    symphony_api as symphony_api,
    tracker_api as tracker_api,
    wiki_api as wiki_api,
    workflow_api as workflow_api,
    workspaces_api as workspaces_api,
)
from ._shared import (
    Agent as Agent,
    AgentMode as AgentMode,
    Any as Any,
    BuiltinAgents as BuiltinAgents,
    ConfigManager as ConfigManager,
    CurrentUserContext as CurrentUserContext,
    Dict as Dict,
    EmbeddingProvider as EmbeddingProvider,
    FaissVectorStore as FaissVectorStore,
    HTTPException as HTTPException,
    MCPManager as MCPManager,
    MemoryManager as MemoryManager,
    Message as Message,
    Optional as Optional,
    PluginCommandRegistry as PluginCommandRegistry,
    PluginManager as PluginManager,
    Request as Request,
    Response as Response,
    RuntimeArtifactManager as RuntimeArtifactManager,
    RuntimeTaskManager as RuntimeTaskManager,
    ServerState as ServerState,
    Session as Session,
    SessionArchiveManager as SessionArchiveManager,
    SessionManager as SessionManager,
    SharedTracker as SharedTracker,
    SkillManager as SkillManager,
    TaskRuntimeStore as TaskRuntimeStore,
    TaskStateGraphManager as TaskStateGraphManager,
    TeamCatalog as TeamCatalog,
    TeamChannel as TeamChannel,
    ToolContext as ToolContext,
    WorkerRegistry as WorkerRegistry,
    WorkflowCandidate as WorkflowCandidate,
    WorkflowRouteDecision as WorkflowRouteDecision,
    WorkflowRun as WorkflowRun,
    WorkflowRunManager as WorkflowRunManager,
    WorkflowStageTemplate as WorkflowStageTemplate,
    WorkflowTemplate as WorkflowTemplate,
    WorkflowTemplateRegistry as WorkflowTemplateRegistry,
    WorkflowVersionConflictError as WorkflowVersionConflictError,
    _active_workflow_run_for_session as _active_workflow_run_for_session,
    _append_message_to_session as _append_message_to_session,
    _store_background_message,
    _async_issue_auto_resume_loop as _async_issue_auto_resume_loop,
    _attempt_server_side_workflow_auto_route as _attempt_server_side_workflow_auto_route,
    _bind_guidance_v2_to_agent as _bind_guidance_v2_to_agent,
    _bootstrap_fixed_team_workers as _bootstrap_fixed_team_workers,
    _cancel_symphony_issues_for_session as _cancel_symphony_issues_for_session,
    _candidate_human_review_store_workdirs as _candidate_human_review_store_workdirs,
    _chat_runtime_status_async,
    _chat_runtime_status_payload as _chat_runtime_status_payload,
    _cleanup_disconnected_chat_session as _cleanup_disconnected_chat_session,
    _confirm_workflow_auto_route as _confirm_workflow_auto_route,
    _delegated_session_lock,
    _delete_child_sessions as _delete_child_sessions,
    _ensure_delegated_agent_session as _ensure_delegated_agent_session,
    _ensure_session_guidance_drain_v2 as _ensure_session_guidance_drain_v2,
    _frontend_outcome_validation_enabled as _frontend_outcome_validation_enabled,
    _get_or_create_subagent_runtime_agent as _get_or_create_subagent_runtime_agent,
    _guidance_owner_scope_from_session as _guidance_owner_scope_from_session,
    _guidance_store_workdir as _guidance_store_workdir,
    _human_review_config_path as _human_review_config_path,
    _inject_workflow_declined_direct_instruction as _inject_workflow_declined_direct_instruction,
    _inject_workflow_discovery_instruction as _inject_workflow_discovery_instruction,
    _load_aggregated_human_review_queue as _load_aggregated_human_review_queue,
    _load_human_review_config as _load_human_review_config,
    _merge_resource_context as _merge_resource_context,
    _migrate_session_guidance_v2 as _migrate_session_guidance_v2,
    _refine_workflow_route_with_model as _refine_workflow_route_with_model,
    _run_subagent_turn_background as _run_subagent_turn_background,
    _select_or_create_auto_workflow_run as _select_or_create_auto_workflow_run,
    _symphony_refresh_timeout_seconds as _symphony_refresh_timeout_seconds,
    _terminate_session_processes as _terminate_session_processes,
    _trigger_symphony_refresh as _trigger_symphony_refresh,
    _workflow_auto_route_needs_confirmation as _workflow_auto_route_needs_confirmation,
    _workflow_recommended_primary_agent as _workflow_recommended_primary_agent,
    app as app,
    auth_required as auth_required,
    authenticate as authenticate,
    base64 as base64,
    cancel_worker_task as cancel_worker_task,
    clone_provider as clone_provider,
    copy as copy,
    create_provider as create_provider,
    current_user_from_request as current_user_from_request,
    detect_workflow_route as detect_workflow_route,
    ensure_auth_store as ensure_auth_store,
    guard_approval_route as guard_approval_route,
    inspect_image_file as inspect_image_file,
    agent_requires_approval as agent_requires_approval,
    math as math,
    parse_workflow_markers as parse_workflow_markers,
    question_request_event as question_request_event,
    question_timeout_event as question_timeout_event,
    re as re,
    root as root,
    should_auto_route_workflow_follow_up as should_auto_route_workflow_follow_up,
    socket as socket,
    strip_workflow_markers as strip_workflow_markers,
    subprocess as subprocess,
    swarm_router as swarm_router,
    uuid as uuid,
    uvicorn as uvicorn,
    uvicorn_log_config as uvicorn_log_config,
    workdir_utils as workdir_utils,
    worker_task_active as worker_task_active,
    workflow_routing_cards as workflow_routing_cards,
)
from .config_files import (
    _agent_mcp_config_path as _agent_mcp_config_path,
)
from .workspace_scope import (
    _resolve_session_workdir as _resolve_session_workdir,
    _resolve_user_workdir_path as _resolve_user_workdir_path,
    _resolve_workflow_workdir as _resolve_workflow_workdir,
    _runtime_session_matches_context as _runtime_session_matches_context,
    _session_owner_kwargs as _session_owner_kwargs,
    _session_owner_kwargs_from_session as _session_owner_kwargs_from_session,
    _user_workdirs_root as _user_workdirs_root,
    _workdir_name_from_path as _workdir_name_from_path,
    _workspace_context_from_request as _workspace_context_from_request,
)
from .catalog_api import (
    _resolve_agent_catalog_workdir as _resolve_agent_catalog_workdir,
    get_team_catalog as get_team_catalog,
    list_agents as list_agents,
    mcp_tools as mcp_tools,
)
from .chat_setup import (
    _initialize_chat_turn_runtime as _initialize_chat_turn_runtime,
)
from .guidance_runtime import (
    guidance_runtime as guidance_runtime,
)
from .job_artifacts_api import (
    get_job_workspace as get_job_workspace,
)
from .kanban import (
    KanbanHiddenStore as KanbanHiddenStore,
)
from .linear_client import (
    _linear_list_projects as _linear_list_projects,
)
from .message_resources import (
    _build_message_resource_context as _build_message_resource_context,
)
from .outcome_api import (
    confirm_outcome_result as confirm_outcome_result,
)
from .plugin_warmup import (
    plugin_request_wait_seconds as plugin_request_wait_seconds,
    plugin_startup_wait_seconds as plugin_startup_wait_seconds,
    schedule_plugin_startup as schedule_plugin_startup,
    wait_for_plugin_startup as wait_for_plugin_startup,
    wait_for_plugin_warmup as wait_for_plugin_warmup,
)
from .session_lifecycle import (
    _SESSION_DELETE_ERRORS as _SESSION_DELETE_ERRORS,
    _SESSION_DELETE_PENDING as _SESSION_DELETE_PENDING,
    _SESSION_DELETE_TASKS as _SESSION_DELETE_TASKS,
    _delete_session_tree_background as _delete_session_tree_background,
    _schedule_session_delete as _schedule_session_delete,
)
from .session_presenter import (
    _serialize_frontend_tool_call as _serialize_frontend_tool_call,
)
from .sessions_api import (
    _serialize_session_summary as _serialize_session_summary,
    _sessions_with_runtime_usage_overlay as _sessions_with_runtime_usage_overlay,
    delete_session as delete_session,
    get_session as get_session,
    list_sessions as list_sessions,
)
from .subagents_api import (
    bootstrap_session as bootstrap_session,
)
from .wiki_shares import (
    WikiShareStore as WikiShareStore,
)
from .workflow_api import (
    _append_workflow_final_report_message_if_needed as _append_workflow_final_report_message_if_needed,
    _append_workflow_stage_narration_message_if_needed as _append_workflow_stage_narration_message_if_needed,
    _auto_continue_workflow_run_from_current_stage as _auto_continue_workflow_run_from_current_stage,
    _ensure_workflow_stage_agent_session as _ensure_workflow_stage_agent_session,
    _execute_workflow_stage as _execute_workflow_stage,
    _get_workflow_run_or_404 as _get_workflow_run_or_404,
    _recover_workflow_interrupted_stages as _recover_workflow_interrupted_stages,
    _reset_workflow_worker_session_messages as _reset_workflow_worker_session_messages,
    _schedule_workflow_auto_continue as _schedule_workflow_auto_continue,
    _send_workflow_assistant_message as _send_workflow_assistant_message,
    _send_workflow_main_tab_message as _send_workflow_main_tab_message,
    _start_workflow_auto_continue_background as _start_workflow_auto_continue_background,
    _upsert_workflow_parent_assistant_message as _upsert_workflow_parent_assistant_message,
    _upsert_workflow_stage_running_narration as _upsert_workflow_stage_running_narration,
    _workflow_auto_continue_on_create as _workflow_auto_continue_on_create,
    _workflow_completion_outcome_bundle as _workflow_completion_outcome_bundle,
    _workflow_completion_outcome_contract as _workflow_completion_outcome_contract,
    _workflow_reset_worker_context_enabled as _workflow_reset_worker_context_enabled,
    _workflow_run_ready_for_auto_continue as _workflow_run_ready_for_auto_continue,
    _workflow_session_owner_kwargs as _workflow_session_owner_kwargs,
    _workflow_stage_running_lease_heartbeat as _workflow_stage_running_lease_heartbeat,
    _workflow_status_message_id as _workflow_status_message_id,
    list_workflow_templates as list_workflow_templates,
    revalidate_workflow_completion as revalidate_workflow_completion,
)
from .workflow_dispatch import (
    discover_workflow as discover_workflow,
    prepare_workflow as prepare_workflow,
    resume_workflow_route as resume_workflow_route,
)
from .workspaces_api import (
    _WORKSPACE_PURGE_TASKS as _WORKSPACE_PURGE_TASKS,
    _purge_workspace_data as _purge_workspace_data,
    _quiesce_workspace_sessions as _quiesce_workspace_sessions,
    _record_targets_hidden_workspace as _record_targets_hidden_workspace,
    _resume_interrupted_workspace_purges as _resume_interrupted_workspace_purges,
    delete_workdir as delete_workdir,
    list_deleted_workdirs as list_deleted_workdirs,
    purge_workdir as purge_workdir,
)





from . import desktop_authorization, registration, server_discovery, external_identity
from .site_boundary import SiteGate

from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import request_validation_exception_handler


@app.exception_handler(RequestValidationError)
async def validation_error(request, exc):
    if getattr(request.state, "site_checked", False):
        from fastapi.responses import JSONResponse
        # Never echo a malformed request containing a password or access token.
        return JSONResponse({"detail": "请求格式无效"}, status_code=422)
    return await request_validation_exception_handler(request, exc)


app.add_middleware(SiteGate)
app.include_router(server_discovery.router)
app.include_router(registration.router)
app.include_router(external_identity.router)
app.include_router(desktop_authorization.router)
from . import inference_api, site_files, workbench
from .compute import api as site_compute, clients, mcp_api
app.include_router(inference_api.router)
app.include_router(site_files.router)
app.include_router(workbench.router)
app.include_router(site_compute.router)
app.include_router(clients.router)
app.include_router(mcp_api.router)
app.include_router(auth_api.router)
from . import feishu_api
app.include_router(feishu_api.router)


app.include_router(sandbox_api.router)




app.include_router(browser_live_api.router)


app.include_router(chat_socket.router)


app.include_router(chat_control_api.router)


app.include_router(outcome_api.router)


@app.get("/api/chat/status/{session_id}")
async def chat_status(session_id: str, request: Request):
    workspace_context = _workspace_context_from_request(request)
    persisted = await SessionManager.get(
        session_id,
        **_session_owner_kwargs(workspace_context),
    )
    runtime = ServerState.sessions.get(session_id)
    runtime_matches = isinstance(runtime, dict) and _runtime_session_matches_context(
        runtime, workspace_context
    )
    if persisted is None and not runtime_matches:
        raise HTTPException(404, "Session not found")
    def live_permissions():
        current = ServerState.sessions.get(session_id)
        if isinstance(current, dict) and _runtime_session_matches_context(current, workspace_context):
            from .desktop_permissions import live_permission_mode
            pending = ServerState.pending_permission_request(session_id)
            if ((pending or {}).get("arguments") or {}).get("cloud_suggestion"):
                from .cloud_turns import account_may_answer
                if not account_may_answer(getattr(request.state, "site_principal", None), session_id):
                    pending = None
            return {
                "permission_request": pending,
                "permission_review": ServerState.permission_reviews.get(session_id),
                "active_desktop_permission_mode": live_permission_mode(session_id),
            }
        return {"permission_request": None}
    if persisted is not None and maintenance.background_allowed():
        await _migrate_session_guidance_v2(persisted)
        guidance_scope = {
            "owner": _guidance_owner_scope_from_session(persisted),
            "workdir": _guidance_store_workdir(),
        }
        counts = await asyncio.to_thread(
            GuidanceSQLiteStore.pending_counts, session_id=session_id, **guidance_scope,
        )
        has_queued_work = counts.get("pending_queue_count", 0) or counts.get("pending_restart_turn_count", 0)
        # Polling an empty queue must not briefly mark an idle session busy.
        if has_queued_work and not ServerState.is_running(session_id):
            _ensure_session_guidance_drain_v2(session_id)
        elif not has_queued_work and counts.get("pending_steer_count", 0):
            reconciled = []
            historical_ended = set()
            if not ServerState.is_running(session_id):
                historical_ended = await asyncio.to_thread(
                    GuidanceSQLiteStore.historical_ended_turn_ids, session_id=session_id, **guidance_scope,
                )
            async with _delegated_session_lock(f"goal-control:{session_id}"):
                runtime_status = _chat_runtime_status_payload(session_id)
                if not runtime_status["chat_running"] and not runtime_status["guidance_worker_active"]:
                    # No await between the idle check and the write: queued turns and
                    # background continuations can also be admitted on this loop.
                    # pending_counts initialized the store; a busy writer retries on poll.
                    try:
                        reconciled = GuidanceSQLiteStore.reconcile_expired_claims(
                            idle_native_session_id=session_id, historical_ended_turn_ids=historical_ended,
                            **guidance_scope,
                        )
                    except sqlite3.OperationalError as exc:
                        if (getattr(exc, "sqlite_errorcode", 0) & 0xFF) not in (
                            sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED,
                        ):
                            raise
            if reconciled:
                counts = await asyncio.to_thread(
                    GuidanceSQLiteStore.pending_counts, session_id=session_id, **guidance_scope,
                )
        pending_total = int(counts.get("pending_steer_count", 0)) + int(
            counts.get("pending_queue_count", 0)
        )
        return {
            **(await _chat_runtime_status_async(session_id)),
            **live_permissions(),
            "pending_guidance_count": pending_total,
            "pending_guidance_interrupt": bool(counts.get("pending_steer_count", 0)),
            "guidance_worker_active": pending_total > 0,
            **counts,
        }
    return {**(await _chat_runtime_status_async(session_id)), **live_permissions()}


app.include_router(workspaces_api.router)


app.include_router(evidence_api.router)


app.include_router(kanban_api.router)


app.include_router(sessions_api.router)


app.include_router(subagents_api.router)


from ..session.events import SessionEventIntegrityError


@app.exception_handler(SessionEventIntegrityError)
async def session_quarantined(request, exc):
    from fastapi.responses import JSONResponse
    return JSONResponse(status_code=409, content={
        "reason_code": "session_recovery_required",
        "detail": "此会话需要离线核验，请联系部署管理员或使用本机维护入口。",
    })


@app.get("/api/health")
async def health_check():
    from .server_discovery import configured
    if configured():
        return {"status": "ok"}
    from .managed_job_protocol import web_bridge_status
    health = {"status": "ok", "sessions": len(ServerState.sessions), "maintenance": maintenance.status()}
    if bridge := web_bridge_status():
        health["bridge"] = bridge
    return health


app.include_router(catalog_api.router)
from .web_model_api import router as web_model_router
app.include_router(web_model_router)
from .plugin_async_targets_api import router as plugin_async_targets_router
app.include_router(plugin_async_targets_router)


app.include_router(skills_api.router)
from . import goal_api
app.include_router(goal_api.router)


app.include_router(symphony_api.router)


app.include_router(tracker_api.router)


@app.get("/api/symphony/projects")
async def list_symphony_projects(search: Optional[str] = None):
    projects = await _linear_list_projects(search=search)
    return {
        "count": len(projects),
        "projects": projects,
    }


app.include_router(files_api.router)
from .artifact_services_api import router as artifact_services_router
app.include_router(artifact_services_router)
app.include_router(structure_api.router)
app.include_router(agui_api.router)
app.include_router(harness_api.router)
app.include_router(mcp_apps_api.router)
app.include_router(intelligent_ui_api.router)
from .research_compare_api import router as research_compare_router
app.include_router(research_compare_router)

app.include_router(job_artifacts_api.workspace_router)
app.include_router(workflow_api.router)
app.include_router(job_artifacts_api.router)


app.include_router(wiki_api.router)
app.include_router(paper_library_api.router)

app.include_router(human_review_api.router)

from . import ontology_api
app.include_router(ontology_api.router)


async def _execute_scheduled_agent_task(task: dict[str, Any]) -> str | dict[str, Any]:
    """Run a confirmed scheduled instruction in its isolated persistent session."""

    from . import site_policy
    if site_policy.configured():
        if not site_policy.schedules_enabled() or not site_policy.authority(task["tenant_id"], task["user_id"]):
            raise RuntimeError("计划授权已失效")
        path = workdir_utils.verified_site_path(task["tenant_id"], task["user_id"], task["workspace_id"])
        if task.get("workdir") and str(path) != task["workdir"]:
            raise RuntimeError("请重新核实计划的工作区")
        task = {**task, "workdir": str(path)}
    elif task.get("notify_feishu"):
        from .feishu_schedules import workspace_path
        path = workspace_path(task["tenant_id"], task["user_id"], task["workspace_id"], task.get("workdir"))
        if not path.is_dir():
            raise RuntimeError("定时任务工作区不可用")
        task = {**task, "workdir": str(path)}
    instruction = str(task.get("instruction") or "").strip()
    compact_instruction = re.sub(r"[\s，,。.!！?？：:]", "", instruction)
    if re.search(r"(?:和我|跟我|向用户|给用户).*(?:打个?招呼|问候)", compact_instruction):
        return "你好！很高兴准时来和你打个招呼。"
    reminder_match = re.fullmatch(r"提醒用户[：:]?(.+)", instruction.strip())
    if reminder_match:
        return f"提醒：{reminder_match.group(1).strip()}"

    tenant_id = str(task.get("tenant_id") or workdir_utils.default_tenant_id())
    user_id = str(task.get("user_id") or "local-user")
    workspace_id = str(task.get("workspace_id") or "workspace-1")
    owner = {
        "tenant_id": tenant_id,
        "user_id": user_id,
        "workspace_id": workspace_id,
    }
    source_session_id = str(task.get("source_session_id") or "").strip()
    source_session = None
    if source_session_id:
        source_session = await SessionManager.get(source_session_id, **owner)

    execution_session_id = str(
        task.get("execution_session_id") or f"scheduled-{task.get('id')}"
    )
    workdir = str(
        task.get("workdir")
        or getattr(source_session, "workdir", "")
        or ServerState.get_workdir()
    ).strip()
    agent_name = str(task.get("agent_name") or "build").strip() or "build"
    if not BuiltinAgents.get(agent_name):
        agent_name = "build"

    persisted = await SessionManager.get(execution_session_id, **owner)
    if persisted is None:
        persisted = await SessionManager.create(
            session_id=execution_session_id,
            parent_id=source_session_id or "__scheduled_tasks__",
            title=f"定时任务 · {str(task.get('name') or '')[:100]}",
            agent_name=agent_name,
            workdir=workdir,
            **owner,
            metadata={
                "scheduled_task_id": str(task.get("id") or ""),
                "scheduled_task_session": True,
            },
        )

    runtime = ServerState.get_or_create_session(
        execution_session_id,
        agent_name,
        "supervisor",
        "standard",
        workdir=workdir,
    )
    runtime["tenant_id"] = tenant_id
    runtime["user_id"] = user_id
    runtime["workspace_id"] = workspace_id
    runtime["workdir"] = workdir
    agent = ServerState.get_or_create_agent(execution_session_id)
    agent._existing_session = persisted
    if not agent.messages and getattr(persisted, "messages", None):
        agent.messages = list(persisted.messages)

    conditional = task.get("notification_policy") in {"on_change", "on_error"}
    context_lines: list[str] = []
    if source_session is not None:
        for message in list(getattr(source_session, "messages", []) or [])[-12:]:
            # A previous scheduled result in the source chat is not current evidence.
            if conditional and str(getattr(message, "id", "")).startswith("scheduled-run-"):
                continue
            role = str(getattr(message, "role", "") or "")
            content = str(getattr(message, "content", "") or "").strip()
            if role in {"user", "assistant"} and content:
                context_lines.append(f"{role}: {content[:1800]}")
    source_context = "\n".join(context_lines)
    if len(source_context) > 12_000:
        source_context = source_context[-12_000:]

    prompt_parts = [
        "[已确认的定时任务到期执行]",
        f"任务名称：{task.get('name') or '定时任务'}",
        f"用户指令：{instruction}",
        "请现在执行该指令，并把最终可交付结果作为回复。不要创建、修改或删除任何定时任务。",
        "任务的时间条件已经满足；把指令中的“稍后”“一分钟后”“下周”等未来时态视为现在，不要再次等待或安排时间。",
        "如果操作需要新的交互式授权或关键信息仍然缺失，请明确说明无法执行的原因，不要猜测。",
    ]
    if source_context:
        prompt_parts.extend(["创建任务时关联会话的近期上下文：", source_context])
    if conditional:
        prompt_parts.append("本次为周期检查。请按用户指令读取本次的实际数据，不沿用前次结果。通知由系统处理。")
    prompt = "\n\n".join(prompt_parts)

    async def _reject_background_permission(_tool_name: str, _arguments: Dict[str, Any]):
        return "reject"

    async def _background_question(_payload: Dict[str, Any]):
        return "后台定时执行无法向用户追问；请停止依赖缺失信息的操作并清楚说明。"

    original_agent_info = agent.agent_info
    permission = dict(getattr(original_agent_info, "permission", {}) or {})
    permission["scheduled_task"] = "deny"
    try:
        scheduled_max_steps = max(
            1, min(int(os.environ.get("TCODE_SCHEDULE_MAX_AGENT_STEPS", "12")), 50)
        )
    except Exception:
        scheduled_max_steps = 12
    original_steps = getattr(original_agent_info, "steps", None)
    effective_steps = (
        min(int(original_steps), scheduled_max_steps)
        if original_steps
        else scheduled_max_steps
    )
    agent.agent_info = replace(
        original_agent_info,
        permission=permission,
        steps=effective_steps,
    )
    agent.set_execution_profile("fast")
    agent.set_permission_handler(_reject_background_permission)
    agent.set_question_handler(_background_question)
    agent.set_agent_event_emitter(None)
    try:
        await _initialize_chat_turn_runtime(runtime, fallback_workdir=workdir)
        observed_turn = ""
        if conditional:
            observed_turn = str(uuid.uuid4())
            agent.set_next_user_message_context(
                message_id=observed_turn, metadata={"scheduled_observation": True},
            )
        result = await agent.run(prompt)
        outcome = agent._last_outcome_status
        await SessionManager.update(
            execution_session_id,
            **owner,
            messages=list(agent.messages),
            agent_name=agent_name,
            workdir=workdir,
            last_active_at=datetime.now().timestamp(),
        )
        output = str(getattr(result, "content", "") or "").strip()
        if observed_turn and outcome == "completed":
            from ..scheduled_tasks.notifications import agent_evidence

            evidence = agent_evidence(agent, observed_turn, instruction=instruction, workdir=workdir, output=output)
            return {"status": outcome, "output": output, "evidence": evidence}
        return {"status": outcome, "output": output}
    finally:
        agent.agent_info = original_agent_info
        agent.set_permission_handler(None)
        agent.set_question_handler(None)
        agent.set_agent_event_emitter(None)


async def _notify_scheduled_task_completion(
    task: dict[str, Any],
    completion: dict[str, Any],
) -> None:
    """Persist one scheduled result in the originating user chat."""
    if completion.get("notification_sent") is False:
        return
    source_session_id = str(task.get("source_session_id") or "").strip()
    if not source_session_id:
        return
    owner = {
        "tenant_id": str(task.get("tenant_id") or workdir_utils.default_tenant_id()),
        "user_id": str(task.get("user_id") or "local-user"),
        "workspace_id": str(task.get("workspace_id") or "workspace-1"),
    }
    run_id = str(completion.get("run_id") or "").strip()
    message_id = f"scheduled-run-{run_id}" if run_id else str(uuid.uuid4())

    success = bool(completion.get("success"))
    task_name = str(task.get("name") or "定时任务").strip() or "定时任务"
    body = str(completion.get("error") or completion.get("output") or "").strip()
    if not body:
        body = "任务已执行完成。" if success else "任务执行失败，请前往定时任务中心查看详情。"
    heading = f"⏰ 定时任务完成：{task_name}" if success else f"⚠️ 定时任务失败：{task_name}"
    if completion.get("notification_reason") == "uncertain":
        heading = f"⚠️ 定时任务结果待核对：{task_name}"
    if completion.get("status") == "interrupted":
        heading = f"⚠️ 定时任务中断：{task_name}"
    if completion.get("status") in {"blocked", "partial"}:
        label = "受阻" if completion["status"] == "blocked" else "部分完成"
        heading = f"⚠️ 定时任务{label}：{task_name}"
        body = str(completion.get("output") or f"本次任务{label}，未提供详细说明。")
    await _store_background_message(
        source_session_id,
        Message(
            role="assistant",
            content=f"{heading}\n\n{body}",
            id=message_id,
            presentation="async_completion",
        ),
        owner=owner,
    )


async def _owned_io(fn, *args, **kwargs):
    # Cancelling to_thread does not stop the underlying filesystem operation.
    # Keep the lease until that operation has actually finished.
    task = asyncio.create_task(asyncio.to_thread(fn, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


async def _run_research_startup_maintenance() -> None:
    try:
        from ..research import (
            ResearchMaintenanceRunner,
            ResearchPackRecoveryManager,
            load_research_settings,
        )

        settings = load_research_settings()
        if not maintenance.background_allowed() or not settings.enabled:
            return
        if not (
            (settings.journal_active and settings.auto_reconcile_on_startup)
            or settings.import_recovery_active
            or settings.routing_active
        ):
            return
        server_workdir = ServerState.get_workdir()
        if settings.routing_active:
            from ..research.journal import ResearchEventSink
            sessions_for_recovery = await _owned_io(SessionSQLiteStore.list_workspace_metadata)

            def recover_routing_outboxes():
                candidates = [server_workdir, *[
                    str(session.get("workdir") or "")
                    for session in sessions_for_recovery
                    if not _record_targets_hidden_workspace(session, server_workdir=server_workdir)
                ]]
                # Include existing workspaces with no session records as well.
                # Iterate all candidates; a fixed prefix cap would strand later
                # workspaces on every restart.
                for workspace_path in workdir_utils.managed_workspace_paths(server_workdir):
                    context = workdir_utils.workspace_context_from_managed_path(server_workdir, workspace_path)
                    if context is not None and not workdir_utils.workspace_is_hidden(server_workdir, context):
                        candidates.append(str(workspace_path))
                ResearchEventSink.discover_routing_workspaces(candidates, settings=settings)
                ResearchEventSink.retry_routing_workspaces(settings=settings)

            await _owned_io(recover_routing_outboxes)
        if settings.journal_active and settings.auto_reconcile_on_startup:
            sessions = [
                session
                for session in await SessionManager.list()
                if not _record_targets_hidden_workspace(
                    session,
                    server_workdir=server_workdir,
                )
            ]
            await _owned_io(
                ResearchMaintenanceRunner.run,
                sessions,
                settings=settings,
                recover_packs=False,
            )
        if settings.import_recovery_active:
            storage_root = workdir_utils.workspace_storage_root(server_workdir)

            def recover_workspace_databases() -> None:
                if not storage_root.is_dir():
                    return
                for workspace_path in workdir_utils.managed_workspace_paths(server_workdir):
                    database_path = settings.database_path(str(workspace_path))
                    if (not database_path.is_file() or not database_path.is_relative_to(workspace_path)
                            or database_path.is_symlink() or database_path.stat().st_nlink != 1):
                        continue
                    try:
                        relative = workspace_path.resolve(strict=True).relative_to(storage_root)
                        tenant_id, user_id, workspace_id = relative.parts
                        workspace_context = (
                            workdir_utils.workspace_context_from_managed_path(
                                server_workdir,
                                workspace_path,
                            )
                        )
                        if (
                            workspace_context is None
                            or workdir_utils.workspace_is_hidden(
                                server_workdir,
                                workspace_context,
                            )
                        ):
                            continue
                        ResearchPackRecoveryManager(
                            tenant_id=tenant_id,
                            user_id=user_id,
                            workspace_id=workspace_id,
                            workdir=workspace_path.as_posix(),
                            settings=settings,
                        ).run(recover_importing=True)
                    except Exception:
                        continue

            await _owned_io(recover_workspace_databases)
    except asyncio.CancelledError:
        raise
    except Exception:
        pass


async def _research_routing_retry_loop() -> None:
    from ..research.journal import ResearchEventSink
    while True:
        await asyncio.sleep(30)
        await _owned_io(ResearchEventSink.retry_routing_workspaces)


async def _cancel_owned(task: asyncio.Task) -> None:
    if not task.done():
        task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def _close_sessions(previous: set[str]) -> None:
    # An accepted removal can outlive its HTTP response. Drain it before
    # releasing session storage and the exclusive site lock.
    loop = asyncio.get_running_loop()
    removals = [task for task in tuple(_SESSION_DELETE_TASKS.values())
                if task.get_loop() is loop and task is not asyncio.current_task() and not task.done()]
    if removals:
        await asyncio.gather(*removals, return_exceptions=True)
    owned = (ServerState.sessions.keys() | ServerState.agents.keys()) - previous
    async with AsyncExitStack() as closing:
        for sid in owned:
            closing.push_async_callback(ServerState.cleanup_session, sid, cleanup_tmp_dir=False)
            for table in (ServerState.turn_tasks, ServerState.guidance_tasks):
                task = table.get(sid)
                if task is not None and task is not asyncio.current_task():
                    closing.push_async_callback(_cancel_owned, task)


async def _close_workspaces(previous: set, previous_mcp: set, warmups: set) -> None:
    from ..plugins.manager import PluginManager
    from ..runtime.workspace_registry import registry_workspace
    from . import plugin_warmup as plugins

    # Only release scopes acquired by this lifespan. A startup hook may still
    # be waiting on a shielded warmup when the next service fails to start.
    started = set()
    for table in (plugins._PLUGIN_STARTUP_TASKS, plugins._PLUGIN_WARMUP_TASKS):
        for key in set(table) - warmups:
            task = table.pop(key)
            await _cancel_owned(task)
            if table is plugins._PLUGIN_STARTUP_TASKS:
                if not task.cancelled() and task.exception() is None:
                    started.add(task.result())
                plugins._PLUGIN_STARTUP_DONE.discard(key)
    async with AsyncExitStack() as closing:
        for workdir in set(MCPManager._workspace_states) - previous_mcp:
            async def close_mcp(path=workdir):
                with registry_workspace(path):
                    await MCPManager.close()
                    SkillManager.clear()
            closing.push_async_callback(close_mcp)
        for key in set(PluginManager._instances) - previous:
            manager = PluginManager._instances.pop(key)
            closing.push_async_callback(manager.unload_all, shutdown=True)
            for pending in (manager._load_task, manager._ensure_task):
                if pending is not None:
                    await _cancel_owned(pending)
            if manager in started:
                closing.push_async_callback(
                    manager.trigger, "system.shutdown", {"workdir": manager.workdir}, {},
                )


async def _start_scheduler(stack):
    scheduled = get_scheduled_task_service()
    stack.push_async_callback(scheduled.stop)
    scheduled.set_executor(_execute_scheduled_agent_task)
    scheduled.set_completion_notifier(_notify_scheduled_task_completion)
    from .server_discovery import configured
    from ..research.config import manual_desktop_available
    if not configured() and (load_research_settings().enabled or manual_desktop_available()):
        from .research_runtime import tick
        from .research_schedule import serve
        scheduled.set_research_tick(tick, serve)
        stack.callback(scheduled.set_research_tick, None)
    await scheduled.start()


async def _start_services(stack: AsyncExitStack) -> None:
    from ..plugins.manager import PluginManager
    from ..runtime.sandbox.base import strict_isolation_enabled
    from ..session.manager import SessionManager
    from . import plugin_warmup as plugins
    from .artifact_services_api import load_artifact_services

    from .server_discovery import configured, preflight
    from . import site_policy
    if configured():
        from .site_identity import transaction
        preflight()
        ensure_auth_store()
        # Browser handshakes are short lived and never transferable to a
        # different process epoch, even if a read-only snapshot is restored.
        with transaction() as db:
            db.execute("DELETE FROM site_ephemeral")
        await site_policy.admit_execution()
        await site_policy.retry_pauses()
    elif strict_isolation_enabled():
        if not auth_required():
            raise RuntimeError("strict isolation requires user authentication")
        get_sandbox_runtime()
    stack.push_async_callback(
        _close_workspaces, set(PluginManager._instances), set(MCPManager._workspace_states),
        set(plugins._PLUGIN_STARTUP_TASKS) | set(plugins._PLUGIN_WARMUP_TASKS),
    )
    stack.callback(SessionManager.clear_projection_cache)
    stack.push_async_callback(_close_sessions, ServerState.sessions.keys() | ServerState.agents.keys())
    if maintenance.background_allowed() and not configured():
        from ..runtime.gateway import initialize_gateway_stores
        load_artifact_services()
        await _owned_io(initialize_gateway_stores)
        stack.push_async_callback(guidance_runtime.close)
        guidance_runtime.start()
    if auth_required() and not configured():
        ensure_auth_store()
    # Readiness covers the complete approved session projection. Never present
    # an empty workspace to a renderer while the projection is still loading.
    started = asyncio.get_running_loop().time()
    SessionManager.clear_projection_cache()
    await _owned_io(SessionManager._load_from_disk)
    print("[startup] session projection ready "
          f"duration_ms={int((asyncio.get_running_loop().time() - started) * 1000)}")
    if configured():
        if maintenance.foreground_allowed():
            from ..runtime.guidance_store import GuidanceSQLiteStore
            from ..runtime.run_coordinator import _gateway_db_path
            from ..sqlite_runtime import keep_wal_open
            from .workdirs import keep_workspace_wal_open
            root = ServerState.get_workdir()
            stack.enter_context(keep_workspace_wal_open(root))
            # Session history and result viewer limits share the same burst of reads.
            # Keep their existing WALs open only during normal site operation.
            stack.enter_context(keep_wal_open(SessionSQLiteStore.db_path(root)))
            stack.enter_context(keep_wal_open(_gateway_db_path()))
            # Startup holds the state lock and has not admitted any chat sockets.
            await _owned_io(GuidanceSQLiteStore.expire_site_foreground, workdir=_guidance_store_workdir(), run_id=None)
        # Only a private, explicitly registered HTTP Job Protocol service. No local runner or plugin.
        site_compute.start(stack)
        from . import site_metering
        site_metering.start(stack)
    if not maintenance.background_allowed():
        return

    if configured():
        # Only explicitly admitted services start here. Existing watchers,
        # plugins and resumptions lack a named-site execution grant.
        if site_policy.schedules_enabled():
            await _start_scheduler(stack)
        return

    root = ServerState.get_workdir()
    schedule_plugin_startup(root)
    await wait_for_plugin_startup(root, timeout=plugin_startup_wait_seconds())
    _resume_interrupted_workspace_purges()

    def run(coro):
        task = asyncio.create_task(coro)
        stack.push_async_callback(_cancel_owned, task)
        return task

    settings = load_research_settings()
    if settings.routing_active:
        run(_research_routing_retry_loop())
    if settings.enabled:
        run(_run_research_startup_maintenance())
    SharedTracker.ensure_initialized(root)
    run(_async_issue_auto_resume_loop())
    from ..runtime.async_watcher import start_watcher, stop_watcher
    stack.push_async_callback(stop_watcher)
    run(start_watcher(workdir=root, agent_event_emitter=None))
    workflow_api.recover_desktop_workflows_on_startup(root)
    await _start_scheduler(stack)
    goals = goal_api.goal_service
    stack.push_async_callback(goals.stop)
    await goals.start()
    from .feishu_runtime import start_feishu, stop_feishu
    stack.push_async_callback(stop_feishu)
    await start_feishu()
    stack.push_async_callback(feishu_api.stop_managed_feishu)
    await feishu_api.start_managed_feishu()


@asynccontextmanager
async def _lifespan(application):
    from ..providers import go_metering

    # The direct ASGI entry also owns a lease. Launchers acquire theirs before
    # binding sockets, writing a port file or constructing optional services.
    with ExitStack() as owner:
        root = os.environ.get("TCODE_WORKDIR")
        if maintenance.current() is None:
            if not root:
                raise RuntimeError("TCODE_WORKDIR is required for direct ASGI startup")
            from ._shared import _load_runtime_env_file
            _load_runtime_env_file()
            owner.enter_context(maintenance.running(root))
        if Path(ServerState.get_workdir()).resolve() != maintenance.current().root:
            raise RuntimeError("server root changed during startup")
        async with AsyncExitStack() as stack:
            try:
                from ..runtime.tool_bridge.session import platform_bridge_runtime
                stack.callback(platform_bridge_runtime.close)
                go_metering.start_admission()
                await _start_services(stack)
                yield
            except BaseException:
                maintenance.stop_admission(failed=True)
                raise
            finally:
                maintenance.stop_admission()
                try:
                    try:
                        await go_metering.drain()
                    finally:
                        await stack.aclose()
                except BaseException:
                    maintenance.stop_admission(failed=True)
                    raise


app.router.lifespan_context = _lifespan


def create_static_dir():
    static_dir = Path(__file__).parent / "static"
    if not static_dir.is_dir():
        static_dir.mkdir(parents=True, exist_ok=True)
    return static_dir


def run_server(host: str = "127.0.0.1", port: int = 8080, reload: bool = False, *, tls=None):
    create_static_dir()
    # The actual listener, not the independently configurable tracker endpoint.
    local_host = "::1" if host == "::" else "127.0.0.1" if host == "0.0.0.0" else host
    os.environ["TCODE_WEB_SELF_BASE"] = f"http://{'[' + local_host + ']' if ':' in local_host else local_host}:{port}"
    if tls is not None:
        os.environ["TCODE_WEB_SELF_BASE"] = os.environ["TCODE_SITE_ORIGIN"]
    if os.getenv("HUMAN_REVIEW_ENABLED", "").lower() == "true" and not os.getenv("TCODE_HUMAN_REVIEW_API_BASE"):
        os.environ["TCODE_HUMAN_REVIEW_API_BASE"] = os.environ["TCODE_WEB_SELF_BASE"]
    os.environ["TCODE_WEB_MODEL_LOOPBACK"] = "1" if host in {"127.0.0.1", "::1"} else "0"
    from .server_discovery import configured
    options = dict(
        proxy_headers=not configured(),
        host=host,
        port=port,
        reload=reload,
        log_config=uvicorn_log_config(),
    )
    if tls is not None:
        # Desktop reads recur between user actions. Advertise the actual
        # idle limit so a bound client can reuse the verified TLS socket.
        options.update(timeout_keep_alive=25, headers=[("Keep-Alive", "timeout=25")])
        return tls.serve("tcode_agent.server.app:app", options)
    uvicorn.run("tcode_agent.server.app:app", **options)
