"""Symphony issue lifecycle and execution callbacks.

Routes retain their original paths and are registered by app.py.
"""

import asyncio
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Query, Request

from ..runtime.shared_tracker import SharedTracker, TrackerIssueConflict
from . import workdirs as workdir_utils
from .server_discovery import configured
from ._shared import (
    _cancel_active_issue,
    _issue_managed_workspace_context,
    _load_visible_symphony_issues,
    _read_desktop_board,
    _locate_deleted_symphony_issue,
    _locate_symphony_issue_store_entry,
    _resolve_local_issue_store_workdir,
    _trigger_symphony_refresh,
)
from .workspace_scope import (
    _workspace_context_from_request,
)
from .issue_records import (
    _is_terminal_issue_state,
    _normalize_issue_state_text,
)
from .linear_client import (
    _linear_create_issue,
    _linear_project_info,
    _linear_project_slug,
)
from .job_workspace import (
    board_data,
    TrackerIssue,
    _build_issue_workspace_summary,
    _build_job_timeline,
    _load_tracker_events,
)
from .schemas import (
    SymphonyIssueRequest,
    SymphonyJobCallbackRequest,
    SymphonyLocalIssueBatchDeleteRequest,
    SymphonyLocalIssueDeleteRequest,
    SymphonyLocalIssueRequest,
    SymphonyLocalIssueUpdateRequest,
)
from .state import ServerState

router = APIRouter()


def _normalize_issue_text(title: str | None, description: str) -> tuple[str, str]:
    description = description.strip()
    if not description:
        raise HTTPException(400, "description is required")
    return (title or "").strip() or description[:120].splitlines()[0], description


@router.post("/api/symphony/issue")
async def create_symphony_issue(request: SymphonyIssueRequest):
    title, description = _normalize_issue_text(request.title, request.description)

    slug = (request.project_slug or _linear_project_slug() or "").strip()
    if not slug:
        raise HTTPException(
            400, "project_slug is required (or set LINEAR_PROJECT_SLUG)"
        )

    project_info = await _linear_project_info(slug)
    issue = await _linear_create_issue(
        project_info["project_id"],
        project_info["team_id"],
        title,
        description,
    )
    return {
        "id": issue.get("id"),
        "identifier": issue.get("identifier"),
        "title": issue.get("title"),
        "url": issue.get("url"),
    }


@router.post("/api/symphony/local-issue")
async def create_symphony_local_issue(
    payload: SymphonyLocalIssueRequest,
    request: Request,
    session_id: str = Query(default=""),
):
    context = _workspace_context_from_request(request)
    title, description = _normalize_issue_text(payload.title, payload.description)

    issue_id = f"local-{uuid.uuid4().hex[:10]}"
    created_at = datetime.now(timezone.utc)
    identifier = f"LOCAL-{created_at.strftime('%Y%m%d%H%M%S%f')}"
    now = created_at.isoformat().replace("+00:00", "Z")

    issue_record = {
        "id": issue_id,
        "identifier": identifier,
        "title": title,
        "description": description,
        "state": "Todo",
        "execution_channel": "symphony",
        "labels": ["local", "symphony"],
        "created_at": now,
        "updated_at": now,
    }

    issue_store_workdir = await _resolve_local_issue_store_workdir(session_id, context)
    normalized_session_id = str(session_id or "").strip()
    if normalized_session_id:
        issue_record["resume_data"] = {
            "session_id": normalized_session_id,
        }
    issue_record["workspace"] = {
        "session_id": normalized_session_id,
        "parent_session_id": "",
        "workdir": issue_store_workdir,
        "issue_identifier": identifier,
    }
    issue_record = SharedTracker.bind_workspace_owner(
        issue_record,
        tenant_id=context.tenant_id,
        user_id=context.user_id,
        workspace_id=context.workspace_id,
    )
    await asyncio.to_thread(SharedTracker.upsert_issue, issue_record, issue_store_workdir, source="app")

    refresh_ok = await _trigger_symphony_refresh()

    return {
        "id": issue_id,
        "identifier": identifier,
        "title": title,
        "status": "queued",
        "tracker": "sqlite",
        "refresh_triggered": refresh_ok,
    }


