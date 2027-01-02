"""Chat cancellation, guidance queues and interaction replies.

Routes retain their original paths and are registered by app.py.
"""

import asyncio
import hashlib
import json
import os
import uuid
from typing import Any, Optional, Literal

from pydantic import BaseModel, Field

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from ..runtime.capacity import ExecutionCapacityController
from ..runtime.gateway import guidance_mode_for_runtime, run_coordinator
from ..runtime.guidance import (
    EXTERNAL_RESTART_CANCELLING,
    EXTERNAL_RESTART_READY,
    GuidanceItem,
    GuidanceMode,
    GuidanceStaleTurn,
    GuidanceStatus,
    GuidanceSupersedeConflict,
    GuidanceVersionConflict,
    OwnerScope,
)
from ..runtime.guidance import (
    GuidanceNotCancellable as GuidanceV2NotCancellable,
)
from ..runtime.guidance import (
    GuidanceNotFound as GuidanceV2NotFound,
)
from ..runtime.guidance import (
    GuidanceQueueFull as GuidanceV2QueueFull,
)
from ..runtime.guidance_store import GuidanceSQLiteStore
from ..runtime.interaction_store import (
    InteractionConflictError,
    InteractionNotFoundError,
)
from ..runtime.telemetry import TelemetryGateway
from ..session.manager import Session, SessionManager
from ..task.outcome_contract import OutcomeContract
from ..task.outcome_revision import (
    OutcomeContractRevisionPlanner,
    invalidate_superseded_message_verifications,
)
from ..team.coordinator import (
    cancel_team_background_tasks,
    cancel_worker_task,
    worker_task_active,
)
from . import agui_api, harness_api
from .message_resources import (
    _build_message_resource_context,
)
from ._shared import (
    _ChildTurn,
    _guidance_child_turn,
    _guidance_worker_in_scope,
    _require_child_turn,
    _cancel_descendant_sessions,
    _cancel_runtime_subtree_for_interrupt_guidance,
    _chat_runtime_status_async,
    _chat_runtime_status_payload,
    _direct_session_turn_active,
    _ensure_session_guidance_drain_v2,
    _guidance_store_workdir,
    _list_descendant_sessions_recursive,
    _merge_resource_context,
    _migrate_session_guidance_v2,
    _notify_parent_sessions_of_subagent_interrupt,
    _workflow_background_task_active,
)
from .workspace_scope import (
    _resolve_session_workdir,
    _runtime_session_matches_context,
    _session_owner_kwargs,
    _session_owner_kwargs_from_session,
    _workspace_context_from_request,
)
from .site_identity import is_admin as site_admin
from .stream_activity import ReplyWait
from .auth import auth_required, require_current_user
from .guidance_runtime import guidance_runtime
from .input_limits import ChatInputLimitError, validate_chat_message
from .schemas import ChatGuideRequest, PermissionReplyRequest, QuestionReplyRequest
from .state import ServerState

router = APIRouter()


def _require_current_native_guidance_turn(item: GuidanceItem) -> None:
    if item.runtime_id != "tcode-native":
        return
    task = ServerState.get_turn_task(item.session_id)
    engine = getattr(ServerState.agents.get(item.session_id), "_engine", None)
    if (task is None or task.done() or not item.target_turn_id
            or item.target_turn_id != getattr(engine, "_active_guidance_turn_id", None)):
        raise GuidanceStaleTurn("the turn targeted by guidance is no longer active")


async def _cancel_bound_external_guidance(item: GuidanceItem) -> None:
    owner_key = f"{item.tenant_id}:{item.user_id}"
    active = await asyncio.to_thread(run_coordinator.store.active_for_session, owner_key, item.session_id)
    if (not item.source_run_id or not active or active["run_id"] != item.source_run_id
            or not await run_coordinator.cancel(
                owner_key=owner_key, session_id=item.session_id, run_id=item.source_run_id,
            )):
        raise GuidanceStaleTurn("the external run targeted by guidance is no longer active")


async def _cancel_classified_guidance(item: GuidanceItem, *, session_owner: dict[str, str]) -> None:
    if item.runtime_id != "tcode-native":
        # External guidance is bound to one durable run, not every task in the session.
        await _cancel_bound_external_guidance(item)
        return
    _require_current_native_guidance_turn(item)
    if item.descendant_policy == "cancel_all":
        await _cancel_runtime_subtree_for_interrupt_guidance(
            item.session_id, clear_guidance=False, owner_kwargs=session_owner,
            ensure_current=lambda: _require_current_native_guidance_turn(item),
        )
    # clear_guidance=False does not suspend between this check and cancellation.
    _require_current_native_guidance_turn(item)
    await ServerState.cancel_session(item.session_id, clear_guidance=False)


async def _mark_guidance_child_superseded(
    item: GuidanceItem, descendant_id: str, *,
    expected_turn: _ChildTurn, session_owner: dict[str, str],
) -> None:
    def mark(child: Session) -> None:
        # Run inside the session mutation lock, after any wait for fresher state.
        _require_current_native_guidance_turn(item)
        metadata = dict(child.metadata or {})
        delegation = metadata.get("delegation_scope") or {}
        if ((delegation.get("parent_session_id") or child.parent_id) == item.session_id
                and delegation.get("parent_turn_id") not in (None, "", item.target_turn_id)):
            raise GuidanceStaleTurn("the child now belongs to a different parent turn")
        _require_child_turn(child, expected_turn)
        child.metadata = {**metadata, "superseded_context": True, "superseded_by_guidance_id": item.id}

    await SessionManager.mutate(descendant_id, mark, **session_owner)


