"""Project tree for the desktop shell and versioned drafts for the Web editor."""
from __future__ import annotations

import asyncio
import unicodedata
from typing import Annotated, Literal, Union

from fastapi import APIRouter, HTTPException, Request
from pydantic import Field, TypeAdapter, field_validator

from .. import desktop_scope
from ..maintenance.runtime import current
from ..protocol.inference import Strict, decode, digest
from ..session import preflight
from ..session.manager import SessionManager
from . import site_history, site_identity, site_turns, workdirs
from .server_discovery import site
from .site_identity import require
from .state import ServerState
from .session_lifecycle import _SESSION_DELETE_PENDING
from .workspace_scope import _session_for_start

ROOT = "/api/v1/workbench"
router = APIRouter()
Identifier = Annotated[str, Field(min_length=1, max_length=160, pattern=r"^[\w.:-]+$")]
Token = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")]


class Project(Strict):
    workspace_id: Identifier
    generation: int = Field(ge=1)


class NewProject(Strict):
    action: Literal["project"]
    name: str = Field(min_length=1, max_length=100)


class Organize(Strict):
    action: Literal["organize"]
    operation: Literal["rename", "pin", "unpin", "order"]
    projects: list[Project] = Field(min_length=1, max_length=1024)
    label: str | None = Field(default=None, min_length=1, max_length=100)


class ReviewProject(Project):
    action: Literal["review_project"]
    operation: Literal["clear", "trash", "purge"]


class ChangeProject(Project):
    action: Literal["change_project"]
    operation: Literal["clear", "trash", "restore", "purge"]
    confirmed_name: str | None = Field(default=None, min_length=1, max_length=200)
    confirmation_token: str = Field(pattern=r"^[a-f0-9]{64}$")


class NewSession(Project):
    action: Literal["create"]
    operation_id: Token


class FromResult(Project):
    action: Literal["from_result"]
    operation_id: Token
    execution_id: str = Field(pattern=r"^exec-[a-f0-9]{32}$")
    revision: int = Field(ge=1, lt=2**53)


class DirectTools(Strict):
    action: Literal["direct_tools"]


class Storage(Strict):
    action: Literal["storage"]


class ReviewChats(Strict):
    action: Literal["review_chats"]


class RemoveChat(Project):
    action: Literal["remove_chat"]
    session_id: Identifier
    confirmation_token: str = Field(pattern=r"^[a-f0-9]{64}$")


class CleanHistory(Strict):
    action: Literal["clean_history"]
    confirmation_token: str = Field(pattern=r"^[a-f0-9]{64}$")


class Jobs(Strict):
    action: Literal["jobs"]
    after: int = Field(ge=0, lt=2**53)
    limit: int = Field(ge=1, le=100)


class Selection(Project):
    session_id: Identifier


class Attachment(Selection):
    action: Literal["attachment"]
    message_id: Identifier
    name: str = Field(min_length=1, max_length=1024, pattern=r"^[^\\:\x00-\x1f]+$")

    @field_validator("name")
    @classmethod
    def member_name(cls, value):
        # Never join this with a filesystem root. It is an exact manifest key.
        parts = value.split("/")
        if len(parts) > 32 or any(p in ("", ".", "..") or len(p) > 255 for p in parts):
            raise ValueError("invalid member")
        return value


class Draft(Selection):
    action: Literal["draft"]


class Save(Selection):
    action: Literal["save", "clear"]
    draft_id: Token
    operation_id: Token
    revision: int = Field(ge=0)
    text: str = Field(default="", max_length=128000)


class Lookup(Selection):
    action: Literal["decision"]
    operation_id: Token


Command = TypeAdapter(Annotated[Union[Draft, Save, Lookup, NewSession, NewProject, Jobs, DirectTools, Attachment, FromResult,
                                    ReviewProject, ChangeProject, Organize, Storage, CleanHistory, ReviewChats, RemoveChat],
                                Field(discriminator="action")])


def _access(request):
    actor = site_identity.actor(request, web=False)
    if actor.device:
        from . import auth
        with auth._connect() as db:
            require(db.execute("SELECT 1 FROM site_studio_access WHERE device=?", (actor.device,)).fetchone(),
                    403, "请在浏览器重新授权此设备访问工作区")
    return actor


def _identity(actor):
    user = actor.check()
    return dict(instance_id=site().instance, user_id=user.user_id, tenant_id=user.tenant_id,
                device_id=actor.device)


def _owner(user, key):
    return dict(tenant_id=user.tenant_id, user_id=user.user_id, workspace_id=key)


