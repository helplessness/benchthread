"""Primary desktop frame only. Selection is separate from provider defaults.

Reservations, selections and action receipts live in the existing session
database. The raw approved prompt, paths, pixels and credentials do not.
"""
from __future__ import annotations

import asyncio
import hmac
import time
import uuid
from contextlib import ExitStack, asynccontextmanager, contextmanager
from dataclasses import dataclass

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import Field

from ..file_lock import StateLockBusy
from ..protocol.inference import ID, Strict, canonical, decode
from ..providers import site
from ..session.manager import SessionManager
from . import desktop_drafts as drafts, desktop_permissions, workdirs
from .auth import require_current_user
from .inference_sources import Selection, assemble, preview_content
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
CREATE TABLE IF NOT EXISTS desktop_side_local(
 scope TEXT NOT NULL, sid TEXT NOT NULL, model TEXT NOT NULL, PRIMARY KEY(scope,sid));
CREATE TRIGGER IF NOT EXISTS desktop_side_inference_accept AFTER INSERT ON messages
WHEN NEW.role='user' AND json_valid(NEW.message_json)
BEGIN
 UPDATE desktop_inference_turns SET state='accepted'
 WHERE state='reserved' AND sid=NEW.session_id AND message=json_extract(NEW.message_json,'$.id')
 AND EXISTS(SELECT 1 FROM desktop_pending d WHERE d.request_id=request AND d.scope=desktop_inference_turns.scope
            AND d.target_session=sid AND d.message_id=message AND d.kind='side');
END;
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


class Select(Choice):
    local_model: str = Field(default="", max_length=240)


class SiteCatalog(Scope):
    official: bool
    allow_read: bool
    revision: str = Field(min_length=1, max_length=64)


class SiteSwitch(SiteCatalog):
    epoch: str = Field(max_length=32)
    ref: str = Field(pattern=r"^site:[a-f0-9]{64}$")
    confirm: bool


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


def _inference_store(owner, sid, **kwargs):
    if sid.startswith("side-"):
        kwargs["allow_side"] = True
    return drafts._open(owner, sid, **kwargs)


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
                opened = stack.enter_context(_inference_store(owner, sid))
            except StateLockBusy:
                continue
            yield opened
            return
        raise HTTPException(409, "state_lock_busy")


def _choice(db, scope, sid):
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='desktop_side_inference_accept'").fetchone():
        db.executescript(_SCHEMA)
        db.execute("BEGIN IMMEDIATE")
    return _row(db, scope, sid)


def _read_choice(owner, sid):
    with _inference_store(owner, sid, read_only=True) as (db, scope, _):
        # Only a selection or a write needs to install the inference schema.
        if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='desktop_model_choices'").fetchone():
            return "", None
        return _row(db, scope, sid)


async def current_choice(owner, sid):
    from ..providers import subscriptions
    if subscriptions.active():
        # Keep prior site preferences on disk. Do not advertise, select or refresh a
        # remote inference recipient under an exclusive desktop grant.
        return "", None
    # Cold-session verification can hold the event lock for several seconds.
    # Use the existing bounded worker wait, never replay a claim or a model call.
    try:
        return await asyncio.to_thread(_read_choice, owner, sid)
    except StateLockBusy as exc:
        raise HTTPException(409, exc.code) from None


def _side_local(owner, sid):
    from ..providers import subscriptions
    if subscriptions.active():
        return subscriptions.current_profile().ref
    with drafts._open(owner, sid, read_only=True, allow_side=True) as (db, scope, _):
        if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='desktop_side_local'").fetchone():
            return ""
        row = db.execute("SELECT model FROM desktop_side_local WHERE scope=? AND sid=?", (scope, sid)).fetchone()
        return row[0] if row else ""


async def inherit_side(owner, parent, child, expected):
    if not expected[1]:
        return
    async with _state(owner, child) as (db, scope, _):
        _choice(db, scope, child)
        drafts._side(db, scope, parent, child)
        _verify(_row(db, scope, parent) == expected)
        db.execute("INSERT INTO desktop_model_choices VALUES (?,?,?,?)",
                   (scope, child, uuid.uuid4().hex, canonical(expected[1]).decode()))


def managed(target):
    return bool(target and target.get("official") and target.get("catalog"))


