"""Human review queue, approvals and rejection endpoints.

Routes retain their original paths and are registered by app.py.
"""

import asyncio
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Request

from ..runtime import TaskRuntimeStore
from ..runtime.shared_tracker import SharedTracker
from ..session.manager import SessionManager
from ..task.orchestration import build_action_policy
from . import workflow_runtime
from ._shared import (
    _list_descendant_sessions_recursive,
    _resume_session_after_human_review,
)
from .workspace_scope import (
    _resolve_workdir_from_name_or_path,
    _session_owner_kwargs,
    _user_workdirs_root,
    _workspace_context_from_request,
)
from .auth import auth_required, current_user_from_request
from .state import ServerState
from .workdirs import same_resolved_path
from .job_workspace import (
    _existing_workspace_tracker_workdir,
    _find_human_review_store_for_update,
    _has_approved_review_for_call,
    _hydrate_review_view,
    _load_aggregated_human_review_queue,
    _load_human_review_config,
    _normalize_review_workspace,
)
from .schemas import (
    HumanReviewApproveRequest,
    HumanReviewDeleteRequest,
    HumanReviewRejectRequest,
    HumanReviewSubmitRequest,
)
from .workflow_api import _sync_workflow_human_review_decision

router = APIRouter()


@router.get("/api/human-review/config")
async def get_human_review_config():
    config = _load_human_review_config()
    return {
        "enabled": config.get("enabled", False),
        "mode": config.get("mode", "disabled"),
        "review_routed_submissions": config.get("review_routed_submissions", False) is not False,
        "required_tools": list(config.get("required_review_tools", {}).keys()),
        "auto_review_rules": config.get("auto_review_rules", {}),
    }


@router.get("/api/v1/human-review/config")
async def get_human_review_config_v1():
    return await get_human_review_config()


def _human_review_record_workdir(review: dict[str, Any], fallback_workdir: str = "") -> str:
    review_data = (
        review.get("review_data")
        if isinstance(review.get("review_data"), dict)
        else {}
    )
    workspace = (
        review_data.get("workspace")
        if isinstance(review_data.get("workspace"), dict)
        else {}
    )
    return str(
        review_data.get("store_workdir")
        or review_data.get("workdir")
        or workspace.get("workdir")
        or fallback_workdir
        or ""
    ).strip()


def _human_review_visible_for_request(
    review: dict[str, Any],
    request: Request,
    *,
    fallback_workdir: str = "",
) -> bool:
    if not auth_required():
        return True
    workdir_text = _human_review_record_workdir(review, fallback_workdir)
    if not workdir_text:
        return False
    workspace_context = _workspace_context_from_request(request)
    try:
        relative = Path(workdir_text).resolve().relative_to(_user_workdirs_root(workspace_context).resolve())
        data = review.get("review_data") or {}
        if any(data.get(key) and data[key] != value for key, value in (
            ("tenant_id", workspace_context.tenant_id), ("user_id", workspace_context.user_id),
            ("workspace_id", relative.parts[0] if relative.parts else ""),
        )):
            return False
    except Exception:
        return False
    return True


def _require_pending_version(review, expected_updated_at):
    status = str(review.get("status", "")).lower()
    if expected_updated_at is not None and (
        review.get("updated_at") != expected_updated_at or status != "pending_review"
    ):
        raise HTTPException(409, "审核已处理或内容已变化，请刷新后重新核对。")
    if status != "pending_review":
        raise HTTPException(400, f"review is not pending (current: {status})")


def _find_review_for_request(
    issue_id: str, issue_identifier: str, request: Request,
) -> tuple[str, dict[str, Any]]:
    context = _workspace_context_from_request(request)
    preferred = _existing_workspace_tracker_workdir(context, ServerState.get_workdir())
    found = _find_human_review_store_for_update(
        issue_id=issue_id,
        issue_identifier=issue_identifier,
        preferred_workdir=preferred or "",
        visible=lambda review, workdir: _human_review_visible_for_request(
            review, request, fallback_workdir=workdir,
        ),
    )
    if found is None:
        raise HTTPException(404, f"review not found: {issue_id or issue_identifier}")
    return found