def _verify(user, selected):
    path = workdirs.verified_site_path(user.tenant_id, user.user_id, selected.workspace_id)
    owner = _owner(user, selected.workspace_id)
    try:
        found = desktop_scope.scope(path)
    except (ValueError, OSError):
        raise HTTPException(404) from None
    require(all(found.get(k) == v for k, v in owner.items()) and found["instance"] == site().instance
            and found["generation"] == selected.generation, 409, "项目已变化，请重新选择")
    return workdirs.WorkspaceContext(**owner)


def _item(session):
    running = bool(ServerState.get_turn_task(session.id) or ServerState.get_guidance_task(session.id))
    outcome = site_history.list_outcome(session)
    attention = bool(ServerState.question_requests.get(session.id) or ServerState.permission_requests.get(session.id))
    state = "attention" if attention else "active" if running else (
        "completed" if (outcome or getattr(session, "status", None)) in {"completed", "complete", "succeeded", "success"} else "idle")
    return dict(session_id=session.id, title=site_history.display_title(session), updated=session.last_active_at,
                workspace_id=session.workspace_id, generation=session.metadata["workspace_generation"],
                running=running, state=state, outcome=outcome)


def _project_token(actor, ref, operation, version):
    return digest([site().instance, actor.device, _owner(actor.user, ref.workspace_id),
                   ref.generation, operation, version])[7:]


def _restore_token(actor, ref, state):
    return _project_token(actor, ref, "restore", str(state["updated_at"]))


def _index(actor, sessions, include_deleted):
    user = actor.user
    result, deleted = [], []
    by_project = {}
    for session in sessions:
        if not session.parent_id:
            by_project.setdefault(session.workspace_id, []).append(session)
    # One lifecycle snapshot. Never present the same project as both active and deleted.
    for path, state in workdirs.list_user_workdir_entries(
            str(current().root), tenant_id=user.tenant_id, user_id=user.user_id, include_hidden=include_deleted):
        if include_deleted and state.get("status") in {"purging", "purge_failed"}:
            ref = Project(workspace_id=path.name, generation=state["generation"])
            deleted.append(dict(**ref.model_dump(), name=state.get("display_name") or path.name,
                                folder=workdirs.folder_view(state), status=state["status"]))
            continue
        if include_deleted and state.get("status") == "deleted":
            try:
                ref = Project(workspace_id=path.name, generation=state["generation"])
                desktop_scope.verify_marker(path, state)
            except (ValueError, OSError, KeyError):
                continue
            deleted.append(dict(**ref.model_dump(), name=state.get("display_name") or path.name,
                                folder=workdirs.folder_view(state), confirmation_token=_restore_token(actor, ref, state)))
            continue
        if state.get("status") != "active":
            continue
        try:
            generation = state["generation"]
            _verify(user, Project(workspace_id=path.name, generation=generation))
        except (ValueError, OSError, HTTPException, KeyError):
            continue
        # Recheck bindings after project verification. Only share the filesystem
        # lookup in this projection, never a visibility decision or a prior poll.
        candidates = by_project.get(path.name, ())
        bindings = site_history.read_bindings(s.workdir for s in candidates)
        rows = [_item(s) for s in candidates if s.workspace_id == path.name and not s.parent_id
                and s.id not in _SESSION_DELETE_PENDING and not SessionManager.is_archived_session(s)
                and site_history.private_in_batch(s, bindings) and s.metadata["workspace_generation"] == generation]
        rows.sort(key=lambda item: (-item["updated"], item["session_id"]))
        result.append(dict(workspace_id=path.name, name=state.get("display_name") or path.name,
                           generation=generation, sessions=rows, folder=workdirs.folder_view(state)))
    return result, deleted


@router.get(ROOT, include_in_schema=False)
async def index(request: Request):
    actor = await asyncio.to_thread(_access, request)
    user = actor.user
    sessions = await SessionManager.list(tenant_id=user.tenant_id, user_id=user.user_id)

    def snapshot():
        projects, deleted = _index(actor, sessions, _workspace_granted(actor))
        return dict(**_identity(actor), projects=projects, deleted=deleted)

    return await asyncio.to_thread(snapshot)


def _workspace_granted(actor):
    if not actor.device:
        return False
    from . import auth
    with auth._connect() as db:
        return site_identity.workspace_granted(db, actor.device)


async def _session(actor, selected):
    def verify():
        owner = _verify(actor.check(), selected)
        require(preflight.visible(selected.session_id), 404)
        return owner

    owner = await asyncio.to_thread(verify)
    require(selected.session_id not in _SESSION_DELETE_PENDING, 404)
    # _session_for_start -> SessionManager.get verifies the current journal,
    # owner, generation and private history together, including a live row check.
    session = await _session_for_start(selected.session_id, owner, include_workspace=True)
    require(session and session.id not in _SESSION_DELETE_PENDING and not session.parent_id
            and not SessionManager.is_archived_session(session), 404)
    require(session.metadata["workspace_generation"] == selected.generation, 409)
    return session