@router.get("/api/symphony/local-issues")
async def list_symphony_local_issues(
    request: Request,
    limit: int = 50,
    session_id: str = Query(default=""),
    filter_session_ids: str = Query(default=""),
    workspace_id: str = Query(default=""),
    q: str = "",
    account: bool = False,
    after: int = Query(default=0, ge=0, lt=2**53),
    receipt_session_id: str = "",
    activity: bool = False,
):
    session_filters = [
        item.strip()
        for item in str(filter_session_ids or "").split(",")
        if item.strip()
    ]
    if configured():
        from .compute.sessions import board_issues
        from .site_identity import actor

        def read_board():
            return board_issues(actor(request), workspace_id.strip(), session_filters, q.strip(), limit,
                                account, after, receipt_session_id.strip(), activity=activity)

        return await asyncio.to_thread(read_board)
    context = _workspace_context_from_request(request, workspace_id=workspace_id)
    if account and not session_id and not session_filters and not workspace_id:
        if not getattr(request.state, "desktop_gate", None):
            raise HTTPException(403, "请从本机工作区查看全部任务")
        selected, total_count = await asyncio.to_thread(_read_desktop_board, context, limit, after, q)
    else:
        selected, total_count = await _load_visible_symphony_issues(
            session_id=session_id, filter_session_ids=session_filters, workspace_id=workspace_id,
            limit=limit, context=context, **({"query": q} if q else {}), **({"offset": after} if after else {}),
        )
    enriched = await asyncio.to_thread(_enrich_issue_timelines, selected)
    # The watcher publishes terminal transitions. Reading a timeline must never claim work.

    return {
        "count": len(enriched),
        "total": total_count,
        "next": after + len(enriched) if enriched and after + len(enriched) < total_count else None,
        "filters": {
            "session_ids": session_filters,
            "workspace_id": str(workspace_id or "").strip(),
        },
        "issues": board_data(enriched),
    }


def _enrich_issue_timelines(selected: list[TrackerIssue]) -> list[dict[str, Any]]:
    enriched: list[dict[str, Any]] = []
    timeline_jobs: list[tuple[TrackerIssue, str, bool]] = []
    queued: list[dict[str, Any]] = []
    for item in selected:
        issue_obj = item.issue
        workspace = issue_obj.get("workspace")
        if not isinstance(workspace, dict):
            workspace = _build_issue_workspace_summary(issue_obj)
            issue_obj["workspace"] = workspace
        job_ref = workspace.get("job_ref")
        job_ref = job_ref if isinstance(job_ref, dict) else {}
        job_id = str(workspace.get("job_id") or "").strip()
        candidate_id = job_id or str(job_ref.get("job_id") or "").strip()
        broker = job_ref.get("broker")
        built_in = broker == "tcode-local" or (not broker and candidate_id.startswith("tcode-job-"))
        if built_in and candidate_id:
            job_id = workspace["job_id"] = candidate_id
        if job_id:
            timeline_jobs.append((item, job_id, built_in))
        else:
            issue_obj["timeline"] = []
            if not candidate_id and _waiting_for_bridge(issue_obj, workspace, job_ref):
                # Diagnostics are a live projection, not persisted task state.
                issue_obj = dict(issue_obj)
                queued.append(issue_obj)
        enriched.append(issue_obj)

    if queued:
        _annotate_bridge_queue(queued)
    events_by_issue = _load_tracker_events(item for item, _, _ in timeline_jobs)
    for item, job_id, built_in in timeline_jobs:
        issue = item.issue
        workspace = issue["workspace"]
        workspace["lifecycle_status"], issue["timeline"] = _build_job_timeline(
            job_id, workspace, issue, tracker_events=events_by_issue.get((item.workdir, item.task_id), ()),
            tracker_workdir=item.workdir,
        )
        if built_in:
            workspace["issue_identifier"] = issue.get("identifier", "")
            workspace["timeline"] = issue["timeline"]

    return enriched