async def side_default(owner, parent, payload):
    if not site.available():
        return None
    choice = await current_choice(owner, parent.id)
    if not choice[1]:
        return None
    _verify(managed(choice[1]) and not parent.parent_id and payload.create_only
            and not payload.file_refs and not payload.output_format and not payload.outcome_contract,
            "请先打开独立旁支，再添加需要发送的附件。")
    return choice


async def side_model(session):
    """Resolve an explicit BYO choice only in the original workspace, never the global default."""
    if not (session.metadata or {}).get("side_question"):
        return None
    if not site.available():
        _verify(not session.metadata.get("side_isolated"), "无法核对旁支模型，请重新连接。")
        return None
    owner = workdirs.WorkspaceContext(session.tenant_id, session.user_id, session.workspace_id)
    await require_local_model(session)
    local = await asyncio.to_thread(_side_local, owner, session.id)
    _verify(local or not session.metadata.get("side_isolated"), "请选择旁支模型。")
    if not local:
        return None
    from .catalog_api import chat_model_catalog
    parent = await _session(owner, session.parent_id)
    _verify(any(m["id"] == local for m in chat_model_catalog(parent.workdir, "")["models"]),
            "旁支模型不可用，请重新选择。")
    return parent.workdir, local


async def check_side_choice(session, expected):
    """Last check before setting running. Selection also takes this write lock."""
    if not site.available():
        _verify(not expected and not session.metadata.get("side_isolated"), "无法核对旁支模型，请重新连接。")
        return
    owner = workdirs.WorkspaceContext(session.tenant_id, session.user_id, session.workspace_id)
    async with _state(owner, session.id) as (db, scope, _):
        from ..providers import subscriptions
        grant = subscriptions.read_state()
        if grant["selected"]:
            # Keep the old site preference dormant. The new side request
            # must match the exact grant shown when its draft was approved.
            _verify(grant["selected"] != subscriptions.PAUSED and expected and expected == grant.get("revision"),
                    "旁支模型已变化，请重新发送。")
        else:
            _verify(_choice(db, scope, session.id) == (expected or "", None), "旁支模型已变化，请重新发送。")


async def auxiliary_context(session):
    """A previous local Agent can remain cached across model switches. Its
    predictions must not be used or delivered under another selection.
    """
    if not site.available():
        return ""
    owner = workdirs.WorkspaceContext(session.tenant_id, session.user_id, session.workspace_id)
    epoch, selected = await current_choice(owner, session.id)
    return None if selected else epoch


async def require_local_model(session):
    if await auxiliary_context(session) is None:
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
    from ..providers import subscriptions
    if not subscriptions.active() and not payload.local_only and site.available():
        groups = await _call("models")
        epoch, selected = await current_choice(owner, sid)
        if subscriptions.active():
            groups, epoch, selected = [], "", None
    value = {"groups": groups, "selected": selected, "epoch": epoch}
    if sid.startswith("side-") and not selected:
        state = subscriptions.read_state()
        value["local_model"] = await asyncio.to_thread(_side_local, owner, sid)
        _verify(state == subscriptions.read_state())
        if state["selected"]:
            value.update(groups=[], epoch=state.get("revision", ""))
    return value


def _save_choice(db, scope, sid, previous, target, local=""):
    _verify(not ServerState.is_running(sid) and _choice(db, scope, sid)[0] == previous)
    epoch = uuid.uuid4().hex
    db.execute("INSERT OR REPLACE INTO desktop_model_choices VALUES (?,?,?,?)",
               (scope, sid, epoch, canonical(target).decode() if target else None))
    if local:
        db.execute("INSERT OR REPLACE INTO desktop_side_local VALUES(?,?,?)", (scope, sid, local))
    elif sid.startswith("side-"):
        db.execute("DELETE FROM desktop_side_local WHERE scope=? AND sid=?", (scope, sid))
    return epoch


async def _check_site_session(owner, sid):
    from .goal_mode import ACTIVE, public_goal
    session = await _session(owner, sid)
    _verify((public_goal(session) or {}).get("status") not in ACTIVE, "context_stale")
    return session


def _stage_choice(owner, sid, epoch, target):
    @contextmanager
    def stage():
        with _inference_store(owner, sid) as (db, scope, _):
            _save_choice(db, scope, sid, epoch, target)
            yield
    return stage