def _result_attachment(actor, cmd):
    from .compute.catalog import Rejected
    from .compute.chat import selected_files

    service = getattr(current(), "compute", None)
    require(service and service.enabled and not service.paused, 403)
    try:
        job = service.job(actor, cmd.execution_id)
        require(job["revision"] == cmd.revision and job["execution_state"] == "succeeded"
                and job["check_state"] == "known" and job["handoff_state"] == "finished", 409)
        if job.get("artifact") and job["result_available"]:
            ref = job["artifact"]["ref"]
            name, = selected_files(actor, [ref])
            return dict(name=name, ref=ref)
        require(isinstance(job.get("result"), dict), 409)
        return dict(name="任务结果", result=job["result"])
    except Rejected as exc:
        raise HTTPException(exc.status, "请重新核对原任务和结果权限") from None


async def _manage_project(request, actor, cmd):
    from . import sessions_api, workspaces_api

    user = site_identity.check_workspace(request).user
    key = cmd.workspace_id
    if isinstance(cmd, ChangeProject):
        require((cmd.operation == "purge") == ("confirmed_name" in cmd.model_fields_set), 422)
        require(cmd.operation != "purge" or cmd.confirmed_name is not None, 422)
    if cmd.operation == "purge":
        ctx = workdirs.WorkspaceContext(**_owner(user, key))
        root = str(current().root)
        state = workdirs.workspace_state(root, ctx)
        require(state and state["status"] in ("deleted", "purge_failed")
                and state["generation"] == cmd.generation, 409, "请重新核对已删除工作区")
        name = state.get("display_name") or key
        token = _project_token(actor, cmd, "purge",
                               [actor.context, state["status"], str(state["updated_at"]), name])
        if isinstance(cmd, ReviewProject):
            await workspaces_api.require_purge_idle(ctx)
            require(workdirs.workspace_state(root, ctx) == state, 409)
            return {"confirmation_token": token}
        require(cmd.confirmed_name == name and cmd.confirmation_token == token, 409)
        result = await workspaces_api.purge_workdir(key, {
            "confirm_workspace_id": key, "expected_updated_at": state["updated_at"],
        }, request)
        return {"status": result["status"]}
    if cmd.operation == "restore":
        ctx = workdirs.WorkspaceContext(**_owner(user, key))
        state = workdirs.workspace_state(str(current().root), ctx)
        require(state and state["status"] == "deleted" and state["generation"] == cmd.generation
                and cmd.confirmation_token == _restore_token(actor, cmd, state), 409)
        await workspaces_api.restore_from_trash(key, request, expected_state=state)
        return {"status": "restored"}

    _verify(user, cmd)
    preview = await sessions_api.preview_workspace_session_deletion(key, request)
    _verify(actor.check(), cmd)
    snapshot = preview["confirmation_token"]
    token = _project_token(actor, cmd, cmd.operation, snapshot)
    if isinstance(cmd, ReviewProject):
        return {**preview, "confirmation_token": token}
    require(cmd.confirmation_token == token, 409, "工作区已变化，请核对后重试")
    # The existing Web handlers check the underlying snapshot again at the mutation boundary.
    if cmd.operation == "trash":
        await workspaces_api.move_to_trash(key, request, expected_snapshot=snapshot)
        return {"status": "deleted"}
    result = await sessions_api.clear_workspace_sessions(
        key, sessions_api.ClearWorkspaceSessionsRequest(confirmation_token=snapshot), request)
    return dict(deleted_count=len(result["deleted_ids"]), failed_count=result["failed_count"])


def _organize(actor, cmd):
    user = actor.check()
    ids = {p.workspace_id for p in cmd.projects}
    require(len(ids) == len(cmd.projects) and (len(ids) == 1 or cmd.operation == "order"), 422)
    if cmd.operation == "rename":
        require(cmd.label and cmd.label.strip() == cmd.label
                and not any(unicodedata.category(c).startswith("C") for c in cmd.label), 422)
    else:
        require("label" not in cmd.model_fields_set, 422)
    for project in cmd.projects:
        _verify(user, project)
    try:
        workdirs.organize_folders(str(current().root), actor.check(), cmd.projects, cmd.operation, cmd.label)
    except workdirs.WorkspaceStateConflict as exc:
        raise HTTPException(409, "工作区已变化，请刷新后重试") from exc
    return {"status": "saved"}