def _waiting_for_bridge(issue: dict, workspace: dict, job_ref: dict) -> bool:
    """A remote queue, recovery or outstanding claim must keep its own status."""
    return (issue.get("tracker_status") == "queued" and issue.get("execution_channel") == "bridge"
            and not issue.get("claim_owner") and not workspace.get("claim_owner")
            and not job_ref.get("id") and not job_ref.get("process_id") and not workspace.get("process_id")
            and workspace.get("local_submission") is None and not workspace.get("cancellation")
            and not workspace.get("recovery") and not workspace.get("handoff")
            and job_ref.get("broker") != "tcode-site")


def _annotate_bridge_queue(issues: list[dict[str, Any]]) -> None:
    from .desktop_config import external_bridge_servers
    from .managed_job_protocol import web_bridge_status

    allowed = external_bridge_servers()
    unavailable = web_bridge_status() == "unavailable"
    for issue in issues:
        workspace = issue["workspace"]
        reference = workspace.get("job_ref")
        if (workspace.get("job_protocol_backend") == "tcode-local"
                or isinstance(reference, dict) and reference.get("broker") == "tcode-local"):
            if unavailable:
                issue["queue_warning"] = "web_bridge_unavailable"
            continue
        resume = issue.get("resume_data")
        target = workspace.get("tool") or (resume.get("target_server") if isinstance(resume, dict) else "")
        target = str(target or "").strip().lower()
        if (allowed is not None and target and not target.startswith(("$", "plugin-"))
                and target not in allowed):
            issue["queue_warning"] = "local_executor_not_configured"


def _board_owner(request):
    context = _workspace_context_from_request(request)
    if "workspace_generation" not in request.query_params:
        return context, True
    from .. import desktop_scope
    if not getattr(request.state, "desktop_gate", None):
        raise HTTPException(403, "仅本机可管理这些任务")
    path = workdir_utils.resolve_user_workdir_path(ServerState.get_workdir(), context.workspace_id,
                                                  tenant_id=context.tenant_id, user_id=context.user_id)
    try:
        owner = desktop_scope.scope(path)
        if (request.query_params.get("workspace_id") == context.workspace_id == owner["workspace_id"]
                and request.query_params["workspace_generation"] == str(owner["generation"])):
            return context, False
    except (desktop_scope.Unavailable, OSError):
        pass
    raise HTTPException(409, "原项目已变化，请刷新任务列表")


@router.patch("/api/symphony/local-issue")
async def update_symphony_local_issue(
    payload: SymphonyLocalIssueUpdateRequest,
    request: Request,
):
    context, owner_wide = _board_owner(request)
    issue_id = (payload.id or "").strip()
    issue_identifier = (payload.identifier or "").strip()
    if not issue_id and not issue_identifier:
        raise HTTPException(400, "id or identifier is required")

    located = await _locate_symphony_issue_store_entry(
        issue_id=issue_id,
        issue_identifier=issue_identifier,
        context=context,
        owner_wide=owner_wide,
    )
    if located is None:
        not_found_key = issue_id or issue_identifier
        raise HTTPException(404, f"local issue not found: {not_found_key}")
    issue_store_workdir, target_issue = located
    patch: dict[str, Any] = {}
    for key in ("title", "description", "state"):
        field = getattr(payload, key)
        if field is not None:
            value = field.strip()
            if not value:
                raise HTTPException(400, f"{key} cannot be empty")
            patch[key] = value
    if payload.labels is not None:
        patch["labels"] = [str(label).strip() for label in payload.labels if str(label).strip()]
    if not patch:
        raise HTTPException(400, "no updatable fields provided")

    cancellation_result: Optional[dict[str, Any]] = None
    if _normalize_issue_state_text(patch.get("state", "")) in {"cancelled", "canceled"}:
        cancellation_result = await _cancel_active_issue(
            target_issue, workdir=issue_store_workdir, reject_terminal=True,
        )
        patch.pop("state")
    if patch:
        try:
            updated = await asyncio.to_thread(
                SharedTracker.edit_issue,
                target_issue["id"], expected_updated_at=target_issue["updated_at"],
                workdir=issue_store_workdir, **patch,
            )
        except TrackerIssueConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        if updated is None:
            raise HTTPException(404, "task not found")
        updated["workspace"] = await asyncio.to_thread(_build_issue_workspace_summary, updated)
        target_issue = updated

    refresh_ok = await _trigger_symphony_refresh()

    return {
        "status": "updated",
        "refresh_triggered": refresh_ok,
        "issue": board_data(target_issue),
        "cancellation": board_data(cancellation_result),
    }


