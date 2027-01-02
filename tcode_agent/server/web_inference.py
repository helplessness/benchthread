"""Named Web chat. A browser session never impersonates a paired device.

The normal site draft/receipt store owns the request. Short-lived approvals
bind the actual signed-in session and workspace generation. Model admission,
metering, streaming and receipts are shared with device inference.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import secrets
import uuid

from fastapi import APIRouter, HTTPException, Request, Response, WebSocketDisconnect

from ..protocol.inference import RequestBody, canonical, decode, digest
from ..providers.site import InferenceError
from ..types import Message
from . import (auth, cloud_turns, desktop_inference as inputs, inference_api, inference_catalog, resource_access,
               site_history, site_identity as identity, site_turns, workdirs)
from .inference_sources import assemble, preview_content
from .inference_turn import append
from .remote_agent import RemoteAgent, assistant_context
from .server_discovery import site
from .site_identity import now, require, transaction
from .state import ServerState

router = APIRouter(prefix="/resources/inference", include_in_schema=False)


def scope_of(p, session):
    require(p.external and not p.device and resource_access.enabled()
            and (not p.workspace_device or identity.cloud_session(p)))
    require(site_history.private(session), 409)
    return identity.fingerprint("web-model", digest([p.key, p.context, site_turns._scope(session)]))


async def context(request, payload, response):
    response.headers["Cache-Control"] = "no-store"
    p = resource_access._owner(request, workspace=True)
    owner = workdirs.WorkspaceContext(p.user.tenant_id, p.user.user_id, payload.workspace_id)
    session = await inputs._session(owner, payload.session_id)
    return p, owner, session, scope_of(p, session)


def choice(db, p, scope):
    p.check(db)
    row = db.execute("SELECT purpose FROM site_ephemeral WHERE id=? AND session=? AND expires>?",
                     (scope, p.key, now())).fetchone()
    return decode(row[0]) if row else dict(epoch="", selected=None)


def directory(p):
    targets = inference_catalog.web_catalog(p)
    group = dict(site=site().instance, label="官方模型", origin=site().origin, official=True)
    rows = resource_access.discover(p, "model", [t.public for t in targets.values()], group=group)
    models = []
    for row in rows:
        if not row.get("catalog"):
            continue
        # The conversation follows the verified member and payer. An approval,
        # draft claim and model invocation remain single-use and session-bound.
        audience = cloud_turns.owner(p) if identity.cloud_session(p) else p.context
        ref = "site:" + digest(["web", audience, row["version"], row["catalog"]["ref"]])[7:]
        models.append(dict(row, ref=ref, official=True, site=site().instance, origin=site().origin,
                           account="", tenant="", label="官方模型",
                           tools=row["tools"] and site_history.basic_project_reads(), inputs=["text"]))
    return [dict(group, models=models)] if models or group.get("balance") else []


@router.post("/choices")
async def choices(request: Request, payload: inputs.CatalogQuery, response: Response):
    p, _, session, scope = await context(request, payload, response)
    groups = [] if payload.local_only else await asyncio.to_thread(directory, p)
    if groups and identity.cloud_session(p):
        previous = await asyncio.to_thread(cloud_turns.latest, session, p)
        models = [m for group in groups for m in group["models"]]
        target = next((m for m in models if previous and m["ref"] == previous["model"]), None)
        if previous is None and not session.messages and len(models) == 1:
            target = models[0]
        if target:
            with transaction() as db:
                if not choice(db, p, scope)["epoch"]:
                    remember(db, p, scope, target)
    with auth._connect() as db:
        return dict(choice(db, p, scope), groups=groups)


def remember(db, p, scope, target):
    value = dict(epoch=uuid.uuid4().hex, selected=target)
    db.execute("INSERT OR REPLACE INTO site_ephemeral VALUES(?,?,?,?)",
               (scope, canonical(value).decode(), p.key, p.external.expires_at))
    return value


@router.post("/select")
async def select(request: Request, payload: inputs.Choice, response: Response):
    p, _, session, scope = await context(request, payload, response)
    target = None
    if payload.ref:
        groups = await asyncio.to_thread(directory, p)
        target = next((m for g in groups for m in g["models"] if m["ref"] == payload.ref), None)
        require(target, 409, "authorization_revoked")
    with transaction() as db:
        require(not ServerState.is_running(session.id) and choice(db, p, scope)["epoch"] == payload.epoch, 409)
        require(target or not identity.cloud_session(p), 409, "authorization_revoked")
        return remember(db, p, scope, target)


def inference_id(scope, request):
    return digest(["web-chat", scope, request])[7:39]


def stamp(scope, approval, target, body):
    return "web-send:" + digest([scope, approval.model_dump(exclude={"proof"}), target,
                                 body.model_dump(exclude_none=True)])


def selected(db, p, scope, payload):
    saved = choice(db, p, scope)
    target = saved["selected"]
    require(target and target["ref"] == payload.ref and saved["epoch"] == payload.epoch, 409, "context_stale")
    return target


@router.post("/preview")
async def preview(request: Request, payload: inputs.Preview, response: Response):
    p, owner, session, scope = await context(request, payload, response)
    s = payload.selection
    require(not ServerState.is_running(session.id) and payload.message == s.text and s.agent
            and (not s.reports or identity.cloud_session(p)) and not s.files
            and (not s.sources or site_history.basic_project_reads()), 409)
    with auth._connect() as db:
        target = selected(db, p, scope, payload)
    approval = inputs.Approval(**payload.model_dump(), rid=inference_id(scope, payload.request_id),
                               expires=int(now()) + 180, revision=session.current_revision, full_access=False,
                               proof=secrets.token_hex(32))
    try:
        body, _ = assemble(s, session, owner, approval.rid, target)
    except InferenceError as exc:
        raise HTTPException(409, exc.code) from None
    with transaction() as db:
        require(selected(db, p, scope, payload) == target, 409)
        identity.cleanup(db)
        require(db.execute("""SELECT count(*) FROM site_ephemeral WHERE session=?
            AND purpose LIKE 'web-send:%'""", (p.key,)).fetchone()[0] < 48, 429)
        db.execute("INSERT INTO site_ephemeral VALUES(?,?,?,?)", (identity.fingerprint("web-send", approval.proof),
                   stamp(scope, approval, target, body), p.key, approval.expires))
    return dict(approval=approval, target=target, **preview_content(body, session, s))


@router.post("/status")
async def status(request: Request, payload: inputs.Lookup, response: Response):
    p, _, session, scope = await context(request, payload, response)
    if identity.cloud_session(p):
        return await asyncio.to_thread(cloud_turns.status, session, p, payload.request_id)
    with auth._connect() as db:
        row = db.execute("SELECT purpose FROM site_ephemeral WHERE session=? AND id=? AND expires>?",
                         (p.key, identity.fingerprint("last-web", scope), now())).fetchone()
        request_id = payload.request_id or (row[0] if row else "")
        p.check(db)
        root = inference_id(scope, request_id)
        step = db.execute("SELECT purpose FROM site_ephemeral WHERE id=? AND session=? AND expires>?",
                          (identity.fingerprint("web-step", root), p.key, now())).fetchone()
        result = request_id and inference_api._receipt(db, p, step[0] if step else root)
        if not result:
            return {"status": "not_found", "request_id": request_id}
        return dict(request_id=request_id, status=result["status"], reason_code=result["reason_code"])


@dataclass
class WebTurn:
    principal: identity.Principal
    owner: workdirs.WorkspaceContext
    scope: str
    approval: inputs.Approval
    target: dict
    body: RequestBody
    cloud: bool = False
    message: str = ""

    @property
    def sid(self):
        return self.approval.session_id

    def check(self):
        if ServerState.session_cancelled(self.sid):
            raise asyncio.CancelledError
        with auth._connect() as db:
            require(selected(db, self.principal, self.scope, self.approval) == self.target, 409)

    async def guard(self):
        self.check()
        if self.cloud:
            require(await asyncio.to_thread(self.principal.external.active, report_outage=True), 403)

    async def record_step(self, rid):
        if self.cloud:
            await asyncio.to_thread(cloud_turns.advance, self.message, "running", ("running",), step=True)
        p = self.principal
        with transaction() as db:
            require(selected(db, p, self.scope, self.approval) == self.target, 409)
            db.execute("INSERT OR REPLACE INTO site_ephemeral VALUES(?,?,?,?)",
                       (identity.fingerprint("web-step", self.approval.rid), rid, p.key, p.external.expires_at))

    async def transport(self, action, *, rid, target, body=None, frame=None):
        if action == "cancel":
            # Closing the generator already finalizes the same receipt.
            return {}
        require(action == "send" and target == self.target)
        request = RequestBody.model_validate(decode(body))
        return await inference_api.web_send(self.principal, request, target["catalog"]["ref"], frame, self.check)

    async def run(self, session, site_send, owner, message_id, websocket, transport):
        a, p = self.approval, self.principal
        registered = False

        async def send(event):
            if self.cloud and transport.closed:
                return
            try:
                await websocket.send_json(event)
            except (OSError, RuntimeError, EOFError, WebSocketDisconnect):
                if not self.cloud:
                    raise
                transport.closed = True

        async def write(agent, call, execute):
            return await cloud_turns.write_report(self, session, call, send)

        common = dict(type="message", message_id=str(uuid.uuid4()), role="assistant",
                      session_id=self.sid, parent_id=message_id)
        async def delta(text):
            await send({**common, "delta": text, "content": text, "done": False})

        async def progress(text):
            await send(dict(type="status", status="thinking", content=text, session_id=self.sid))

        try:
            self.check()
            with transaction() as db:
                require(selected(db, p, self.scope, a) == self.target, 409)
                require(db.execute("""DELETE FROM site_ephemeral WHERE id=? AND session=? AND purpose=?
                    AND expires>?""", (identity.fingerprint("web-send", a.proof), p.key,
                    stamp(self.scope, a, self.target, self.body), now())).rowcount == 1, 409)
            await site_send.admit(session, message_id, a.message, owner)
            if self.cloud:
                self.message = message_id
                await asyncio.to_thread(cloud_turns.begin, p, session, self.target, message_id)
                registered = True
            with transaction() as db:
                p.check(db)
                db.execute("INSERT OR REPLACE INTO site_ephemeral VALUES(?,?,?,?)",
                           (identity.fingerprint("last-web", self.scope), a.request_id, p.key, p.external.expires_at))
            # The editor only consumes the exact draft acknowledged by O.
            await send(dict(type="session", session_id=self.sid, user_message_id=message_id, agent_name="build",
                            accepted_request_id=site_send.request, workdir=session.workdir,
                            workdir_name=self.owner.workspace_id, **owner))
            await progress("正在请求所选模型")
            user = Message("user", a.message, id=message_id)
            agent = RemoteAgent(session, user, self.target, self.body, guard=self.guard,
                                delta=delta, transport=self.transport, progress=progress, on_step=self.record_step,
                                write=write if self.cloud else None)
            text = await agent.respond()
            await append(self, Message("assistant", text, id=common["message_id"], parent_id=message_id,
                         finish="stop", metadata=assistant_context(self.target, self.body, a.selection,
                                                                  used_sources=agent.used_sources)))
            if registered:
                await asyncio.to_thread(cloud_turns.advance, message_id, "completed", ("running",))
                registered = False
            final = {**common, "content": text, "done": True, "usage": {}}
            await send(final)
            if transport.adapter and not transport.closed:
                await transport.adapter.finish_run(final)
        except site_turns.Conflict:
            raise
        except (Exception, asyncio.CancelledError) as exc:
            code = {401: "credential_expired", 403: "authorization_revoked", 409: "context_stale",
                    429: "rate_limited"}.get(getattr(exc, "status_code", None), "outcome_unknown")
            error = exc if isinstance(exc, InferenceError) else InferenceError(
                "cancelled" if isinstance(exc, asyncio.CancelledError) else code)
            if registered:
                outcome = {"cancelled": "cancelled", "permission_denied": "refused",
                           "outcome_unknown": "unknown"}.get(error.code, "failed")
                await asyncio.to_thread(cloud_turns.advance, message_id, outcome)
            await send(dict(type="error", code=error.code, error=str(error), session_id=self.sid,
                            request_id=a.request_id, done=True))


async def prepare(p, owner, session, frame, model, runtime):
    remote = model.startswith("site:") or "site_turn" in frame
    if not (resource_access.enabled() and p.external and (not p.workspace_device or identity.cloud_session(p)) and session):
        require(not remote)
        return None
    scope = scope_of(p, session)
    with auth._connect() as db:
        current = choice(db, p, scope)["selected"]
        if not remote:
            require(not current and not identity.cloud_session(p), 409, "authorization_revoked")
            return None
        a = inputs.Approval.model_validate(frame["site_turn"])
        target = selected(db, p, scope, a)
    require(model == a.ref and runtime == "tcode-native" and a.workspace_id == owner.workspace_id
            and a.session_id == session.id and a.revision == session.current_revision
            and a.request_id == frame["request_id"] and a.message == frame["message"] == a.selection.text
            and not any(frame.get(k) for k in ("desktop_draft", "site_attachments", "file_refs", "selected_skills",
                                               "round_ref", "async_continuation_id", "goal_mode", "workflow_run_id"))
            and not a.selection.files and a.selection.agent and a.expires > now()
            and (not a.selection.reports or (identity.cloud_session(p)
                 and frame.get("agent_name") in (None, "", "build") and not session.metadata.get("plan_mode")))
            and a.rid == inference_id(scope, a.request_id), 409)
    body, _ = assemble(a.selection, session, owner, a.rid, target)
    with auth._connect() as db:
        require(db.execute("""SELECT 1 FROM site_ephemeral WHERE id=? AND session=? AND purpose=? AND expires>?""",
                (identity.fingerprint("web-send", a.proof), p.key, stamp(scope, a, target, body), now())).fetchone(), 409)
    endpoint = inference_catalog.resolve(p, body, web=True)
    await resource_access.review(p, "model", endpoint.public, target["catalog"]["ref"], a.rid,
                                 digest(body.model_dump(exclude_none=True)), check=True,
                                 reasoning_effort=body.reasoning_effort)
    return WebTurn(p, owner, scope, a, target, body, cloud=identity.cloud_session(p))