async def restore_personal(actor, scope):
    """Restoring personal models in a composer must not revive its dormant site."""
    query = Scope.model_validate(scope)
    _verify(actor and workdirs.sanitize_workdir_name(query.workspace_id) == query.workspace_id)
    owner = workdirs.WorkspaceContext(actor.tenant_id, actor.user_id, query.workspace_id)
    epoch, saved = await asyncio.to_thread(_read_choice, owner, query.session_id)
    if saved:
        await _check_site_session(owner, query.session_id)
        return _stage_choice(owner, query.session_id, epoch, None)
    return None


async def subscription_catalog(actor, payload, *, selecting):
    """Native settings IPC only. Return metadata, never a send approval or saved recipient."""
    query = (SiteSwitch if selecting else SiteCatalog).model_validate(payload)
    _verify(actor and query.allow_read and (not selecting or query.confirm), "请确认要查看或切换的来源。")
    _verify(workdirs.sanitize_workdir_name(query.workspace_id) == query.workspace_id)
    owner = workdirs.WorkspaceContext(actor.tenant_id, actor.user_id, query.workspace_id)
    sid = query.session_id
    epoch, _ = await asyncio.to_thread(_read_choice, owner, sid)
    if selecting:
        _verify(query.epoch == epoch, "会话的模型已变化，请重新选择。")
        session = await _check_site_session(owner, sid)
    _verify(not sid.startswith("side-") or query.official, "侧聊仅支持已授权的官方模型。")
    _verify(site.available(), "请先连接服务器。")
    groups = await _call("models", official=query.official)
    _verify(all(bool(g.get("official")) == query.official for g in groups), "来源已变化，请刷新模型。")
    if not selecting:
        # The menu has no need for account identifiers or an inference target.
        def display(group):
            result = {k: group[k] for k in ("label", "origin", "official", "balance", "error") if k in group}
            result["models"] = [
                {k: item[k] for k in ("ref", "name", "official", "catalog") if k in item}
                for item in group["models"] if bool(item.get("official")) == query.official
                and (not sid.startswith("side-") or managed(item))
            ]
            return result
        return {"groups": [display(g) for g in groups], "epoch": epoch}
    target = next((t for group in groups for t in group["models"] if t["ref"] == query.ref), None)
    _verify(target and bool(target.get("official")) == query.official, "所选模型已不可用，请重新选择。")
    if sid.startswith("side-"):
        _verify(session.metadata.get("side_question") and managed(target))

    return _stage_choice(owner, sid, epoch, target)


@router.post("/select")
async def select(request: Request, payload: Select, response: Response):
    owner = _owner(request, payload, response)
    sid = payload.session_id
    target = None
    from ..providers import subscriptions
    if subscriptions.active():
        raise HTTPException(409, "请在本机订阅与模型设置中切换来源。")
    if payload.ref:
        _verify((await current_choice(owner, sid))[0] == payload.epoch)
        await _check_site_session(owner, sid)
        groups = await _call("models")
        target = next((t for group in groups for t in group["models"] if t["ref"] == payload.ref), None)
        _verify(target, "authorization_revoked")
    local = getattr(payload, "local_model", "")
    if local:
        from .catalog_api import chat_model_catalog
        session = await _session(owner, sid)
        _verify(not target and session.parent_id and session.metadata.get("side_question"))
        parent = await _session(owner, session.parent_id)
        _verify(any(m["id"] == local for m in chat_model_catalog(parent.workdir, "")["models"]))
    if sid.startswith("side-"):
        session = await _session(owner, sid)
        _verify(session.metadata.get("side_question") and (managed(target) or local))
    async with _state(owner, sid) as (db, scope, _):
        _verify(not subscriptions.active(), "模型来源已变化，请重新选择。")
        epoch = _save_choice(db, scope, sid, payload.epoch, target, local)
    return {"selected": target, "epoch": epoch, **({"local_model": local} if local else {})}


def _proof(gate, approval, target, body, versions):
    # A proof is bound to a single launch, actor, project generation (epoch
    # cannot survive recreation), session revision, intent and exact content.
    payload = [approval.model_dump(exclude={"proof"}), target, body.model_dump(exclude_none=True), versions]
    return hmac.digest(gate.token.encode(), b"site-send-v1:" + canonical(payload), "sha256").hex()