async def _delete_symphony_local_issue_for_owner(
    payload: SymphonyLocalIssueDeleteRequest,
    *,
    context: workdir_utils.WorkspaceContext,
    cancel_active: bool = False,
    owner_wide: bool = True,
) -> dict[str, Any]:
    """Cancel when requested, then tombstone one owner-scoped local issue."""

    issue_id = (payload.id or "").strip()
    issue_identifier = (payload.identifier or "").strip()
    if not issue_id and not issue_identifier:
        raise HTTPException(400, "id or identifier is required")

    located = await _locate_symphony_issue_store_entry(
        issue_id=issue_id,
        issue_identifier=issue_identifier,
        context=context,
        owner_wide=owner_wide,
    )
    if located is None:
        deleted = await _locate_deleted_symphony_issue(
            owner_wide=owner_wide,
            issue_id=issue_id,
            issue_identifier=issue_identifier,
            context=context,
        )
        if deleted is not None:
            return {
                "status": "already_deleted",
                "issue": {
                    "id": str(deleted.get("id") or deleted.get("task_id") or ""),
                    "identifier": str(deleted.get("identifier") or ""),
                    "state": str(deleted.get("state") or "Cancelled"),
                    "deleted_at": str(deleted.get("deleted_at") or ""),
                },
            }
        not_found_key = issue_id or issue_identifier
        raise HTTPException(404, f"local issue not found: {not_found_key}")
    issue_store_workdir, target_issue = located

    issue_workspace_context = _issue_managed_workspace_context(
        target_issue,
        store_workdir=issue_store_workdir,
    )
    if issue_workspace_context is not None:
        workspace_state = await asyncio.to_thread(
            workdir_utils.workspace_state,
            ServerState.get_workdir(),
            issue_workspace_context,
        ) or {}
        workspace_status = str(workspace_state.get("status") or "active").strip().lower()
        if workspace_status in {"deleting", "purging"}:
            action_hint = (
                "请先在 Workspace 回收站中恢复或重试删除该 Workspace"
                if workspace_status == "deleting"
                else "请等待 Workspace 永久删除完成"
            )
            raise HTTPException(
                409,
                f"Workspace“{issue_workspace_context.workspace_id}”处于 "
                f"{workspace_status} 状态；{action_hint}，再删除异步任务。",
            )

    current_state = str(target_issue.get("state", "")).strip().lower()
    cancellation_result: Optional[dict[str, Any]] = None
    if payload.forget_unresolved_submission:
        try:
            removed = await asyncio.to_thread(
                SharedTracker.delete_issue,
                task_id=str(target_issue.get("id") or ""),
                identifier=str(target_issue.get("identifier") or ""),
                workdir=issue_store_workdir,
                forget_unresolved_submission=True,
            )
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"status": "deleted", "issue": board_data(removed), "cancellation": None, "local_only": True}
    if not _is_terminal_issue_state(current_state):
        if not cancel_active:
            raise HTTPException(
                400,
                "only terminal issues can be deleted manually; cancel active issues first",
            )
        cancellation_result = await _cancel_active_issue(target_issue, workdir=issue_store_workdir)
        if cancellation_result.get("pending"):
            raise HTTPException(409, "取消请求已保存，后台正在确认远程停止；确认前不能删除任务记录。")

    try:
        removed = await asyncio.to_thread(
            SharedTracker.delete_issue,
            task_id=target_issue["id"], require_terminal=True,
            workdir=issue_store_workdir,
        )
    except TrackerIssueConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(500, f"failed to persist issue deletion: {exc}") from exc
    if removed is None:
        raise HTTPException(404, "task not found")
    removed["workspace"] = await asyncio.to_thread(_build_issue_workspace_summary, removed)

    return {
        "status": "deleted",
        "issue": board_data(removed),
        "cancellation": board_data(cancellation_result),
    }


