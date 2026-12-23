"""Primary desktop frame only. Selection is separate from provider defaults.

Reservations, selections and action receipts live in the existing session
database. The raw approved prompt, paths, pixels and credentials do not.
"""
from __future__ import annotations

import asyncio
import hmac
import time
import uuid
from contextlib import ExitStack, asynccontextmanager
from dataclasses import dataclass

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import Field

from ..file_lock import StateLockBusy
from ..protocol.inference import ID, Strict, canonical, decode
from ..providers import site
from ..session.manager import SessionManager
from . import desktop_drafts as drafts, desktop_permissions, workdirs
from .auth import require_current_user
from .inference_sources import Selection, assemble, available_history
from .state import ServerState
from .workspace_scope import _session_owner_kwargs

router = APIRouter(prefix="/inference")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS desktop_model_choices(
 scope TEXT NOT NULL, sid TEXT NOT NULL, epoch TEXT NOT NULL, target TEXT,
 PRIMARY KEY(scope,sid));
CREATE TABLE IF NOT EXISTS desktop_inference_turns(
 request TEXT PRIMARY KEY, scope TEXT NOT NULL, sid TEXT NOT NULL, epoch TEXT NOT NULL,
 inference TEXT NOT NULL UNIQUE, target TEXT NOT NULL, digest TEXT NOT NULL,
 message TEXT UNIQUE NOT NULL, state TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '',
 action TEXT, created REAL NOT NULL);
CREATE INDEX IF NOT EXISTS desktop_inference_session ON desktop_inference_turns(scope,sid,created);
CREATE TRIGGER IF NOT EXISTS desktop_inference_accept AFTER INSERT ON messages
WHEN NEW.role='user' AND json_valid(NEW.message_json)
BEGIN
 UPDATE desktop_inference_turns SET state='accepted'
 WHERE state='reserved' AND sid=NEW.session_id AND message=json_extract(NEW.message_json,'$.id')
 AND EXISTS(SELECT 1 FROM desktop_pending d WHERE d.request_id=request AND d.scope=desktop_inference_turns.scope
            AND d.session_id=sid AND d.message_id=message AND d.kind='chat');