@router.get("/api/human-review/queue")
async def list_human_review_queue(
    request: Request,
    status: Optional[str] = None,
    limit: int = 50,
    review_id: str = "",
    review_identifier: str = "",
    session_id: str = "",
    notices_only: bool = False,
):
    safe_limit = max(1, min(500, int(limit)))
    store = _load_aggregated_human_review_queue()
    reviews = store.get("reviews", [])
    reviews = [
        r
        for r in reviews
        if isinstance(r, dict) and _human_review_visible_for_request(r, request)
    ]
    _reconcile_resolved_human_review_runtimes(reviews)

    if notices_only:
        status = "pending_review"
    if status:
        status_lower = status.lower()
        reviews = [
            r for r in reviews if str(r.get("status", "")).lower() == status_lower
        ]

    if session_id.strip():
        scope_id = session_id.strip()
        descendants = await _list_descendant_sessions_recursive(
            scope_id,
            owner_kwargs=_session_owner_kwargs(_workspace_context_from_request(request)),
            include_side_chats=False,
        )
        scope_ids = {scope_id, *(child.id for child in descendants)}
        reviews = [r for r in reviews if
            str((r.get('review_data') or {}).get('session_id') or '') in scope_ids
            or str((r.get('review_data') or {}).get('parent_session_id') or '') == scope_id]

    if review_id.strip():
        reviews = [r for r in reviews if str(r.get("id") or "") == review_id.strip()]
    if review_identifier.strip():
        reviews = [r for r in reviews if str(r.get("identifier") or "") == review_identifier.strip()]
    ordered = list(reversed(reviews))
    if notices_only:
        # Complete sidebar snapshot after account/session filtering. Never send
        # full tool arguments, attachments or the review history in this view.
        selected = [{
            **{key: r.get(key) for key in ("id", "identifier", "status", "tool_server", "tool_name")},
            # The same short, user-facing reason as the review queue. Do not
            # serialize arbitrary metadata or a multiline report into the bell.
            "reason": r["reason"].strip().partition("\n")[0].strip()[:96] if isinstance(r.get("reason"), str) else "",
            "review_data": {key: (r.get("review_data") or {}).get(key) for key in ("session_id", "parent_session_id", "workspace_id")},
        } for r in ordered]
    else:
        selected = ordered[:safe_limit]

    return {
        "count": len(selected),
        "total": len(reviews),
        "reviews": selected,
    }


@router.post("/api/human-review/submit")
async def submit_human_review(request: HumanReviewSubmitRequest, http_request: Request):
    if auth_required() and current_user_from_request(http_request) is None:
        raise HTTPException(401, "请先登录以提交审核")
    return await _submit_scoped_review(request, _workspace_context_from_request(http_request))