async def _assemble_turn(approval, session, owner, target):
    selection = approval.selection
    root = None
    if (session.metadata or {}).get("side_question"):
        _verify(managed(target) and session.parent_id and selection.agent and not selection.sources
                and not selection.reports and not selection.history, "permission_denied")
        if selection.files:
            from .side_chat_context import side_chat_directory
            _verify((session.metadata.get("agent_workspace") or {}).get("isolated") is True
                    and selection.conversation and
                    approval.message.startswith(selection.text + "\n\n### File: "), "permission_denied")
            root = await side_chat_directory(owner, session.id, parent_id=session.parent_id)
        else:
            _verify(selection.text == approval.message, "context_stale")
    return await asyncio.to_thread(assemble, selection, session, owner, approval.rid, target, side_root=root)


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
        body, versions = await _assemble_turn(approved, session, owner, target)
    except site.InferenceError as exc:
        raise HTTPException(409, exc.code) from None
    _verify(await current_choice(owner, sid) == (epoch, target) and session.current_revision == revision)
    approved.proof = _proof(drafts.trusted_window(request), approved, target, body, versions)
    return {"approval": approved, "target": target, **preview_content(body, session, payload.selection)}


@dataclass
class Plan:
    owner: workdirs.WorkspaceContext
    approval: Approval
    target: dict
    gate: object
    side_parent: str = ""

    @property
    def sid(self):
        return self.approval.session_id

    async def rebuild(self, *, initial=False):
        p = self.approval
        session = await _session(self.owner, self.sid)
        expected = p.revision if initial else p.revision + 1
        _verify(expected == session.current_revision)
        body, versions = await _assemble_turn(p, session, self.owner, self.target)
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

    async def record_step(self, rid):
        # Keep the initial one-use approval immutable. On reconnect query the
        # current model call, not a completed call that only requested a tool.
        await self.advance("dispatch", "dispatch", step=rid)

    async def advance(self, old, new, *, action=None, reason="", step=None):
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
            if step:
                db.execute("""CREATE TABLE IF NOT EXISTS desktop_inference_steps(
                    root TEXT PRIMARY KEY REFERENCES desktop_inference_turns(inference), latest TEXT NOT NULL)""")
                db.execute("INSERT OR REPLACE INTO desktop_inference_steps VALUES (?,?)", (p.rid, step))


async def prepare(websocket, owner, sid, request, request_id, model, runtime_id, *, side_parent=""):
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
    _verify(remote and target and (request.get("desktop_draft") or side_parent) and runtime_id == "tcode-native"
            and not any(request.get(k) for k in ("async_continuation_id", "round_ref", "selected_skills",
                                                  "output_format", "outcome_contract", "file_refs"))
            and not site_history_restricted(request), "permission_denied")
    p = Approval.model_validate(request["site_turn"])
    _verify(p.epoch == epoch and p.workspace_id == owner.workspace_id and p.session_id == sid
            and p.request_id == request_id and p.message == request["message"]
            and p.ref == model == target["ref"])
    if side_parent:
        session = await _session(owner, sid)
        _verify(session.parent_id == side_parent and session.metadata.get("side_question"))
    else:
        _verify(not (await _session(owner, sid)).metadata.get("side_question"))
    plan = Plan(owner, p, target, drafts.trusted_window(websocket), side_parent)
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
        latest = None
        if db.execute("SELECT 1 FROM sqlite_schema WHERE name='desktop_inference_steps'").fetchone():
            latest = db.execute("SELECT latest FROM desktop_inference_steps WHERE root=?", (row[1],)).fetchone()
        active = ServerState.active_chat_request_ids.get(sid) == row[0]
        state = row[2]
        if not active and state not in ("completed", "refused", "cancelled", "failed", "executed"):
            state = "unknown"
    data = {"request_id": row[0], "inference_id": row[1], "status": state, "reason_code": row[3],
            "action": bool(row[4]), "origin": target["origin"], "model": target["id"]}
    if current == target:
        try:
            receipt = await site.call("status", target=target, rid=latest[0] if latest else row[1])
            data["remote_status"] = receipt.get("status")
        except site.InferenceError as exc:
            data["remote_error"] = exc.code
    return data