async def _delete_board_issue(request, payload, *, cancel_active=False):
    if configured():
        from .compute.sessions import dismiss_issue
        from .site_identity import actor

        if cancel_active:
            raise HTTPException(400, "请先单独停止运行中的任务")
        return await asyncio.to_thread(dismiss_issue, actor(request), payload)
    context, owner_wide = _board_owner(request)
    return await _delete_symphony_local_issue_for_owner(
        payload, context=context, owner_wide=owner_wide, cancel_active=cancel_active,
    )


@router.delete("/api/symphony/local-issue")
async def delete_symphony_local_issue(
    payload: SymphonyLocalIssueDeleteRequest,
    request: Request,
):
    return await _delete_board_issue(request, payload)


@router.post("/api/symphony/local-issues/batch-delete")
async def batch_delete_symphony_local_issues(
    payload: SymphonyLocalIssueBatchDeleteRequest,
    request: Request,
):
    """Delete selected records. Only the local tracker can also cancel active items."""

    references = list(payload.issues or [])
    if not references:
        raise HTTPException(400, "at least one issue is required")
    if len(references) > 100:
        raise HTTPException(400, "at most 100 issues can be deleted at once")

    if configured() and payload.cancel_active:
        raise HTTPException(400, "请先单独停止运行中的任务")
    results: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for reference in references:
        issue_id = str(reference.id or "").strip()
        identifier = str(reference.identifier or "").strip()
        key = (issue_id, identifier)
        if not issue_id and not identifier:
            results.append(
                {
                    "id": "",
                    "identifier": "",
                    "status": "failed",
                    "status_code": 400,
                    "error": "id or identifier is required",
                }
            )
            continue
        if key in seen:
            results.append(
                {
                    "id": issue_id,
                    "identifier": identifier,
                    "status": "duplicate",
                }
            )
            continue
        seen.add(key)
        try:
            result = await _delete_board_issue(request, reference, cancel_active=payload.cancel_active)
            issue = result.get("issue") if isinstance(result.get("issue"), dict) else {}
            results.append(
                {
                    "id": str(issue.get("id") or issue_id),
                    "identifier": str(issue.get("identifier") or identifier),
                    "status": str(result.get("status") or "deleted"),
                    "cancellation": result.get("cancellation"),
                }
            )
        except HTTPException as exc:
            results.append(
                {
                    "id": issue_id,
                    "identifier": identifier,
                    "status": "failed",
                    "status_code": int(exc.status_code),
                    "error": str(exc.detail),
                }
            )
        except Exception as exc:
            results.append(
                {
                    "id": issue_id,
                    "identifier": identifier,
                    "status": "failed",
                    "status_code": 500,
                    "error": "暂时无法删除任务记录" if configured() else str(exc),
                }
            )

    deleted_statuses = {"deleted", "already_deleted", "duplicate"}
    deleted_count = sum(
        1 for item in results if str(item.get("status") or "") in deleted_statuses
    )
    failed_count = sum(
        1 for item in results if str(item.get("status") or "") == "failed"
    )
    return {
        "status": (
            "deleted"
            if failed_count == 0
            else "failed"
            if deleted_count == 0
            else "partial"
        ),
        "requested_count": len(references),
        "deleted_count": deleted_count,
        "failed_count": failed_count,
        "results": results,
    }


@router.post("/api/symphony/job-callback")
async def symphony_job_callback(payload: SymphonyJobCallbackRequest):
    """Callback endpoint for Symphony's after_run hook.

    When Symphony completes a routed long-running task, its after_run hook
    can POST to this endpoint to immediately inject the result into the
    originating agent session. Falls back to the periodic watcher if this
    endpoint is not called.
    """
    from ..runtime.async_watcher import _check_completed_jobs as force_check
    from ..runtime.async_watcher import is_injected

    identifier = str(payload.identifier or "").strip()
    if not identifier:
        return {"status": "ignored", "reason": "missing identifier"}

    if is_injected(identifier):
        return {"status": "already_injected", "identifier": identifier}

    # Force an immediate check for this specific job
    await force_check(
        workdir=ServerState.get_workdir(),
        job_identifier=identifier,
    )

    injected = is_injected(identifier)
    return {
        "status": "injected" if injected else "pending",
        "identifier": identifier,
        "injected": injected,
        "note": "Result will be injected on next poll cycle if not already done." if not injected else "Result successfully injected into agent session.",
    }