async def _submit_scoped_review(request: HumanReviewSubmitRequest, context, *, internal_goal: bool = False):
    # Tool-specific opt-in filters do not control the mandatory in-process
    # goal queue. This flag cannot be supplied in the public request body.
    config = _load_human_review_config()
    if not internal_goal and not config.get("enabled", False):
        raise HTTPException(400, "Human review is not enabled")

    issue_id = request.issue_id or f"review-{uuid.uuid4().hex[:10]}"
    issue_identifier = (
        request.issue_identifier
        or f"REVIEW-{uuid.uuid4().hex[:12]}"
    )
    now = datetime.utcnow().isoformat() + "Z"
    review_data = dict(request.review_data or {})
    workspace = review_data.get("workspace") or {}
    if not isinstance(workspace, dict):
        raise HTTPException(422, "workspace 必须是对象")
    session_id = str(review_data.get("session_id") or workspace.get("session_id") or "").strip()
    if not session_id:
        raise HTTPException(422, "缺少 session_id，无法确认审核所属工作区")
    session = await SessionManager.get(session_id, **_session_owner_kwargs(context))
    if not session:
        raise HTTPException(404, "审核会话不存在或不属于当前账号")
    if internal_goal:
        from .goal_mode import public_goal
        goal = public_goal(session)
        native = review_data.get("proxy_source") == "goal_tool_execution"
        grant = review_data.get("goal_tool_execution" if native else "goal_computation")
        trigger = "goal_tool_execution" if native else "goal_computation_request"
        limit = grant.get("max_executions" if native else "max_submissions") if isinstance(grant, dict) else None
        if (not goal or goal["status"] != "running" or review_data.get("trigger") != trigger
                or type(limit) is not int or limit != 1 or grant.get("goal_id") != goal["id"]
                or review_data.get("origin_request_id") not in goal.get("run_ids", [])
                or (native != (request.tool_server == "tcode-native"))
                or (not native and review_data.get("proxy_source") != "job_protocol_submit")):
            raise HTTPException(409, "目标或审批范围已变化，操作未执行")
    workdir = _resolve_workdir_from_name_or_path(workdir_name=session.workspace_id, context=context)
    if not session.workdir or not same_resolved_path(session.workdir, workdir):
        raise HTTPException(409, "无法确认会话的工作区目录")
    owner = dict(session_id=session.id, parent_session_id=session.parent_id or "",
                 tenant_id=context.tenant_id, user_id=context.user_id, workspace_id=session.workspace_id)
    for source in (review_data, workspace):
        if any(source.get(k) and source[k] != v for k, v in {**owner, "workdir_name": session.workspace_id}.items()) or any(
            source.get(k) and not same_resolved_path(source[k], workdir) for k in ("workdir", "store_workdir")
        ):
            raise HTTPException(409, "审核归属与当前会话工作区不一致")
    if workspace.get("context_file"):
        try:
            in_workspace = Path(workspace["context_file"]).resolve().is_relative_to(Path(workdir).resolve())
        except (TypeError, ValueError, OSError, RuntimeError):
            in_workspace = False
        if not in_workspace:
            raise HTTPException(409, "审核上下文文件不属于当前工作区")
    review_data.update(owner, workdir=workdir, store_workdir=workdir)
    if workspace:
        review_data["workspace"] = {**workspace, **owner, "workdir": workdir}
    if (
        (request.issue_id and _find_human_review_store_for_update(issue_id=issue_id))
        or (request.issue_identifier and _find_human_review_store_for_update(issue_identifier=issue_identifier))
    ):
        raise HTTPException(409, "审核标识已存在，请使用唯一标识")

    review_record = {
        "id": issue_id,
        "identifier": issue_identifier,
        "tool_server": request.tool_server,
        "tool_name": request.tool_name,
        "tool_args": request.tool_args,
        "reason": request.reason
        or config.get("required_review_tools", {})
        .get(request.tool_server, {})
        .get("reason", "需要人工确认"),
        "review_data": review_data,
        "status": "pending_review",
        "created_at": now,
        "updated_at": now,
        "reviewer": None,
        "reviewed_at": None,
        "comments": None,
    }
    review_record["review_data"]["workspace"] = _normalize_review_workspace(
        review_record, review_record["review_data"]
    )
    review_workspace = review_record["review_data"].get("workspace")
    if isinstance(review_workspace, dict):
        task_id = str(review_workspace.get("task_id", "") or "").strip()
        issue_ref = str(review_workspace.get("issue_identifier", "") or "").strip()
        if not task_id and issue_ref:
            tracker_task = SharedTracker.get_task(
                identifier=issue_ref, workdir=workdir
            )
            if tracker_task:
                task_id = str(tracker_task.get("task_id", "") or "").strip()
                review_workspace["task_id"] = task_id
        if task_id:
            review_record["task_id"] = task_id

    _, created = SharedTracker.create_review(review_record, workdir)
    if not created:
        raise HTTPException(409, "审核标识已存在，请使用唯一标识")

    from .goal_decision import sync_review
    await sync_review(review_record, workdir)

    task_id = str(review_record.get("task_id", "") or "").strip()
    if task_id:
        try:
            SharedTracker.append_event(
                task_id=task_id,
                kind="review_pending",
                source="human_review",
                payload={
                    "review_identifier": issue_identifier,
                    "reason": str(review_record.get("reason", "") or ""),
                },
                workdir=workdir,
            )
        except Exception:
            pass

    return {
        "id": issue_id,
        "identifier": issue_identifier,
        "status": "pending_review",
        "message": "Review submitted successfully",
    }