def _observed_site_turn(request, persisted, expected=None):
    """Only act on the exact, personal turn visible when the user clicked."""
    if not getattr(request.state, "site_principal", None):
        return ""
    from .site_history import private
    if persisted is None or not private(persisted):
        raise HTTPException(404, "Session not found")
    sid = persisted.id
    runtime = ServerState.sessions.get(sid)
    if runtime is not None and (not isinstance(runtime, dict) or any(
        runtime.get(key) != getattr(persisted, key) for key in ("tenant_id", "user_id", "workspace_id")
    )):
        raise HTTPException(404, "Session not found")
    if runtime and runtime.get("cloud_owner"):
        from .cloud_turns import account_may_answer
        if not account_may_answer(request.state.site_principal, sid):
            raise HTTPException(403, "请使用发起会话的官方账号")
    task = ServerState.get_turn_task(sid)
    engine = getattr(ServerState.agents.get(sid), "_engine", None)
    live = str(getattr(engine, "_active_guidance_turn_id", "") or "") if (
        runtime is not None and task and not task.done()
    ) else ""
    if expected is not None and (not live or live != expected):
        raise HTTPException(409, "该回合已结束或尚未就绪，请核对当前任务")
    return live


@router.post("/api/chat/stop-reply")
async def stop_reply(request: Request, session_id: str, reply_id: str):
    """A narrow stop cannot fall through to the older, broader cancel route."""
    context = _workspace_context_from_request(request)
    session = await SessionManager.get(session_id, **_session_owner_kwargs(context))
    if session is None or SessionManager.is_archived_session(session):
        raise HTTPException(404, "Session not found")
    _observed_site_turn(request, session)
    if not ReplyWait.stop(session, reply_id):
        raise HTTPException(409, "这次回复已经结束或发生变化，请核对当前会话")
    return {"status": "stopping", "session_id": session_id, "reply_id": reply_id}


@router.post("/api/chat/cancel")
async def cancel_chat(
    request: Request,
    session_id: str = Query(...),
    notify_parent: bool = Query(False),
    auto_replan: bool = Query(False),
    controller_session_id: str = Query(""),
    clear_guidance: bool = Query(False),
    preserve_paused: bool = False,
    target_turn_id: str = Query(''),
):
    workspace_context = _workspace_context_from_request(request)
    request_owner = _session_owner_kwargs(workspace_context)
    persisted = await SessionManager.get(session_id, **request_owner)
    runtime = ServerState.sessions.get(session_id)
    runtime_matches = isinstance(runtime, dict) and _runtime_session_matches_context(
        runtime, workspace_context
    )
    if persisted is None and not runtime_matches:
        raise HTTPException(404, "Session not found")
    session_owner = (
        _session_owner_kwargs_from_session(persisted)
        if persisted is not None
        else _session_owner_kwargs(workspace_context, include_workspace=True)
    )
    _observed_site_turn(request, persisted)
    runtime_before = _chat_runtime_status_payload(session_id)
    was_busy = bool(
        runtime_before.get("running")
        or runtime_before.get("pending_guidance_count", 0)
        or runtime_before.get("guidance_worker_active")
    )
    # Stop the foreground turn before slower descendant/team cleanup.  The old
    # order left the model free to start more tools while the HTTP request spent
    # several seconds walking the collaboration tree.
    _observed_site_turn(request, persisted, target_turn_id)
    ServerState.mark_session_cancelled(session_id)
    from .browser_live_api import cancel_browser_read
    cancel_browser_read((*(
        str(session_owner.get(key) or "") for key in ("tenant_id", "user_id", "workspace_id")
    ), session_id))
    from .site_history import basic_project_reads
    foreground = bool(getattr(request.state, "site_principal", None)) and basic_project_reads()
    await ServerState.cancel_session(
        session_id, clear_guidance=clear_guidance or foreground,
        preserve_paused=preserve_paused and not getattr(request.state, "site_principal", None),
    )
    if foreground:
        # Stopping a text turn must neither start a background runtime nor
        # cancel an independently accepted Job Protocol task.
        return {"status": "cancelled", "session_id": session_id,
                "cancelled_descendant_session_ids": [], "cancelled_worker_task": False,
                "cancelled_harness_run": False, "cancelled_team_task_details": {},
                **(await _chat_runtime_status_async(session_id))}
    cancelled_team_task_details: dict[str, dict[str, Any]] = {}
    cancelled_worker_task = cancel_worker_task(session_id)
    cancelled_harness_run = await run_coordinator.cancel_active(
        owner_key=f"{workspace_context.tenant_id}:{workspace_context.user_id}",
        session_id=session_id,
    )

    for team_session_id in [session_id] + [
        session.id
        for session in await _list_descendant_sessions_recursive(
            session_id,
            owner_kwargs=session_owner,
            include_side_chats=False,
        )
    ]:
        cancelled = await cancel_team_background_tasks(team_session_id)
        if cancelled.get("cancelled_worker_session_ids") or cancelled.get("cancelled_auxiliary_tasks"):
            cancelled_team_task_details[team_session_id] = cancelled

    cancelled_descendant_session_ids = await _cancel_descendant_sessions(
        session_id,
        clear_guidance=clear_guidance,
        owner_kwargs=session_owner,
    )

    extra: dict[str, Any] = {}
    if (
        notify_parent
        and was_busy
        and persisted is not None
        and str(getattr(persisted, "parent_id", "") or "").strip()
    ):
        extra = await _notify_parent_sessions_of_subagent_interrupt(
            persisted,
            controller_session_id=str(controller_session_id or "").strip(),
            auto_replan=bool(auto_replan),
            owner_kwargs=session_owner,
        )

    return {
        "status": "cancelled",
        "session_id": session_id,
        "cancelled_descendant_session_ids": cancelled_descendant_session_ids,
        "cancelled_worker_task": cancelled_worker_task,
        "cancelled_harness_run": cancelled_harness_run,
        "cancelled_team_task_details": cancelled_team_task_details,
        **(await _chat_runtime_status_async(session_id)),
        **extra,
    }