END;
"""


class Scope(Strict):
    workspace_id: str = Field(min_length=1, max_length=160)
    session_id: str = Field(min_length=1, max_length=200)


class CatalogQuery(Scope):
    local_only: bool = False


class Choice(Scope):
    epoch: str = Field(max_length=32)
    ref: str = Field(pattern=r"^(site:[a-f0-9]{64})?$")


class Preview(Choice):
    request_id: str = Field(min_length=1, max_length=100, pattern=r"^[a-zA-Z0-9_-]+$")
    message: str = Field(min_length=1, max_length=200_000)
    selection: Selection


class Approval(Preview):
    rid: str = Field(pattern=ID)
    expires: int
    revision: int = Field(ge=0)
    full_access: bool
    proof: str = Field(pattern=r"^[a-f0-9]{64}$")


class Lookup(Scope):
    request_id: str = Field(default="", max_length=100)


def _verify(ok, code="context_stale"):
    if not ok:
        raise HTTPException(409, code)


def _owner(request, payload, response):
    drafts.trusted_window(request)
    user = require_current_user(request)
    response.headers["Cache-Control"] = "no-store"
    _verify(workdirs.sanitize_workdir_name(payload.workspace_id) == payload.workspace_id)
    return workdirs.WorkspaceContext(user.tenant_id, user.user_id, payload.workspace_id)


def _row(db, scope, sid):
    row = db.execute("SELECT epoch,target FROM desktop_model_choices WHERE scope=? AND sid=?", (scope, sid)).fetchone()
    return (row[0], decode(row[1]) if row[1] else None) if row else ("", None)


@asynccontextmanager
async def _state(owner, sid):
    # A concurrent session read may briefly hold the journal lock. Wait
    # only for entry, without blocking the loop or detaching a writer.
    # Nothing after entry (including commit) may be automatically retried.
    with ExitStack() as stack:
        for delay in (0, .01, .02, .04, .08, .16, .32):
            if delay:
                await asyncio.sleep(delay)
            try:
                opened = stack.enter_context(drafts._open(owner, sid))
            except StateLockBusy:
                continue
            yield opened
            return
        raise HTTPException(409, "state_lock_busy")


def _choice(db, scope, sid):
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='desktop_inference_accept'").fetchone():
        db.executescript(_SCHEMA)
        db.execute("BEGIN IMMEDIATE")
    return _row(db, scope, sid)


async def current_choice(owner, sid):
    async with _state(owner, sid) as (db, scope, _):
        return _choice(db, scope, sid)


def auxiliary_context(session):
    """A previous local Agent can remain cached across model switches. Its
    predictions must not be used or delivered under another selection.
    """
    if not site.available():
        return ""
    owner = workdirs.WorkspaceContext(session.tenant_id, session.user_id, session.workspace_id)
    with drafts._open(owner, session.id) as (db, scope, _):
        epoch, selected = _choice(db, scope, session.id)
    return None if selected else epoch


def require_local_model(session):
    if auxiliary_context(session) is None:
        raise HTTPException(409, "此操作需要自有模型。请先切回「我的模型」。")


async def _session(owner, sid):
    value = await SessionManager.get(sid, **_session_owner_kwargs(owner, include_workspace=True))
    _verify(value is not None and not SessionManager.is_archived_session(value), "session_unavailable")
    return value


async def _call(action, **kwargs):
    try:
        return await site.call(action, **kwargs)
    except site.InferenceError as exc:
        raise HTTPException(409, exc.code) from None


@router.post("/choices")
async def choices(request: Request, payload: CatalogQuery, response: Response):
    owner = _owner(request, payload, response)
    sid = payload.session_id
    epoch, selected = await current_choice(owner, sid)
    groups = []
    if not payload.local_only and site.available():
        groups = await _call("models")
        epoch, selected = await current_choice(owner, sid)
    return {"groups": groups, "selected": selected, "epoch": epoch}


@router.post("/select")
async def select(request: Request, payload: Choice, response: Response):
    owner = _owner(request, payload, response)
    sid = payload.session_id
    target = None
    if payload.ref:
        _verify((await current_choice(owner, sid))[0] == payload.epoch)
        from .goal_mode import ACTIVE, public_goal
        session = await _session(owner, sid)
        _verify((public_goal(session) or {}).get("status") not in ACTIVE, "context_stale")
        groups = await _call("models")
        target = next((t for group in groups for t in group["models"] if t["ref"] == payload.ref), None)
        _verify(target, "authorization_revoked")
    async with _state(owner, sid) as (db, scope, _):
        _verify(not ServerState.is_running(sid) and _choice(db, scope, sid)[0] == payload.epoch)
        epoch = uuid.uuid4().hex
        db.execute("INSERT OR REPLACE INTO desktop_model_choices VALUES (?,?,?,?)",
                   (scope, sid, epoch, canonical(target).decode() if target else None))
    return {"selected": target, "epoch": epoch}


def _proof(gate, approval, target, body, versions):
    # A proof is bound to a single launch, actor, project generation (epoch
    # cannot survive recreation), session revision, intent and exact content.
    payload = [approval.model_dump(exclude={"proof"}), target, body.model_dump(exclude_none=True), versions]
    return hmac.digest(gate.token.encode(), b"site-send-v1:" + canonical(payload), "sha256").hex()


@router.post("/preview")
async def preview(request: Request, payload: Preview, response: Response):
    owner = _owner(request, payload, response)
    sid = payload.session_id
    epoch, target = await current_choice(owner, sid)
    _verify(target and payload.ref == target["ref"] and epoch == payload.epoch)
    session = await _session(owner, sid)
    _verify(not ServerState.is_running(sid))
    revision = session.current_revision
    approved = Approval(**payload.model_dump(), rid=uuid.uuid4().hex, revision=revision,
                        full_access=desktop_permissions.get_mode(session) == "full",
                        expires=int(time.time()) + 180, proof="0"*64)
    try:
        body, versions = await asyncio.to_thread(assemble, payload.selection, session, owner, approved.rid, target)
    except site.InferenceError as exc:
        raise HTTPException(409, exc.code) from None
    _verify(await current_choice(owner, sid) == (epoch, target) and session.current_revision == revision)
    approved.proof = _proof(drafts.trusted_window(request), approved, target, body, versions)
    return {"approval": approved, "target": target, "messages": body.model_dump(exclude_none=True)["messages"],
            "tools": body.tools, "history": available_history(session)}


@dataclass
class Plan:
    owner: workdirs.WorkspaceContext
    approval: Approval
    target: dict
    gate: object

    @property
    def sid(self):
        return self.approval.session_id

    async def rebuild(self, *, initial=False):
        p = self.approval
        session = await _session(self.owner, self.sid)
        expected = p.revision if initial else p.revision + 1
        _verify(expected == session.current_revision)
        body, versions = await asyncio.to_thread(assemble, p.selection, session, self.owner, p.rid, self.target)
        _verify(await current_choice(self.owner, self.sid) == (p.epoch, self.target)
                and time.time() < p.expires and expected == session.current_revision
                and p.full_access == (desktop_permissions.get_mode(session) == "full")
                and hmac.compare_digest(p.proof, _proof(self.gate, p, self.target, body, versions)))
        return body

    async def reserve(self, message_id, signature):
        p = self.approval
        async with _state(self.owner, self.sid) as (db, scope, _):
            _verify(_row(db, scope, self.sid) == (p.epoch, self.target))
            row = db.execute("SELECT current_revision FROM sessions WHERE id=?", (self.sid,)).fetchone()
            _verify(row and row[0] == p.revision)
            cursor = db.execute("""INSERT OR IGNORE INTO desktop_inference_turns
                (request,scope,sid,epoch,inference,target,digest,message,state,created)
                VALUES (?,?,?,?,?,?,?,?,'reserved',?)""",
                (p.request_id, scope, self.sid, p.epoch, p.rid, canonical(self.target).decode(),
                 signature, message_id, time.time()))
            _verify(cursor.rowcount == 1, "duplicate")

    async def advance(self, old, new, *, action=None, reason=""):
        p = self.approval
        async with _state(self.owner, self.sid) as (db, scope, _):
            _verify(_row(db, scope, self.sid) == (p.epoch, self.target))
            if new in ("dispatch", "confirming", "executing") and ServerState.session_cancelled(self.sid):
                raise asyncio.CancelledError
            if new == "dispatch":
                row = db.execute("SELECT current_revision FROM sessions WHERE id=?", (self.sid,)).fetchone()
                _verify(row and row[0] == p.revision + 1 and time.time() < p.expires)
            cursor = db.execute("""UPDATE desktop_inference_turns SET state=?,reason=?,action=coalesce(?,action)
                  WHERE request=? AND scope=? AND sid=? AND inference=? AND state=?""",
                  (new, reason, action, p.request_id, scope, self.sid, p.rid, old))
            _verify(cursor.rowcount == 1, "outcome_unknown")


async def prepare(websocket, owner, sid, request, request_id, model, runtime_id):
    """Reject both missing proofs and a stale client trying to use a fallback."""
    remote = model.startswith("site:") or "site_turn" in request
    if not remote and not (site.available() and getattr(websocket.state, "desktop_gate", None)):
        return None
    if remote:
        drafts.trusted_window(websocket)
    if not remote and not await SessionManager.get(sid, **_session_owner_kwargs(owner, include_workspace=True)):
        return None
    epoch, target = await current_choice(owner, sid)
    if not remote and not target:
        return None
    _verify(remote and target and request.get("desktop_draft") and runtime_id == "tcode-native"
            and not any(request.get(k) for k in ("async_continuation_id", "round_ref", "selected_skills",
                                                  "output_format", "outcome_contract", "file_refs"))
            and not site_history_restricted(request), "permission_denied")
    p = Approval.model_validate(request["site_turn"])
    _verify(p.epoch == epoch and p.workspace_id == owner.workspace_id and p.session_id == sid
            and p.request_id == request_id and p.message == request["message"]
            and p.ref == model == target["ref"])
    plan = Plan(owner, p, target, drafts.trusted_window(websocket))
    await plan.rebuild(initial=True)
    await site.call("check", target=target)
    return plan


def site_history_restricted(request):
    from .site_history import restricted
    return bool(restricted(request) or request.get("research_context") or request.get("wiki_context"))


@router.post("/status")
async def status(request: Request, payload: Lookup, response: Response):
    owner = _owner(request, payload, response)
    sid = payload.session_id
    async with _state(owner, sid) as (db, scope, _):
        current = _choice(db, scope, sid)[1]
        row = db.execute("""SELECT request,inference,state,reason,action,target FROM desktop_inference_turns
                WHERE scope=? AND sid=? AND (?='' OR request=?) ORDER BY created DESC LIMIT 1""",
                (scope, sid, payload.request_id, payload.request_id)).fetchone()
        if not row:
            return {"status": "not_found"}
        target = decode(row[5])
        active = ServerState.active_chat_request_ids.get(sid) == row[0]
        state = row[2]
        if not active and state not in ("completed", "refused", "cancelled", "failed", "executed"):
            state = "unknown"
    data = {"request_id": row[0], "inference_id": row[1], "status": state, "reason_code": row[3],
            "action": bool(row[4]), "origin": target["origin"], "model": target["id"]}
    if current == target:
        try:
            receipt = await site.call("status", target=target, rid=row[1])
            data["remote_status"] = receipt.get("status")
        except site.InferenceError as exc:
            data["remote_error"] = exc.code
    return data