def _transition_human_review_runtime(
    review: dict[str, Any],
    *,
    status: str,
    phase: str,
    workdir: str,
) -> None:
    review_data = (
        review.get("review_data")
        if isinstance(review.get("review_data"), dict)
        else {}
    )
    TaskRuntimeStore.transition_linked_open(
        [review.get("id"), review.get("identifier")],
        status=status,
        phase=phase,
        source="human_review",
        session_id=str(review_data.get("session_id", "") or "").strip(),
        workdir=workdir or None,
        metadata={"review_decision": str(review.get("status", "") or status)},
    )


def _reconcile_resolved_human_review_runtimes(reviews: list[Any]) -> None:
    groups: dict[tuple[str, str, str, str], set[str]] = {}
    for review in reviews:
        if not isinstance(review, dict):
            continue
        review_status = str(review.get("status", "") or "").strip().lower()
        runtime_status = {
            "approved": "completed",
            "rejected": "cancelled",
        }.get(review_status)
        if not runtime_status:
            continue
        review_data = (
            review.get("review_data")
            if isinstance(review.get("review_data"), dict)
            else {}
        )
        workspace = (
            review_data.get("workspace")
            if isinstance(review_data.get("workspace"), dict)
            else {}
        )
        review_workdir = str(
            review_data.get("store_workdir")
            or review_data.get("workdir")
            or workspace.get("workdir")
            or ""
        ).strip()
        session_id = str(review_data.get("session_id", "") or "").strip()
        references = groups.setdefault(
            (review_workdir, session_id, runtime_status, review_status),
            set(),
        )
        for value in (review.get("id"), review.get("identifier")):
            text = str(value or "").strip()
            if text:
                references.add(text)

    for (workdir, session_id, runtime_status, review_status), references in groups.items():
        TaskRuntimeStore.transition_linked_open(
            references,
            status=runtime_status,
            phase=f"reconciled_{review_status}",
            source="human_review",
            session_id=session_id,
            workdir=workdir or None,
            metadata={"review_decision": review_status},
        )


async def _resume_review_once(saved: dict[str, Any], *, decision: str, workdir: str) -> None:
    if saved.get("status") != decision or saved.get("resume_status") != "queued" or saved.get("resume_result"):
        return
    # Claim before any await or effect; two callbacks may observe the same approval.
    claimed = SharedTracker.patch_review(
        saved["id"], {"resume_status": "running"},
        expected_updated_at=saved["updated_at"], workdir=workdir,
    )
    if claimed is None:
        return
    cancelled = None
    try:
        result = await _resume_session_after_human_review(_hydrate_review_view(claimed), decision=decision)
    except asyncio.CancelledError as exc:
        # No confirmed receipt reached this layer. Resolve the display state
        # without treating cancellation as authority to rerun the approval.
        cancelled = exc
        result = {"started": False, "status": "skipped", "reason": "review_resume_outcome_unknown"}
    except Exception:
        # The execution state may be unknown. Report a failure, never release the claim for replay.
        result = {"status": "failed", "reason": "review_resume_outcome_unknown"}
    updated = SharedTracker.patch_review(
        claimed["id"], {"resume_status": str(result.get("status", "unknown")), "resume_result": result},
        expected_updated_at=claimed["updated_at"], workdir=workdir,
    )
    if cancelled is not None:
        raise cancelled
    if updated is not None:
        view = _hydrate_review_view(updated)
        view["resume_updated_at"] = view["updated_at"]
        await _sync_workflow_human_review_decision(view, decision=decision, workdir=workdir)