async def _guide_chat_v2(
    *,
    expected_queue_turn: str = "",
    foreground_run: str = "",
    payload: ChatGuideRequest,
    message: str,
    persisted: Session,
    runtime: Optional[dict[str, Any]],
    session_owner: dict[str, str],
    promote_version: Optional[int] = None,
    start_if_idle: bool = True,
    desktop_user_queue: bool = False,
    side_chat_source: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    await _migrate_session_guidance_v2(persisted)
    guidance_workdir = _guidance_store_workdir()
    owner_scope = OwnerScope(
        tenant_id=str(getattr(persisted, "tenant_id", "") or "").strip(),
        user_id=str(getattr(persisted, "user_id", "") or "").strip(),
        workspace_id=str(getattr(persisted, "workspace_id", "") or "").strip(),
    )
    requested_mode = GuidanceMode(
        str(payload.mode or ("steer" if bool(payload.interrupt) else "queue"))
    )
    harness_state = harness_api.harness_handoff_store.get_state(
        owner_key=f"{owner_scope.tenant_id}:{owner_scope.user_id}",
        workspace_id=owner_scope.workspace_id,
        session_id=persisted.id,
        session_metadata=dict(getattr(persisted, "metadata", {}) or {}),
    )
    guidance_runtime_id = str(
        harness_state.get("current_runtime_id") or "tcode-native"
    )
    runtime_models = dict(harness_state.get("runtime_models") or {})
    guidance_model_id = str(
        runtime_models.get(guidance_runtime_id)
        or getattr(persisted, "model", "")
        or ""
    ).strip()
    if foreground_run:
        if guidance_runtime_id != "tcode-native":
            raise HTTPException(409, "当前会话不支持追加")
        source_run_id, runtime_guidance_mode = foreground_run, "in_turn"
    else:
        active_harness_run = run_coordinator.store.active_for_session(
            f"{owner_scope.tenant_id}:{owner_scope.user_id}", persisted.id,
        )
        source_run_id = str((active_harness_run or {}).get("run_id") or "").strip()
        runtime_guidance_mode = await guidance_mode_for_runtime(guidance_runtime_id)
    if side_chat_source and (guidance_runtime_id != "tcode-native" or runtime_guidance_mode != "in_turn"
                             or requested_mode is not GuidanceMode.STEER or not payload.target_turn_id):
        raise HTTPException(409, "当前主线程不支持本轮转达")
    if runtime_guidance_mode == "unsupported":
        raise HTTPException(
            409,
            {
                "code": "harness_guidance_unsupported",
                "message": (
                    f"Harness {guidance_runtime_id} does not support Guidance"
                ),
            },
        )
    accepted_request_mode = (
        GuidanceMode.QUEUE
        if requested_mode is GuidanceMode.STEER
        and runtime_guidance_mode == "queue_only"
        else requested_mode
    )
    initial_effect = (
        "downgraded_runtime_queue_only"
        if accepted_request_mode is not requested_mode
        else ""
    )
    restart_turn_steer = bool(
        accepted_request_mode is GuidanceMode.STEER
        and runtime_guidance_mode == "restart_turn"
        and source_run_id
    )
    descendant_policy = str(payload.descendant_policy or "preserve")
    if bool(payload.cancel_descendants):
        descendant_policy = "cancel_all"
    client_request_id = str(payload.client_request_id or uuid.uuid4())
    active_turn = dict((getattr(persisted, "metadata", {}) or {}).get("active_turn") or {})
    received_phase = str(
        active_turn.get("state")
        or ((runtime or {}).get("phase") if isinstance(runtime, dict) else "")
        or ("running" if ServerState.is_running(persisted.id) else "idle")
    )
    # The UI is already running while the native Harness is still registering
    # its turn. Never silently convert an explicit native steer into a new turn.
    native_steer = accepted_request_mode is GuidanceMode.STEER and runtime_guidance_mode == "in_turn"
    preparation_task = ServerState.get_turn_task(persisted.id)
    deadline = asyncio.get_running_loop().time() + 6.0
    try:
        while True:
            try:
                item, duplicate = await asyncio.to_thread(
                    GuidanceSQLiteStore.accept,
                    session_id=persisted.id,
                    owner=owner_scope,
                    client_request_id=client_request_id,
                    target_turn_id=str(payload.target_turn_id or ""),
                    mode=accepted_request_mode,
                    message=message,
                    file_refs=list(payload.file_refs or []),
                    output_format=(
                        dict(payload.output_format)
                        if isinstance(payload.output_format, dict)
                        else None
                    ),
                    outcome_contract=(
                        dict(payload.outcome_contract)
                        if isinstance(payload.outcome_contract, dict)
                        else None
                    ),
                    contract_revision=None,
                    expected_queue_turn=expected_queue_turn,
                    apply_policy=str(payload.apply_policy or "next_safe_point"),
                    descendant_policy=descendant_policy,
                    supersedes_guidance_id=str(payload.supersedes_guidance_id or ""),
                    received_phase=received_phase,
                    workdir=guidance_workdir,
                    runtime_id=guidance_runtime_id,
                    model_id=guidance_model_id,
                    harness_switch_version=int(harness_state.get("switch_version") or 0),
                    source_run_id=source_run_id,
                    allow_unbound_steer=restart_turn_steer,
                    initial_effect=initial_effect,
                    require_active_steer=native_steer,
                    desktop_user_queue=desktop_user_queue,
                    side_chat_source=side_chat_source,
                    # Foreground-only guidance is text for the current agent.
                    # It cannot revise contracts or trigger a descendant worker.
                    classify_steer=not foreground_run,
                    promote_version=promote_version,
                )
                break
            except GuidanceStaleTurn:
                if (
                    not native_steer
                    or payload.target_turn_id
                    or (preparation_task is not None and ServerState.get_turn_task(persisted.id) is not preparation_task)
                    or asyncio.get_running_loop().time() >= deadline
                ):
                    raise
                preparation_task = ServerState.get_turn_task(persisted.id)
                await asyncio.sleep(0.15)
    except GuidanceV2NotFound as exc:
        raise HTTPException(404, {"code": exc.code, "message": str(exc)}) from exc
    except GuidanceStaleTurn as exc:
        raise HTTPException(409, {
            "code": exc.code,
            "message": "当前回合还未就绪或已经结束，请稍后重试，或选择排队。",
        }) from exc
    except GuidanceSupersedeConflict as exc:
        raise HTTPException(409, {"code": exc.code, "message": str(exc)}) from exc
    except GuidanceV2QueueFull as exc:
        raise HTTPException(
            429,
            {"code": exc.code, "message": str(exc)},
            headers={"Retry-After": "1"},
        ) from exc
    except ValueError as exc:
        raise HTTPException(422, {"code": "invalid_guidance", "message": str(exc)}) from exc

    if duplicate and expected_queue_turn and (
        item.message != message or item.mode is not requested_mode
        or (foreground_run and item.source_run_id != foreground_run)
        or (requested_mode is GuidanceMode.STEER and item.target_turn_id != expected_queue_turn)
    ):
        raise HTTPException(409, "此追加请求已被其他内容或回合使用")
    if not foreground_run:
        guidance_runtime.ensure_workdir(guidance_workdir)
    TelemetryGateway.emit(
        "guidance.accept",
        {
            "mode": item.mode.value,
            "requested_mode": requested_mode.value,
            "result": "duplicate" if duplicate else "accepted",
            "status": item.status.value,
            "downgraded": item.mode is not requested_mode,
        },
        tenant_id=owner_scope.tenant_id,
        user_id=owner_scope.user_id,
        workspace_id=owner_scope.workspace_id,
        session_id=item.session_id,
        request_id=client_request_id,
    )

    async def _classify_guidance(
        classified_item,
    ) -> tuple[Optional[dict[str, Any]], Optional[dict[str, Any]], str]:
        active_agent = ServerState.agents.get(classified_item.session_id)
        descendant_sessions = await _list_descendant_sessions_recursive(
            classified_item.session_id,
            owner_kwargs=session_owner,
        )
        active_descendants: list[dict[str, Any]] = []
        for descendant in descendant_sessions:
            descendant_id = str(getattr(descendant, "id", "") or "").strip()
            if not descendant_id:
                continue
            if not (
                _direct_session_turn_active(descendant_id)
                or _workflow_background_task_active(descendant_id)
                or worker_task_active(descendant_id)
            ):
                continue
            delegation_scope = dict(
                (getattr(descendant, "metadata", {}) or {}).get("delegation_scope")
                or {}
            )
            active_descendants.append(
                {
                    "session_id": descendant_id,
                    "parent_session_id": str(
                        getattr(descendant, "parent_id", "") or ""
                    ),
                    "parent_contract_id": str(
                        delegation_scope.get("parent_contract_id") or ""
                    ),
                    "parent_contract_version": int(
                        delegation_scope.get("parent_contract_version") or 0
                    ),
                    "goal_fingerprint": str(
                        delegation_scope.get("goal_fingerprint") or ""
                    ),
                    "scope_summary": str(
                        delegation_scope.get("scope_summary") or ""
                    )[:1200],
                    "artifact_paths": list(
                        delegation_scope.get("artifact_paths") or []
                    )[:32],
                }
            )
        active_contract = getattr(active_agent, "_active_outcome_contract", None)
        if not isinstance(active_contract, OutcomeContract) and active_agent is not None:
            raw_contract = dict(getattr(active_agent, "_last_outcome_contract", {}) or {})
            if raw_contract:
                try:
                    active_contract = OutcomeContract.compile(
                        str(raw_contract.get("goal") or classified_item.message),
                        supplied=raw_contract,
                    )
                except Exception:
                    active_contract = None
        from .auth import session_result_verification_settings
        verification_settings = await session_result_verification_settings(persisted)
        revision = await OutcomeContractRevisionPlanner.plan(
            active_contract if isinstance(active_contract, OutcomeContract) else None,
            classified_item.message,
            provider=getattr(active_agent, "provider", None) if verification_settings["enabled"] and verification_settings["mode"] != "light" else None,
            proposed_by="user",
            usage_session=persisted,
            conversation_context=(
                list(getattr(active_agent, "messages", []) or [])[-8:]
                if active_agent is not None
                else []
            ),
            active_descendants=active_descendants,
        )
        revision_payload = revision.to_dict(include_contract=False)
        # Relaying a change (e.g. "drop step C") never authorizes the host
        # to abort a running session or its workers.
        if classified_item.side_chat_source and revision.classification == "CANCEL":
            revision_payload.update(needs_user_confirmation=True, approval_required=True, can_apply=False)
            return revision_payload, None, "replan"
        effective_contract = classified_item.outcome_contract
        if effective_contract is None and revision.can_apply and revision.revised_contract is not None:
            effective_contract = revision.revised_contract.to_dict()
        effect = (
            "turn_cancel_requested"
            if str(revision.classification or "").upper() == "CANCEL"
            and not revision.needs_user_confirmation
            else "contract_revised"
            if revision.can_apply
            else "replan"
        )
        if (effect != "turn_cancel_requested" and classified_item.runtime_id != "tcode-native"
                and await guidance_mode_for_runtime(classified_item.runtime_id) == "restart_turn"):
            effect = EXTERNAL_RESTART_CANCELLING
        return revision_payload, effective_contract, effect

    async def _cancel_invalidated_descendants(classified_item) -> list[str]:
        policy = str(classified_item.descendant_policy or "preserve")
        if policy == "cancel_all":
            child_turns: dict[str, _ChildTurn] = {}

            cancelled = await _cancel_runtime_subtree_for_interrupt_guidance(
                classified_item.session_id,
                clear_guidance=False,
                owner_kwargs=session_owner,
                ensure_current=lambda: _require_current_native_guidance_turn(classified_item),
                child_turns=child_turns,
            )
            cancelled_ids = list(
                cancelled.get("cancelled_descendant_session_ids") or []
            )
            for descendant_id in cancelled_ids:
                await _mark_guidance_child_superseded(
                    classified_item, descendant_id,
                    expected_turn=child_turns[descendant_id], session_owner=session_owner,
                )
            return cancelled_ids
        if policy != "cancel_invalidated":
            return []
        if str(
            os.environ.get("TCODE_STEER_DESCENDANT_POLICY_ENABLED", "0") or "0"
        ).strip().lower() not in {"1", "true", "yes", "on"}:
            return []
        revision_payload = dict(classified_item.contract_revision or {})
        impact = dict(revision_payload.get("descendant_impact") or {})
        if not bool(revision_payload.get("can_apply")):
            return []
        try:
            confidence = float(impact.get("confidence") or 0)
        except (TypeError, ValueError):
            confidence = 0.0
        if confidence < 0.85:
            return []
        requested_ids = {
            str(value or "").strip()
            for value in list(impact.get("candidate_session_ids") or [])
            if str(value or "").strip()
        }
        descendants = await _list_descendant_sessions_recursive(
            classified_item.session_id,
            owner_kwargs=session_owner,
        )
        cancelled: list[str] = []
        children = {child.id: child for child in descendants}
        turns = {child.id: _guidance_child_turn(child) for child in descendants}

        for descendant in descendants:
            descendant_id = str(getattr(descendant, "id", "") or "").strip()
            if descendant_id not in requested_ids:
                continue
            delegation_scope = dict(
                (getattr(descendant, "metadata", {}) or {}).get("delegation_scope")
                or {}
            )
            if not delegation_scope:
                continue
            descendant_metadata = dict(getattr(descendant, "metadata", {}) or {})
            if descendant_metadata.get("uncancellable_external_side_effect"):
                continue
            _require_current_native_guidance_turn(classified_item)
            child_turn = turns[descendant_id]
            _require_child_turn(descendant, child_turn)
            cancel_worker_task(descendant_id)
            await cancel_team_background_tasks(
                descendant_id, worker_in_scope=lambda wid: _guidance_worker_in_scope(wid, children, turns),
            )
            _require_current_native_guidance_turn(classified_item)
            _require_child_turn(descendant, child_turn)
            await ServerState.cancel_session(descendant_id, clear_guidance=False)
            await _mark_guidance_child_superseded(
                classified_item, descendant_id, expected_turn=child_turn, session_owner=session_owner,
            )
            cancelled.append(descendant_id)
        return cancelled

    async def _after_guidance_classified(classified_item) -> list[str]:
        if classified_item.runtime_id != "tcode-native":
            if (classified_item.status is GuidanceStatus.PENDING
                    and await guidance_mode_for_runtime(classified_item.runtime_id) == "restart_turn"):
                if classified_item.effect != EXTERNAL_RESTART_READY:
                    raise GuidanceStaleTurn("the original run did not authorize a guidance restart")
                owner_key = f"{classified_item.tenant_id}:{classified_item.user_id}"
                deadline = asyncio.get_running_loop().time() + 5.0
                while asyncio.get_running_loop().time() < deadline:
                    active = await asyncio.to_thread(
                        run_coordinator.store.active_for_session, owner_key, classified_item.session_id,
                    )
                    if active is None:
                        break
                    if active["run_id"] != classified_item.source_run_id:
                        raise GuidanceStaleTurn("a new run replaced the guidance target")
                    await asyncio.sleep(0.05)
                _ensure_session_guidance_drain_v2(classified_item.session_id)
            return []
        _require_current_native_guidance_turn(classified_item)
        # An explicit native cancel handles the full subtree in its cancellation callback.
        cancelled = []
        if not (classified_item.runtime_id == "tcode-native"
                and classified_item.status is GuidanceStatus.APPLYING
                and classified_item.descendant_policy == "cancel_all"):
            cancelled = await _cancel_invalidated_descendants(classified_item)
        return cancelled

    if item.status.value == "classifying":
        guidance_runtime.schedule_classification(
            workdir=guidance_workdir,
            owner=owner_scope,
            classifier=_classify_guidance,
            cancel_turn=lambda classified: _cancel_classified_guidance(classified, session_owner=session_owner),
            post_classify=_after_guidance_classified,
        )
    if start_if_idle and not foreground_run and item.mode is GuidanceMode.QUEUE and not ServerState.is_running(item.session_id):
        if not duplicate:
            ServerState.clear_session_cancelled(item.session_id)
        _ensure_session_guidance_drain_v2(item.session_id)

    counts = await asyncio.to_thread(
        GuidanceSQLiteStore.pending_counts,
        session_id=item.session_id,
        owner=owner_scope,
        workdir=guidance_workdir,
    )
    pending_total = int(counts.get("pending_steer_count", 0)) + int(
        counts.get("pending_queue_count", 0)
    )
    return {
        "status": "duplicate_request" if duplicate else "accepted",
        "session_id": item.session_id,
        "guidance_id": item.id,
        "client_request_id": item.client_request_id,
        "idempotency": "client_provided" if payload.client_request_id else "server_generated",
        "requested_mode": requested_mode.value,
        "accepted_mode": item.mode.value,
        "target_turn_id": item.target_turn_id,
        "sequence": item.sequence,
        "guidance_status": item.status.value,
        "apply_state": (
            "understanding_guidance"
            if item.status.value == "classifying"
            else "queued_for_next_turn" if item.mode is GuidanceMode.QUEUE else "pending"
        ),
        "received_phase": item.received_phase,
        "downgrade_reason": item.effect if item.effect.startswith("downgraded_") else "",
        **_chat_runtime_status_payload(item.session_id),
        "pending_guidance_count": pending_total,
        "pending_guidance_interrupt": bool(counts.get("pending_steer_count", 0)),
        "guidance_worker_active": pending_total > 0,
        **counts,
    }


@router.post("/api/chat/guide")
async def guide_chat(payload: ChatGuideRequest, request: Request):
    session_id = str(payload.session_id or "").strip()
    try:
        message = validate_chat_message(payload.message).strip()
    except ChatInputLimitError as exc:
        raise HTTPException(413, detail=exc.as_websocket_event()) from exc
    if not session_id:
        raise HTTPException(400, "session_id is required")
    if not message:
        raise HTTPException(400, "message is required")

    workspace_context = _workspace_context_from_request(request)
    request_owner = _session_owner_kwargs(workspace_context)
    persisted = await SessionManager.get(session_id, **request_owner)
    runtime = ServerState.sessions.get(session_id)
    if not _runtime_session_matches_context(runtime, workspace_context):
        runtime = None
    if not persisted and not runtime:
        raise HTTPException(404, "Session not found")
    expected_turn = _observed_site_turn(request, persisted, payload.target_turn_id or "")
    from .site_history import basic_project_reads
    foreground_run = ""
    if expected_turn and basic_project_reads():
        foreground_run = (runtime or {}).get("site_chat_run", "")
        if not foreground_run.startswith("site-chat:"):
            raise HTTPException(403, "当前会话未开放追加")
        if (payload.file_refs or payload.output_format or payload.outcome_contract or payload.interrupt
                or payload.cancel_descendants or payload.descendant_policy != "preserve"
                or payload.supersedes_guidance_id or not payload.client_request_id
                or payload.mode not in ("queue", "steer")):
            raise HTTPException(400, "请只追加文字，附件请在下一条消息中发送")
    if persisted is not None and (persisted.metadata or {}).get("side_question"):
        raise HTTPException(409, "侧边聊天不支持追加指导；请中止当前回复或等待结束后发送。")
    session_owner = (
        _session_owner_kwargs_from_session(persisted)
        if persisted is not None
        else _session_owner_kwargs(workspace_context, include_workspace=True)
    )

    session_context = (
        _workspace_context_from_request(
            None,
            tenant_id=str(getattr(persisted, "tenant_id", "") or ""),
            user_id=str(getattr(persisted, "user_id", "") or ""),
            workspace_id=str(getattr(persisted, "workspace_id", "") or ""),
        )
        if persisted is not None
        else workspace_context
    )
    session_workdir = str(
        getattr(persisted, "workdir", "")
        or ((runtime or {}).get("workdir") if isinstance(runtime, dict) else "")
        or await _resolve_session_workdir(session_id, session_context)
    ).strip()
    try:
        incoming_resource_context = None if foreground_run else _build_message_resource_context(
            message,
            session_id=session_id,
            workdir=session_workdir,
            file_refs=payload.file_refs,
            owner=session_context,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if incoming_resource_context:
        persisted_metadata = dict(getattr(persisted, "metadata", {}) or {})
        merged_resource_context = _merge_resource_context(
            (runtime or {}).get("resource_context") if isinstance(runtime, dict) else None,
            persisted_metadata.get("resource_context"),
        )
        merged_resource_context = _merge_resource_context(
            merged_resource_context,
            incoming_resource_context,
        )
        if runtime is None:
            runtime = ServerState.get_or_create_session(
                session_id,
                agent_name=str(getattr(persisted, "agent_name", "") or "build"),
                workdir=session_workdir,
            )
            runtime["tenant_id"] = session_context.tenant_id
            runtime["user_id"] = session_context.user_id
            runtime["workspace_id"] = session_context.workspace_id
        runtime["resource_context"] = dict(merged_resource_context)
        active_agent = ServerState.agents.get(session_id)
        if active_agent is not None:
            active_agent.set_session_resource_context(merged_resource_context)
        if persisted is not None:
            persisted_metadata["resource_context"] = merged_resource_context
            await SessionManager.update(
                session_id,
                **session_owner,
                metadata=persisted_metadata,
            )

    if persisted is None:
        raise HTTPException(
            409,
            {
                "code": "session_not_durable",
                "message": "Session must be persisted before accepting Guidance v2",
            },
        )
    ticket = None
    if request.headers.get("x-tcode-draft-context"):
        from .desktop_drafts import claim_aux, accept_aux
        ticket = await asyncio.to_thread(claim_aux, request, persisted, "guidance", payload.message,
                                         request_id=payload.client_request_id)
    result = await _guide_chat_v2(
        expected_queue_turn=expected_turn,
        foreground_run=foreground_run,
        payload=payload,
        message=message,
        persisted=persisted,
        runtime=runtime,
        session_owner=session_owner,
        desktop_user_queue=getattr(request.state, "desktop_gate", None) is not None,
    )
    if ticket and result.get("client_request_id") == payload.client_request_id:
        await asyncio.to_thread(accept_aux, request, persisted, ticket, result["guidance_id"], result["sequence"])
    return JSONResponse(
        result,
        status_code=200 if result.get("status") == "duplicate_request" else 202,
    )


def _queue_projection(item, request):
    if item.editable_text() and not getattr(request.state, "site_principal", None):
        return dict(item.public_projection(), message=item.message, editable=True)
    return item.public_projection()


class QueueChange(BaseModel):
    action: Literal["edit", "pause", "resume", "steer"]
    versions: dict[str, int] = Field(min_length=1, max_length=1024)
    message: str = ""
    target_turn_id: str = ""


def _editable_turn(sid):
    engine = getattr(ServerState.agents.get(sid), "_engine", None)
    return str(getattr(engine, "_active_guidance_turn_id", "") or "")


@router.patch("/api/chat/guidance/{session_id}")
async def change_chat_queue(session_id: str, payload: QueueChange, request: Request):
    if getattr(request.state, "site_principal", None):
        raise HTTPException(403, "本站不支持修改队列")
    context = _workspace_context_from_request(request)
    saved = await SessionManager.get(session_id, **_session_owner_kwargs(context))
    if not saved or SessionManager.is_archived_session(saved) or (saved.metadata or {}).get("side_question"):
        raise HTTPException(404, "会话不可用")
    scope = OwnerScope(tenant_id=saved.tenant_id, user_id=saved.user_id, workspace_id=saved.workspace_id)
    try:
        message = validate_chat_message(payload.message).strip() if payload.action in ("edit", "steer") else ""
        if payload.action == "steer":
            if len(payload.versions) != 1 or not message:
                raise HTTPException(400, "请选择一条排队消息")
            if not payload.target_turn_id or _editable_turn(session_id) != payload.target_turn_id:
                raise HTTPException(409, "当前轮次已经改变，排队消息未移动")
            key, version = next(iter(payload.versions.items()))
            return await _guide_chat_v2(
                payload=ChatGuideRequest(session_id=session_id, mode="steer", message=message,
                    target_turn_id=payload.target_turn_id, supersedes_guidance_id=key,
                    client_request_id=f"promote-{key}-{version}"),
                message=message, persisted=saved, runtime=ServerState.sessions.get(session_id),
                session_owner=_session_owner_kwargs_from_session(saved), promote_version=version)
        stopped = payload.action == "resume" and ServerState.session_cancelled(session_id)
        if stopped and ServerState.is_running(session_id):
            raise HTTPException(409, "上一轮仍在停止中，请稍后恢复")
        await asyncio.to_thread(GuidanceSQLiteStore.change_queue, session_id=session_id, owner=scope,
                                workdir=_guidance_store_workdir(), versions=payload.versions,
                                action=payload.action, message=message)
    except ChatInputLimitError as exc:
        raise HTTPException(413, "消息过长") from exc
    except (GuidanceVersionConflict, GuidanceV2NotFound) as exc:
        raise HTTPException(409, "队列已变化，请核对后重试") from exc
    except ValueError as exc:
        raise HTTPException(400, "请检查排队消息") from exc
    if payload.action == "resume":
        if stopped and not ServerState.is_running(session_id):
            ServerState.clear_session_cancelled(session_id)
        _ensure_session_guidance_drain_v2(session_id)
    return {"status":"ok"}


@router.get("/api/chat/guidance/{session_id}")
async def chat_guidance_queue(session_id: str, request: Request):
    workspace_context = _workspace_context_from_request(request)
    persisted = await SessionManager.get(
        session_id,
        **_session_owner_kwargs(workspace_context),
    )
    if persisted is None:
        raise HTTPException(404, "Session not found")
    _observed_site_turn(request, persisted)
    await _migrate_session_guidance_v2(persisted)
    owner_scope = OwnerScope(
        tenant_id=str(getattr(persisted, "tenant_id", "") or ""),
        user_id=str(getattr(persisted, "user_id", "") or ""),
        workspace_id=str(getattr(persisted, "workspace_id", "") or ""),
    )
    guidance_workdir = _guidance_store_workdir()
    items = await asyncio.to_thread(
        GuidanceSQLiteStore.list_for_session,
        session_id=session_id,
        owner=owner_scope,
        workdir=guidance_workdir,
        after_sequence=0,
        limit=500,
        prefer_recent=True,
    )
    counts = await asyncio.to_thread(
        GuidanceSQLiteStore.pending_counts,
        session_id=session_id,
        owner=owner_scope,
        workdir=guidance_workdir,
    )
    pending_total = int(counts.get("pending_steer_count", 0)) + int(
        counts.get("pending_queue_count", 0)
    )
    return {
        "status": "ok",
        "session_id": session_id,
        "items": [_queue_projection(item, request) for item in items],
        **(await _chat_runtime_status_async(session_id)),
        "active_turn_id": (_observed_site_turn(request, persisted) if getattr(request.state, "site_principal", None)
                           else _editable_turn(session_id)),
        "reply_id": active.id if (active := ReplyWait.current(persisted)) else "",
        "pending_guidance_count": pending_total,
        "pending_guidance_interrupt": bool(counts.get("pending_steer_count", 0)),
        "guidance_worker_active": pending_total > 0,
        **counts,
    }


@router.get("/api/admin/runtime-capacity")
async def runtime_capacity_status(request: Request):
    """返回不含消息内容的执行积压、拒绝和遥测反压指标。"""

    user = require_current_user(request)
    if auth_required() and not site_admin(user):
        raise HTTPException(403, "Admin or owner role required")
    return {
        "status": "ok",
        "execution": ExecutionCapacityController.current().snapshot(),
        "guidance": await asyncio.to_thread(GuidanceSQLiteStore.queue_snapshot, workdir=_guidance_store_workdir()),
        "telemetry": TelemetryGateway.snapshot(),
    }


@router.delete("/api/chat/guidance/{session_id}/{guidance_id}")
async def delete_chat_guidance(
    session_id: str,
    guidance_id: str,
    request: Request,
    expected_version: int | None = None,
):
    normalized_guidance_id = str(guidance_id or "").strip()
    if not normalized_guidance_id:
        raise HTTPException(400, "guidance_id is required")

    workspace_context = _workspace_context_from_request(request)
    persisted = await SessionManager.get(
        session_id,
        **_session_owner_kwargs(workspace_context),
    )
    if persisted is None:
        raise HTTPException(404, "Session not found")
    _observed_site_turn(request, persisted)
    await _migrate_session_guidance_v2(persisted)
    owner_scope = OwnerScope(
        tenant_id=str(getattr(persisted, "tenant_id", "") or ""),
        user_id=str(getattr(persisted, "user_id", "") or ""),
        workspace_id=str(getattr(persisted, "workspace_id", "") or ""),
    )
    guidance_workdir = _guidance_store_workdir()
    try:
        cancelled = await asyncio.to_thread(
            GuidanceSQLiteStore.cancel_pending,
            guidance_id=normalized_guidance_id,
            expected_version=expected_version,
            session_id=session_id,
            owner=owner_scope,
            workdir=guidance_workdir,
        )
    except GuidanceV2NotFound as exc:
        raise HTTPException(404, {"code": exc.code, "message": str(exc)}) from exc
    except GuidanceVersionConflict as exc:
        raise HTTPException(409, "队列已变化，请核对后重试") from exc
    except GuidanceV2NotCancellable as exc:
        raise HTTPException(409, {"code": exc.code, "message": str(exc)}) from exc
    counts = await asyncio.to_thread(
        GuidanceSQLiteStore.pending_counts,
        session_id=session_id,
        owner=owner_scope,
        workdir=guidance_workdir,
    )
    items = await asyncio.to_thread(
        GuidanceSQLiteStore.list_for_session,
        session_id=session_id,
        owner=owner_scope,
        workdir=guidance_workdir,
        after_sequence=0,
        limit=500,
        prefer_recent=True,
    )
    pending_total = int(counts.get("pending_steer_count", 0)) + int(
        counts.get("pending_queue_count", 0)
    )
    return {
        "status": "cancelled",
        "session_id": session_id,
        "guidance_id": cancelled.id,
        "version": cancelled.version,
        "items": [_queue_projection(item, request) for item in items],
        **(await _chat_runtime_status_async(session_id)),
        "pending_guidance_count": pending_total,
        "pending_guidance_interrupt": bool(counts.get("pending_steer_count", 0)),
        "guidance_worker_active": pending_total > 0,
        **counts,
    }


async def _require_interaction_session(request: Request, session_id: str) -> Any:
    """Authorize the owner before resolving a process-wide pending interaction."""
    context = _workspace_context_from_request(request)
    persisted = await SessionManager.get(session_id, **_session_owner_kwargs(context))
    runtime = ServerState.sessions.get(session_id)
    if persisted is None and not (
        isinstance(runtime, dict) and _runtime_session_matches_context(runtime, context)
    ):
        raise HTTPException(404, "Session not found")
    return context


@router.post("/api/chat/permission")
async def reply_permission(payload: PermissionReplyRequest, request: Request):
    context = await _require_interaction_session(request, payload.session_id)
    response = payload.response.strip().lower()
    if response not in {"once", "always", "reject", "allow"}:
        raise HTTPException(400, "Invalid permission response")

    pending = ServerState.permission_requests.get(payload.session_id, {}).get(payload.request_id) or {}
    if (pending.get("arguments") or {}).get("cloud_suggestion"):
        from .cloud_turns import account_may_answer
        if not account_may_answer(getattr(request.state, "site_principal", None), payload.session_id):
            raise HTTPException(403, "请用发起任务的官方账号处理")
        if response not in ("once", "reject"):
            raise HTTPException(400, "云端文件仅支持单次授权")
    if (pending.get("arguments") or {}).get("site_suggestion"):
        from .desktop_drafts import trusted_window
        trusted_window(request)
        if response not in ("once", "reject"):
            raise HTTPException(400, "仅支持本机单次决定")
    ok = ServerState.resolve_permission_future(
        payload.session_id, payload.request_id, response
    )
    if not ok:
        owner_key = f"{context.tenant_id}:{context.user_id}"
        interaction = agui_api.interaction_store.get(
            payload.request_id, owner_key=owner_key
        )
        if interaction is None or interaction.get("kind") != "permission":
            raise HTTPException(404, "Permission request not found or expired")
        options = interaction.get("request", {}).get("options", [])
        if not options:
            try:
                agui_api.interaction_store.resolve(
                    payload.request_id,
                    owner_key=owner_key,
                    resolution={"decision": "deny" if response == "reject" else "allow"},
                )
            except (InteractionNotFoundError, InteractionConflictError) as exc:
                raise HTTPException(409, str(exc)) from exc
            return {
                "status": "ok",
                "session_id": payload.session_id,
                "request_id": payload.request_id,
            }
        desired_kinds = {
            "once": ("allow_once", "allow"),
            "allow": ("allow_once", "allow"),
            "always": ("allow_always", "allow"),
            "reject": ("reject_once", "reject_always", "reject"),
        }[response]
        option_id = ""
        for desired in desired_kinds:
            match = next(
                (
                    item
                    for item in options
                    if isinstance(item, dict)
                    and (
                        str(item.get("kind") or "").lower() == desired
                        or str(item.get("optionId") or "").lower() == desired
                    )
                ),
                None,
            )
            if match is not None:
                option_id = str(match.get("optionId") or "")
                break
        if not option_id:
            raise HTTPException(409, "Harness did not offer a compatible permission option")
        try:
            agui_api.interaction_store.resolve(
                payload.request_id,
                owner_key=owner_key,
                resolution={"optionId": option_id},
            )
        except (InteractionNotFoundError, InteractionConflictError) as exc:
            raise HTTPException(409, str(exc)) from exc

    return {
        "status": "ok",
        "session_id": payload.session_id,
        "request_id": payload.request_id,
    }


@router.post("/api/chat/question")
async def reply_question(payload: QuestionReplyRequest, request: Request):
    context = await _require_interaction_session(request, payload.session_id)
    if payload.answers is not None or ServerState.pending_question_requests(payload.session_id):
        try:
            resolved = ServerState.resolve_question_group(
                payload.session_id,
                payload.answers if payload.answers is not None else {payload.request_id: payload.answer},
            )
        except LookupError as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {'status': 'ok', 'session_id': payload.session_id, 'request_ids': resolved}
    ok = ServerState.resolve_question_future(
        payload.session_id, payload.request_id, payload.answer
    )
    if not ok:
        try:
            agui_api.interaction_store.resolve(
                payload.request_id,
                owner_key=f"{context.tenant_id}:{context.user_id}",
                resolution={"answer": payload.answer},
            )
        except InteractionNotFoundError as exc:
            raise HTTPException(404, "Question request not found or expired") from exc
        except InteractionConflictError as exc:
            raise HTTPException(409, str(exc)) from exc

    return {
        "status": "ok",
        "session_id": payload.session_id,
        "request_id": payload.request_id,
    }
