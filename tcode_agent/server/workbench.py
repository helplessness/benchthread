"""Site content rendered by the installed desktop. No delegated URLs or native controls."""
from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Annotated, Literal, Union

from fastapi import APIRouter, HTTPException, Request
from pydantic import Field, TypeAdapter
from starlette.websockets import WebSocket

from .. import desktop_scope
from ..maintenance.runtime import current
from ..protocol.compute import Submission
from ..protocol.inference import Strict, decode, digest
from ..session import preflight
from ..session.manager import SessionManager
from . import site_history, site_identity, site_turns, workdirs
from .server_discovery import site
from .site_identity import require
from .state import ServerState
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


class NewSession(Project):
    action: Literal["create"]
    operation_id: Token


class Selection(Project):
    session_id: Identifier


class Read(Selection):
    action: Literal["read"]
    before: int | None = Field(default=None, ge=1)
    version: Token | None = None
    known: Token | None = None


class Tools(Selection):
    action: Literal["tools"]


class Library(Selection):
    action: Literal["library"]


class Draft(Selection):
    action: Literal["draft"]


class Save(Selection):
    action: Literal["save", "clear"]
    draft_id: Token
    operation_id: Token
    revision: int = Field(ge=0)
    text: str = Field(default="", max_length=128000)


class Lookup(Selection):
    action: Literal["receipt", "decision"]
    operation_id: Token


class Controls(Selection):
    action: Literal["stop"]
    turn: Token


class Guide(Controls):
    action: Literal["guide"]
    mode: Literal["steer", "queue"]
    request_id: Token
    message: str = Field(min_length=1, max_length=128000)


class GuideStatus(Selection):
    action: Literal["guide_status"]
    request_id: Token


class ModelCalls(Selection):
    action: Literal["calls"]
    message_id: Token


class SideList(Selection):
    action: Literal["sides"]


class Side(Selection):
    action: Literal["side"]
    side_id: Identifier


class Submit(Selection):
    action: Literal["submit"]
    task: Submission


class Send(Selection):
    action: Literal["send"]
    request_id: Token
    chat_version: Token
    saved_draft_revision: int | None = Field(default=None, ge=1)
    message: str = Field(min_length=1, max_length=128000)
    attachments: list[dict[str, Token]] = Field(default_factory=list, max_length=8)
    model: str = Field(min_length=1, max_length=200)