async def _apply_review_decision(
    review: dict[str, Any], workdir: str, *, decision: str,
    changes: dict[str, Any], resume_requested: bool,
) -> tuple[dict[str, Any], dict[str, Any]]:
    workflow = workflow_runtime.is_workflow_confirmation_review(review)
    should_resume = workflow or resume_requested
    saved = SharedTracker.patch_review(
        review["id"], {
            **changes, "status": decision, "reviewer": "human",
            "resume_status": "queued" if should_resume else "not_requested",
        },
        expected_updated_at=review["updated_at"], workdir=workdir,
    )
    if saved is None:
        raise HTTPException(409, "审核记录已变化，请刷新后重试")
    saved = _hydrate_review_view(saved)
    saved["resume_updated_at"] = saved["updated_at"]
    _transition_human_review_runtime(
        saved, status="completed" if decision == "approved" else "cancelled", phase=decision, workdir=workdir,
    )

    from .goal_decision import sync_review
    await sync_review(saved, workdir)

    def record_resume(result: dict[str, Any]) -> dict[str, Any] | None:
        updated = SharedTracker.patch_review(
            saved["id"], {"resume_status": str(result.get("status", "unknown")), "resume_result": result},
            expected_updated_at=saved["updated_at"], workdir=workdir,
        )
        if updated is not None:
            updated = _hydrate_review_view(updated)
            updated["resume_updated_at"] = updated["updated_at"]
        return updated

    if workflow:
        run = await _sync_workflow_human_review_decision(saved, decision=decision, workdir=workdir)
        saved = record_resume({
            "status": "completed" if run else "failed",
            "workflow_run_id": str(getattr(run, "run_id", "") or ""),
            "workflow_status": str(getattr(run, "status", "") or ""),
        }) or saved
    elif should_resume:
        asyncio.create_task(_resume_review_once(saved, decision=decision, workdir=workdir))

    resume: dict[str, Any] = {"requested": should_resume, "status": saved["resume_status"]}
    if should_resume:
        resume["session_id"] = str((saved.get("review_data") or {}).get("session_id") or "")
    return saved, resume


@router.post("/api/human-review/approve")
async def approve_human_review(
    payload: HumanReviewApproveRequest,
    request: Request,
):
    issue_id = (payload.issue_id or "").strip()
    issue_identifier = (payload.issue_identifier or "").strip()
    if not issue_id and not issue_identifier:
        raise HTTPException(400, "id or identifier is required")

    review_store_workdir, target_review = _find_review_for_request(issue_id, issue_identifier, request)

    _require_pending_version(target_review, payload.expected_updated_at)

    now = datetime.utcnow().isoformat() + "Z"
    approved_override = (
        payload.approved_tool_args_override
        if isinstance(payload.approved_tool_args_override, dict)
        and payload.approved_tool_args_override
        else None
    )
    has_feedback = bool(
        str(payload.comments or "").strip()
        or str(payload.resume_instruction or "").strip()
    )
    if payload.apply_feedback_before_execution is None:
        has_revision_guidance = bool(str(payload.resume_instruction or "").strip())
    else:
        has_revision_guidance = bool(
            payload.apply_feedback_before_execution and has_feedback
        )
    from ..research.experiment_rounds import is_round_review
    review_data = target_review.get("review_data") or {}
    if is_round_review(review_data) and ("boltz_research" in review_data
                                         or not isinstance(review_data.get("experiment_run"), dict)):
        raise HTTPException(409, "实验审批缺少工具或输入版本，请核对原回执后重新申请。")
    if "experiment_run" in review_data and approved_override and approved_override != target_review.get("tool_args"):
        raise HTTPException(409, "实验参数已变化，请重新生成预览并审批。")
    if approved_override:
        execution_disposition = "execute_override"
    elif has_revision_guidance:
        execution_disposition = "revise_before_execute"
    else:
        execution_disposition = "execute_original"

    resume_requested = payload.resume_after_approval is not False
    target_review, resume_state = await _apply_review_decision(
        target_review, review_store_workdir, decision="approved", resume_requested=resume_requested,
        changes={
            "reviewed_at": now,
            "comments": payload.comments,
            "approved_tool_args_override": approved_override,
            "resume_instruction": payload.resume_instruction,
            "execution_disposition": execution_disposition,
        },
    )

    review_workspace = (
        (target_review.get("review_data") or {}).get("workspace")
        if isinstance(target_review.get("review_data"), dict)
        else {}
    )
    task_id = str(
        (review_workspace or {}).get("task_id")
        or target_review.get("task_id")
        or ""
    ).strip()
    if task_id:
        review_decision = {
            "status": "approved",
            "review_identifier": str(target_review.get("identifier", "") or ""),
            "comments": str(payload.comments or ""),
            "resume_instruction": str(payload.resume_instruction or ""),
            "execution_disposition": execution_disposition,
            "override_applied": bool(approved_override),
            "resume_requested": resume_requested,
            "resume_status": str(resume_state.get("status", "") or ""),
            "reviewed_at": now,
        }
        try:
            SharedTracker.patch_task(
                task_id=task_id,
                workspace_patch={
                    "review_lineage": {
                        "identifier": str(target_review.get("identifier", "") or ""),
                        "status": "approved",
                        "reason": str(target_review.get("reason", "") or ""),
                        "reviewed_at": now,
                        "resume_status": str(resume_state.get("status", "") or ""),
                        "execution_disposition": execution_disposition,
                    },
                    "review_decision": review_decision,
                    "action_policy": build_action_policy(
                        lifecycle_status=str((review_workspace or {}).get("status", "") or "review_pending"),
                        job_id=str((review_workspace or {}).get("job_id", "") or ""),
                        has_submit_input=bool((review_workspace or {}).get("input_snapshot")),
                        resume_supported=bool((review_workspace or {}).get("resume_supported", False)),
                        resume_command=str((review_workspace or {}).get("resume_command", "") or ""),
                        review_status="approved",
                    ),
                },
                metadata_patch={"review_decision": review_decision},
                event_kind="review_approved",
                source="human_review",
                workdir=review_store_workdir,
            )
        except Exception:
            pass

    return {
        "status": "approved",
        "review": target_review,
        "message": "Review approved",
        "resume": resume_state,
    }