async def _perform(request, actor, cmd):
    user = actor.user
    if isinstance(cmd, (Storage, CleanHistory, ReviewChats, RemoveChat)):
        from .storage import storage
        principal = await asyncio.to_thread(site_identity.check_workspace, request)
        def check():
            require(not principal.device or _workspace_granted(principal), 403)
            return principal.check()

        binding = [site().instance, principal.device, principal.context]
        if isinstance(cmd, (ReviewChats, RemoveChat)):
            from .storage_chats import storage_chats
            result = await storage_chats(current().root, principal.user, cmd, binding=binding, check=check)
        else:
            result = await storage(str(current().root), principal.user, getattr(cmd, "confirmation_token", None),
                                   binding=binding, check=check)
        await asyncio.to_thread(check)
        return result
    if isinstance(cmd, DirectTools):
        from .direct_mcp import definitions
        tools = await asyncio.to_thread(definitions, actor, "listing")
        return [dict(service=item["server"], name=item["tool"], title=item["title"],
                     files=item["_meta"]["siteDirect"] == "pdf") for item in tools.values()]
    if isinstance(cmd, Organize):
        return await asyncio.to_thread(_organize, site_identity.check_workspace(request), cmd)
    if isinstance(cmd, (ReviewProject, ChangeProject)):
        return await _manage_project(request, actor, cmd)
    if isinstance(cmd, Jobs):
        from .compute.sessions import job_summaries

        def page():
            require(not actor.device or _workspace_granted(actor), 403)
            return job_summaries(actor, cmd.after, cmd.limit)

        return await asyncio.to_thread(page)
    if isinstance(cmd, NewProject):
        from .schemas import WorkdirCreateRequest
        from .workspaces_api import create_workdir

        result = await create_workdir(WorkdirCreateRequest(name=cmd.name), request)
        return {"workspace_id": result["workdir"]["name"]}
    if isinstance(cmd, (NewSession, FromResult)):
        from .subagents_api import bootstrap_session
        from .schemas import BootstrapSessionRequest

        _verify(user, cmd)
        source = isinstance(cmd, FromResult)
        if source:
            await asyncio.to_thread(_result_attachment, actor, cmd)
        sid = "site-" + digest([site().instance, user.user_id, user.tenant_id, cmd.model_dump()])[7:]
        await bootstrap_session(BootstrapSessionRequest(session_id=sid, agent_name="build",
                                                        workdir_name=cmd.workspace_id), request)
        result = _item(await _session(actor, Selection(workspace_id=cmd.workspace_id,
                                                        generation=cmd.generation, session_id=sid)))
        if source:
            # Never send a turn or copy a file. The Web composer gets only an
            # authorized reference (or explicitly selected inline JSON).
            result["attachment"] = await asyncio.to_thread(_result_attachment, actor, cmd)
        return result
    session = await _session(actor, cmd)
    if isinstance(cmd, Attachment):
        from .compute.completions import attachment
        return await asyncio.to_thread(attachment, session, actor, cmd.message_id, cmd.name)
    if isinstance(cmd, Draft):
        return await asyncio.to_thread(site_turns.draft, session)
    if isinstance(cmd, Lookup):
        return await asyncio.to_thread(site_turns.draft, session, operation=cmd.operation_id)
    if isinstance(cmd, Save):
        require(cmd.draft_id == site_turns._scope(session)
                and (cmd.action == "save" and cmd.text.strip() or cmd.action == "clear" and not cmd.text), 409)
        return await asyncio.to_thread(site_turns.draft, session, operation=cmd.operation_id,
                                       revision=cmd.revision, text=cmd.text)
    raise HTTPException(422)


@router.post(ROOT, include_in_schema=False)
async def command(request: Request):
    actor = await asyncio.to_thread(_access, request)
    require(request.headers.get("content-type", "").split(";")[0] == "application/json", 415)
    try:
        cmd = Command.validate_python(decode(await request.body()))
    except (ValueError, TypeError, RecursionError):
        raise HTTPException(422) from None
    # The device tree can manage projects and list task summaries. Draft text requires an authenticated
    # Web page and a verified context, including in the installed application.
    if actor.device:
        require(isinstance(cmd, (NewProject, NewSession, Jobs, ReviewProject, ChangeProject, Organize, Storage, CleanHistory, ReviewChats, RemoveChat)), 403)
    try:
        result = await _perform(request, actor, cmd)
    except site_turns.Conflict as exc:
        raise HTTPException(409, exc.code) from None
    identity = await asyncio.to_thread(_identity, actor)
    return dict(**identity, result=result)