Command = TypeAdapter(Annotated[Union[Read, Draft, Tools, Library, Save, Lookup, NewSession, NewProject, Submit, Send,
                                   Controls, Guide, GuideStatus, ModelCalls, SideList, Side],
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
    running = bool(ServerState.get_turn_task(session.id))
    attention = bool(ServerState.question_requests.get(session.id) or ServerState.permission_requests.get(session.id))
    state = "attention" if attention else "active" if running else (
        "completed" if getattr(session, "status", None) in {"completed", "complete", "succeeded", "success"} else "idle")
    title = session.title or ""
    if title in {"", "New Chat"}:
        title = next((m.content.strip().splitlines()[0][:52] for m in (session.display_messages or session.messages)
                      if m.role == "user" and isinstance(m.content, str) and m.content.strip()), title)
    return dict(session_id=session.id, title=title[:160], updated=session.last_active_at,
                workspace_id=session.workspace_id, generation=session.metadata["workspace_generation"],
                running=running, state=state)


def _index(user, sessions):
    result = []
    for path, state in workdirs.list_user_workdir_entries(
            str(current().root), tenant_id=user.tenant_id, user_id=user.user_id):
        try:
            generation = state["generation"]
            _verify(user, Project(workspace_id=path.name, generation=generation))
        except (ValueError, OSError, HTTPException, KeyError):
            continue
        rows = [_item(s) for s in sessions if s.workspace_id == path.name and not s.parent_id
                and not SessionManager.is_archived_session(s) and site_history.private(s)
                and s.metadata["workspace_generation"] == generation]
        rows.sort(key=lambda item: (-item["updated"], item["session_id"]))
        result.append(dict(workspace_id=path.name, name=state.get("display_name") or path.name,
                           generation=generation, sessions=rows))
    return result


@router.get(ROOT, include_in_schema=False)
async def index(request: Request):
    actor = _access(request)
    user = actor.user
    sessions = await SessionManager.list(tenant_id=user.tenant_id, user_id=user.user_id)
    projects = await asyncio.to_thread(_index, user, sessions)
    return dict(**_identity(actor), projects=projects,
                capabilities={"files": bool(os.getenv("TCODE_SITE_FILES")),
                              "compute": bool(getattr(current(), "compute", None))})


async def _session(actor, selected):
    user = actor.check()
    owner = _verify(user, selected)
    require(await asyncio.to_thread(preflight.visible, selected.session_id), 404)
    session = await _session_for_start(selected.session_id, owner, include_workspace=True)
    require(session and not session.parent_id and not SessionManager.is_archived_session(session)
            and site_history.private(session), 404)
    require(session.metadata["workspace_generation"] == selected.generation, 409)
    return session


async def _models(request, session):
    from .catalog_api import list_models

    catalog = await list_models(request, session.id)
    return dict(models=[dict(id=m["id"], name=m["name"]) for m in catalog["models"]],
                model=catalog["current_model"])


def _projection(session, cmd):
    rev = site_turns.version(session)
    require(not cmd.before or rev == cmd.version, 409)
    messages = session.display_messages or session.messages
    end = min(len(messages), cmd.before or len(messages))
    start = end
    rows, size = [], 0
    while start and len(rows) < 80:
        m = messages[start-1]
        if m.role in {"assistant", "user"} and isinstance(m.content, str) and m.content:
            text = m.content[:80000]
            if rows and size + len(text) > 180000:
                break
            size += len(text)
            rows.append(dict(id=m.id, role=m.role, text=text, created_at=float(getattr(m, "created_at", 0) or 0),
                             truncated=len(text) != len(m.content)))
        start -= 1
    # Revisions fence edits, but streaming updates can share a revision.
    # A poll may omit the page only if the actual projected content is equal.
    page = digest([rev, start, rows])
    same = not cmd.before and page == getattr(cmd, "known", None)
    return dict(**_item(session), chat_version=rev, page=page, unchanged=same,
                messages=[] if same else rows[::-1], before=start or None,
                draft=site_turns.draft(session), latest=site_turns.latest(session))


async def _turn(actor, session, cmd, ready):
    """Carry one typed message through the same chat, admission and journal as Web.

    The in-process ASGI channel has no network peer, cookie or renderer session.
    It consumes exactly one approved frame and never projects raw tool events.
    """
    from .chat_socket import websocket_chat

    frame = dict(message=cmd.message, session_id=session.id, request_id=cmd.request_id,
                 chat_version=cmd.chat_version, stream=True, model=cmd.model, runtime_id="tcode-native",
                 workdir_name=session.workspace_id, scheduler_mode="supervisor",
                 agent_name=session.agent_name or "build", route_symphony_on_mcp_tool=False)
    if cmd.attachments:
        frame["site_attachments"] = cmd.attachments
    if cmd.saved_draft_revision:
        frame["saved_draft_revision"] = cmd.saved_draft_revision
    events = iter([{"type": "websocket.connect"},
                   {"type": "websocket.receive", "text": json.dumps(frame, ensure_ascii=False)}])

    async def receive():
        return next(events, {"type": "websocket.disconnect", "code": 1000})

    async def consume(event):
        if event["type"] == "websocket.send":
            if not actor.valid():
                raise asyncio.CancelledError
            body = json.loads(event["text"])
            if body.get("type") == "error" and not ready.done():
                ready.set_result(body.get("code", "rejected"))

    try:
        scope = dict(type="websocket", scheme="wss", path="/ws/chat", headers=[], query_string=b"",
                     state={"current_user": actor.user, "site_principal": actor, "site_admitted": ready})
        await websocket_chat(WebSocket(scope, receive, consume))
    except Exception as exc:
        logging.getLogger(__name__).warning("Site reply ended (%s)", type(exc).__name__)
    finally:
        if not ready.done():
            ready.set_result("ended")


def start(stack):
    control = current()
    tasks = control.workbench_tasks = set()

    async def close():
        pending = list(tasks)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)

    stack.push_async_callback(close)


async def _reply(request, actor, session, cmd):
    require(actor.device and cmd.message.strip(), 403)
    require(cmd.model in {m["id"] for m in (await _models(request, session))["models"]}, 409)
    actor.check()
    tasks = current().workbench_tasks
    ready = asyncio.get_running_loop().create_future()
    task = asyncio.create_task(_turn(actor, session, cmd, ready), name="site-reply")
    tasks.add(task)
    task.add_done_callback(tasks.discard)
    await asyncio.wait([ready], timeout=7)
    code = ready.result() if ready.done() else "unknown"
    if code in {"idempotency_conflict", "context_stale", "draft_conflict"}:
        raise HTTPException(409, code)
    row = await asyncio.to_thread(site_turns.receipt, session, cmd.request_id)
    if row["status"] == "not_found":
        require(not task.done() or code == "unknown", 409, "会话已变化，保留原稿")
        return dict(status="unknown", request_id=cmd.request_id)
    return row


async def _perform(request, actor, cmd):
    user = actor.user
    if isinstance(cmd, NewProject):
        from .schemas import WorkdirCreateRequest
        from .workspaces_api import create_workdir

        result = await create_workdir(WorkdirCreateRequest(name=cmd.name), request)
        return {"workspace_id": result["workdir"]["name"]}
    if isinstance(cmd, NewSession):
        from .subagents_api import bootstrap_session
        from .schemas import BootstrapSessionRequest

        _verify(user, cmd)
        sid = "site-" + digest([site().instance, user.user_id, user.tenant_id, cmd.model_dump()])[7:]
        await bootstrap_session(BootstrapSessionRequest(session_id=sid, agent_name="build",
                                                        workdir_name=cmd.workspace_id), request)
        return _item(await _session(actor, Selection(workspace_id=cmd.workspace_id,
                                                      generation=cmd.generation, session_id=sid)))
    session = await _session(actor, cmd)
    if isinstance(cmd, (Controls, GuideStatus, ModelCalls, SideList, Side)):
        from .workbench_controls import act
        result = await act(request, actor, session, _verify(user, cmd), cmd)
        actor.check()
        return result
    if isinstance(cmd, Read):
        from .workbench_controls import controls
        models = await _models(request, session)
        from .compute.chat import latest_job
        detail = await asyncio.to_thread(_projection, session, cmd)
        key = await asyncio.to_thread(latest_job, actor, session, detail["latest"])
        active = controls(session, _verify(actor.check(), cmd))
        return {**models, **detail, "controls": active, **({"job": key} if key else {})}
    if isinstance(cmd, Tools):
        service = getattr(current(), "compute", None)
        require(service and service.enabled, 403)
        # Resolve through the session's own actor. Never send provider secrets,
        # internal endpoints, inputs or another tenant's catalog to a renderer.
        items = service.targets(actor)["targets"]
        require(len(items) <= 128, 413)
        return {"tools": [item["label"] for item in items]}
    if isinstance(cmd, Library):
        from .workbench_library import recent
        return await asyncio.to_thread(recent, user, cmd)
    if isinstance(cmd, Draft):
        return await asyncio.to_thread(site_turns.draft, session)
    if isinstance(cmd, Lookup):
        if cmd.action == "receipt":
            return await asyncio.to_thread(site_turns.receipt, session, cmd.operation_id)
        return await asyncio.to_thread(site_turns.draft, session, operation=cmd.operation_id)
    if isinstance(cmd, Save):
        require(cmd.draft_id == site_turns._scope(session)
                and (cmd.action == "save" and cmd.text.strip() or cmd.action == "clear" and not cmd.text), 409)
        return await asyncio.to_thread(site_turns.draft, session, operation=cmd.operation_id,
                                       revision=cmd.revision, text=cmd.text)
    if isinstance(cmd, Submit):
        from .compute.api import failure
        from .compute.catalog import Rejected
        service = getattr(current(), "compute", None)
        require(actor.device and service and service.enabled, 403)
        try:
            data, status = await service.submit(actor, cmd.task, session=session.id)
            return dict(status=status, value=data)
        except Rejected as error:
            response = failure(error.status, error.code, request_id=getattr(error, "request_id", None))
            return dict(status=response.status_code, **json.loads(response.body))
    return await _reply(request, actor, session, cmd)


@router.post(ROOT, include_in_schema=False)
async def command(request: Request):
    actor = _access(request)
    require(request.headers.get("content-type", "").split(";")[0] == "application/json", 415)
    try:
        cmd = Command.validate_python(decode(await request.body()))
    except (ValueError, TypeError, RecursionError):
        raise HTTPException(422) from None
    try:
        result = await _perform(request, actor, cmd)
    except site_turns.Conflict as exc:
        raise HTTPException(409, exc.code) from None
    return dict(**_identity(actor), result=result)