@router.post("/api/human-review/reject")
async def reject_human_review(
    payload: HumanReviewRejectRequest,
    request: Request,
):
    issue_id = (payload.issue_id or "").strip()
    issue_identifier = (payload.issue_identifier or "").strip()
    if not issue_id and not issue_identifier:
        raise HTTPException(400, "id or identifier is required")

    if not payload.reason:
        raise HTTPException(400, "rejection reason is required")

    review_store_workdir, target_review = _find_review_for_request(issue_id, issue_identifier, request)

    _require_pending_version(target_review, payload.expected_updated_at)

    now = datetime.utcnow().isoformat() + "Z"
    resume_requested = payload.resume_after_rejection is not False
    target_review, resume_state = await _apply_review_decision(
        target_review, review_store_workdir, decision="rejected", resume_requested=resume_requested,
        changes={
            "reviewed_at": now,
            "comments": payload.comments,
            "rejection_reason": payload.reason,
            "resume_instruction": payload.resume_instruction,
        },
    )

    review_workspace = (
        (target_review.get("review_data") or {}).get("workspace")
        if isinstance(target_review.get("review_data"), dict)
        else {}
    )
    task_id = str(
        (review_workspace or {}).get("task_id")
        or target_review.get("task_id")
        or ""
    ).strip()
    if task_id:
        review_decision = {
            "status": "rejected",
            "review_identifier": str(target_review.get("identifier", "") or ""),
            "reason": str(payload.reason or ""),
            "comments": str(payload.comments or ""),
            "resume_instruction": str(payload.resume_instruction or ""),
            "resume_requested": resume_requested,
            "resume_status": str(resume_state.get("status", "") or ""),
            "reviewed_at": now,
        }
        try:
            SharedTracker.patch_task(
                task_id=task_id,
                status="cancelled",
                workspace_patch={
                    "review_lineage": {
                        "identifier": str(target_review.get("identifier", "") or ""),
                        "status": "rejected",
                        "reason": str(target_review.get("reason", "") or ""),
                        "reviewed_at": now,
                        "resume_status": str(resume_state.get("status", "") or ""),
                    },
                    "review_decision": review_decision,
                    "status": "cancelled",
                    "issue_state": "cancelled",
                    "lifecycle_status": "cancelled",
                    "action_policy": build_action_policy(
                        lifecycle_status="cancelled",
                        job_id=str((review_workspace or {}).get("job_id", "") or ""),
                        has_submit_input=bool((review_workspace or {}).get("input_snapshot")),
                        review_status="rejected",
                    ),
                },
                metadata_patch={"review_decision": review_decision},
                event_kind="review_rejected",
                source="human_review",
                error_summary=str(payload.reason or ""),
                workdir=review_store_workdir,
            )
        except Exception:
            pass

    return {
        "status": "rejected",
        "review": target_review,
        "message": "Review rejected",
        "resume": resume_state,
    }


@router.post("/api/human-review/delete")
async def delete_human_review(
    payload: HumanReviewDeleteRequest,
    request: Request,
):
    issue_id = (payload.issue_id or "").strip()
    issue_identifier = (payload.issue_identifier or "").strip()
    if not issue_id and not issue_identifier:
        raise HTTPException(400, "id or identifier is required")

    review_store_workdir, found_review = _find_review_for_request(issue_id, issue_identifier, request)
    removed = SharedTracker.delete_review(
        review_id=found_review["id"], workdir=review_store_workdir,
        expected_updated_at=found_review["updated_at"],
    )
    if removed is None:
        raise HTTPException(409, "审核记录已变化，请刷新后重试")
    removed = _hydrate_review_view(removed)
    _transition_human_review_runtime(
        removed,
        status="cancelled",
        phase="deleted",
        workdir=review_store_workdir,
    )

    from .goal_decision import sync_review
    await sync_review(removed, review_store_workdir, deleted=True)
    return {
        "status": "deleted",
        "message": "Review deleted",
        "review": removed,
    }


def _check_input_params(tool_args: dict, conditions: dict) -> tuple[bool, str]:
    """Check if input parameters match review conditions"""
    for param, condition in conditions.items():
        if param in tool_args:
            op = condition.get("operator", "eq")
            threshold = condition.get("value")
            value = tool_args[param]

            if op == "gt" and isinstance(value, (int, float)) and value > threshold:
                return True, f"parameter_{param}_exceeds_threshold"
            elif op == "lt" and isinstance(value, (int, float)) and value < threshold:
                return True, f"parameter_{param}_below_threshold"
            elif op == "gte" and isinstance(value, (int, float)) and value >= threshold:
                return True, f"parameter_{param}_gte_threshold"
            elif op == "lte" and isinstance(value, (int, float)) and value <= threshold:
                return True, f"parameter_{param}_lte_threshold"
            elif op == "eq" and str(value) == str(threshold):
                return True, f"parameter_{param}_equals_{threshold}"
            elif op == "neq" and str(value) != str(threshold):
                return True, f"parameter_{param}_not_equals_{threshold}"
    return False, ""


def _check_output_result(output: str, conditions: dict) -> tuple[bool, str]:
    """Check if tool output matches review conditions"""
    for field, condition in conditions.items():
        op = condition.get("operator", "contains")
        threshold = condition.get("value")

        if field == "output_contains" and op == "contains":
            if str(threshold) in output:
                return True, f"output_contains_{threshold}"
        elif field == "output_length" and isinstance(threshold, (int, float)):
            if op == "gt" and len(output) > threshold:
                return True, f"output_length_exceeds_{threshold}"
            elif op == "lt" and len(output) < threshold:
                return True, f"output_length_below_{threshold}"
        elif field == "output_matches" and op == "regex":
            import re

            if re.search(str(threshold), output):
                return True, "output_matches_regex"
    return False, ""


@router.post("/api/human-review/check-required")
async def check_human_review_required(payload: dict[str, Any], request: Request):
    """Check if a tool call requires human review based on config and auto-rules"""
    config = _load_human_review_config()
    if not config.get("enabled", False):
        return {"requires_review": False, "reason": "human_review_disabled"}
    allowed_workdir_root = ""
    if auth_required():
        allowed_workdir_root = _user_workdirs_root(
            _workspace_context_from_request(request)
        ).as_posix()
    return _evaluate_human_review(payload, config, allowed_workdir_root=allowed_workdir_root)


def _evaluate_human_review(payload, config, *, allowed_workdir_root):
    if not config.get("enabled", False):
        return {"requires_review": False, "reason": "human_review_disabled"}
    tool_server = str(payload.get("tool_server", "")).strip().lower()
    tool_name = str(payload.get("tool_name", "")).strip()
    tool_args = payload.get("tool_args", {})
    user_message = str(payload.get("user_message", "") or "").lower()
    tool_output = str(payload.get("tool_output", "") or "")

    # An approved async action is executed by its review handler. It is
    # not a reusable grant to enqueue another job with the same inputs.
    approved = None if payload.get("async_admission") is True else _has_approved_review_for_call(
        tool_server,
        tool_name,
        tool_args,
        allowed_workdir_root=allowed_workdir_root,
    )
    if approved is not None:
        approved_override = approved.get("approved_tool_args_override")
        if not isinstance(approved_override, dict):
            approved_override = None
        return {
            "requires_review": False,
            "reason": "approved_review_reused",
            "trigger": "approved_review_match",
            "approved_review_identifier": str(approved.get("identifier", "") or ""),
            "approved_comments": str(approved.get("comments", "") or ""),
            "approved_tool_args_override": approved_override,
        }

    required_tools = config.get("required_review_tools", {})
    auto_rules = config.get("auto_review_rules", {})
    output_rules = config.get("output_based_review", {})

    # Check 1: Input parameter based review
    if tool_server in required_tools:
        tool_config = required_tools[tool_server]
        if tool_name in tool_config.get("tools", []):
            auto_conditions = tool_config.get("auto_review_conditions", {})

            if auto_conditions:
                condition_args = tool_args
                if isinstance(tool_args, dict) and set(tool_args) == {"input_config"} and isinstance(tool_args["input_config"], dict):
                    condition_args = tool_args["input_config"]
                match, trigger = _check_input_params(condition_args, auto_conditions)
                if match:
                    return {
                        "requires_review": True,
                        "reason": tool_config.get("reason", "需要人工确认"),
                        "trigger": trigger,
                        "check_type": "input_param",
                    }
            else:
                return {
                    "requires_review": True,
                    "reason": tool_config.get("reason", "需要人工确认"),
                    "trigger": "tool_in_required_list",
                    "check_type": "input_param",
                }

    # Check 2: Output based review
    if output_rules.get("enabled", False) and tool_output:
        output_tool_rules = output_rules.get("rules", {})
        if tool_server in output_tool_rules:
            tool_rule = output_tool_rules[tool_server]
            if tool_name in tool_rule.get("tools", []):
                conditions = tool_rule.get("conditions", {})
                match, trigger = _check_output_result(tool_output, conditions)
                if match:
                    return {
                        "requires_review": True,
                        "reason": "输出结果需要人工确认",
                        "trigger": trigger,
                        "check_type": "output_result",
                    }

    # The host sets this scope when admitting a routed MCP computation.
    # Native operations with their own approval still use the explicit rules below.
    if (payload.get("async_admission") is True and payload.get("routed_submission") is True
            and config.get("review_routed_submissions", False) is not False):
        return {"requires_review": True, "reason": "请核对本次异步任务的目标、输入和参数。",
                "trigger": "routed_submission", "check_type": "submission"}

    # Check 3: User request keywords
    if auto_rules.get("user_request_keywords", {}).get("enabled", False):
        keywords = auto_rules["user_request_keywords"].get("keywords", [])
        for keyword in keywords:
            if keyword.lower() in user_message:
                return {
                    "requires_review": True,
                    "reason": f"User message contains review keyword: {keyword}",
                    "trigger": "user_keyword_match",
                    "check_type": "user_keyword",
                }

    return {"requires_review": False, "reason": "no_review_required"}
