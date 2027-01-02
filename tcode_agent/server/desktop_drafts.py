"""Private text only. The WS turn is separate from the recoverable editor.

A reservation moves one revision into a pending slot. A SQLite trigger marks
that slot only in the *same commit* as the corresponding user message.
Neither streaming progress nor the browser's optimistic copy is a receipt.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from contextlib import closing, contextmanager
from typing import Literal

from fastapi import HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from ..file_lock import state_thread_lock
from ..maintenance.runtime import current
from ..session import preflight
from ..session.store_sqlite import SessionSQLiteStore as Store
from ..sqlite_runtime import connect as sqlite_connect
from . import workdirs
from .auth import require_current_user

_SCHEMA = """
CREATE TABLE IF NOT EXISTS desktop_text (
    scope TEXT NOT NULL, session_id TEXT NOT NULL, draft_id TEXT NOT NULL,
    revision INTEGER NOT NULL, text TEXT NOT NULL,
    PRIMARY KEY(scope,session_id,draft_id)
);
CREATE TABLE IF NOT EXISTS desktop_pending (
    request_id TEXT PRIMARY KEY, scope TEXT NOT NULL, session_id TEXT NOT NULL,
    draft_id TEXT NOT NULL, revision INTEGER NOT NULL, text TEXT NOT NULL,
    kind TEXT NOT NULL, digest TEXT NOT NULL, message_id TEXT UNIQUE,
    target_session TEXT, accepted_revision INTEGER, proof_id TEXT, result TEXT,
    UNIQUE(scope,session_id,draft_id,revision)
);
CREATE INDEX IF NOT EXISTS desktop_pending_session ON desktop_pending(session_id,scope);
CREATE TABLE IF NOT EXISTS desktop_text_ops (
    operation_id TEXT PRIMARY KEY, scope TEXT NOT NULL, session_id TEXT NOT NULL,
    draft_id TEXT NOT NULL, signature TEXT NOT NULL, revision INTEGER NOT NULL,
    result TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS desktop_text_receipt AFTER INSERT ON messages
WHEN NEW.role='user' AND json_valid(NEW.message_json)
BEGIN
    UPDATE desktop_pending SET accepted_revision=NEW.session_revision
    WHERE coalesce(target_session,session_id)=NEW.session_id AND kind IN ('chat','side') AND result IS NULL
    AND accepted_revision IS NULL AND proof_id IS NULL AND message_id=json_extract(NEW.message_json,'$.id')
    AND EXISTS (SELECT 1 FROM sessions s WHERE s.id=NEW.session_id
        AND s.tenant_id=json_extract(scope,'$[1]') AND s.user_id=json_extract(scope,'$[2]')
        AND s.workspace_id=json_extract(scope,'$[3]') AND s.current_revision=NEW.session_revision);
END;
"""


class Draft(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    action: Literal["read", "save", "clear", "prepare", "confirm", "unsent", "discard", "decision"] = "read"
    workspace_id: str = Field(min_length=1, max_length=160)
    session_id: str = Field("", max_length=200)
    draft_id: str = Field("", max_length=210, pattern=r"^[a-zA-Z0-9._-]*$")
    generation: int = Field(0, ge=0)
    context: str = Field("", max_length=64)
    operation_id: str = Field("", max_length=100, pattern=r"^[a-zA-Z0-9_-]*$")
    expected_revision: int = Field(0, ge=0)
    text: str = Field("", max_length=512_000)
    request_id: str = Field("", max_length=160, pattern=r"^[a-zA-Z0-9._:-]*$")
    kind: Literal["chat", "guidance", "side", "goal", "stage"] = "chat"
    digest: str = Field("", pattern=r"^([a-f0-9]{64})?$")


def _hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _match(check, code="draft_conflict"):
    if not check:
        raise HTTPException(409, code)


def trusted_window(connection):
    gate = getattr(connection.state, "desktop_gate", None)
    headers = connection.headers
    if (not gate or headers.get("origin") != gate.origin
            or len(headers.getlist("x-tcode-desktop-window")) != 1
            or not hmac.compare_digest(headers["x-tcode-desktop-window"].encode(),
                                       _hash("desktop-editor:" + gate.token).encode())):
        raise HTTPException(403, "desktop_window_required")
    return gate


@contextmanager
def _open(owner, sid, *, read_only=False, allow_side=False):
    control = current()
    _match(control and control.scope.get("desktop") == "committed"
           and (owner.tenant_id, owner.user_id) == ("local", "local-" + control.state["instance_id"]),
           "desktop_owner_required")
    root = str(control.root)
    with state_thread_lock(workdirs._WORKSPACE_MUTATION_LOCK):
        state = workdirs.workspace_state(root, owner)
        _match(state and state["status"] == "active", "workspace_unavailable")
        from .. import desktop_scope
        try:
            directory = workdirs.resolve_user_workdir_path(root, owner.workspace_id, tenant_id=owner.tenant_id,
                                                           user_id=owner.user_id)
            # session_record checks journal visibility, directory ownership and
            # generation together. Do not replay the same archive before entry.
            if sid:
                if allow_side:
                    path, workspace, meta = desktop_scope.session_record(
                        sid, tenant_id=owner.tenant_id, user_id=owner.user_id, workspace_id=owner.workspace_id)
                    # session_record also verifies the isolated execution
                    # directory, parent owner and generation for a side tab.
                    _match(str(path) == str(directory) or (
                        "execution" in workspace and meta.get("side_question")
                        and (meta.get("agent_workspace") or {}).get("control_workdir") == str(directory)))
                else:
                    _, workspace, _ = desktop_scope.session_record(sid, directory=directory)
            else:
                workspace = desktop_scope.scope(directory)
            generation = workspace["generation"]
            _match(generation == state["generation"])
        except desktop_scope.Unavailable:
            raise HTTPException(409, "session_unavailable") from None
        scope = json.dumps([control.state["instance_id"], owner.tenant_id, owner.user_id,
                            owner.workspace_id, generation], separators=(",", ":"))
        if read_only:
            # A cancelled model lookup must never leave a queued writer or run migrations.
            connection = sqlite_connect(Store.db_path(root).as_uri() + "?mode=ro", uri=True, timeout=3)
        else:
            Store.ensure_initialized(root, force_migration=False)
            connection = Store._connect(root)
        with closing(connection) as db:
            if not read_only and not db.execute("SELECT 1 FROM sqlite_schema WHERE name='desktop_text_receipt'").fetchone():
                db.executescript(_SCHEMA)
            with db:
                db.execute("BEGIN" if read_only else "BEGIN IMMEDIATE")
                if sid:
                    _match(db.execute("SELECT 1 FROM sessions WHERE id=? AND tenant_id=? AND user_id=?"
                                      " AND workspace_id=?", (sid, owner.tenant_id, owner.user_id,
                                                             owner.workspace_id)).fetchone(),
                           "session_unavailable")
                yield db, scope, generation


_WHERE = "scope=? AND session_id=? AND draft_id=?"


def _read(db, key):
    row = db.execute(f"SELECT revision,text FROM desktop_text WHERE {_WHERE}", key).fetchone()
    return (row["revision"], row["text"]) if row else (0, "")


def _pending(db, key):
    return [dict(row) for row in db.execute(
        f"SELECT request_id,revision,text,kind FROM desktop_pending WHERE {_WHERE}"
        " AND result IS NULL ORDER BY revision", key)]


def _mutate(db, key, payload):
    p = payload
    _match(p.operation_id, "operation_required")
    signature = _hash(p.model_dump_json(exclude={"context"}))
    previous = db.execute("SELECT signature,revision,result FROM desktop_text_ops WHERE operation_id=?"
                          f" AND {_WHERE}", (p.operation_id, *key)).fetchone()
    if previous:
        _match(p.action == "decision" or signature == previous["signature"], "operation_reused")
        return previous["revision"], previous["result"]
    _match(p.action != "decision", "operation_unknown")
    revision, text = _read(db, key)
    next_text = None
    if p.action in ("save", "clear", "prepare"):
        _match(p.expected_revision == revision)
        if p.action == "prepare":
            _match(p.session_id and p.request_id and p.digest and revision and p.text == text)
            _match(not db.execute("SELECT 1 FROM desktop_pending WHERE request_id=?", (p.request_id,)).fetchone(),
                   "request_reused")
            db.execute("INSERT INTO desktop_pending(request_id,scope,session_id,draft_id,revision,text,kind,digest)"
                       " VALUES(?,?,?,?,?,?,?,?)", (p.request_id, *key, revision, text, p.kind, p.digest))
        next_text = p.text if p.action == "save" else ""
        result = {"prepare": "pending", "save": "saved", "clear": "cleared"}[p.action]
    else:
        pending = db.execute(f"SELECT * FROM desktop_pending WHERE {_WHERE} AND request_id=?",
                             (*key, p.request_id)).fetchone()
        _match(pending and pending["revision"] == p.expected_revision and p.kind == pending["kind"])
        result = pending["result"]
        if not result:
            if p.action == "confirm":
                _match(pending["accepted_revision"] is not None, "receipt_unknown")
                result = "accepted"
            elif p.action == "unsent":
                # Claim and cancellation serialize. Never treat loss of a WS as a rejection.
                _match((not pending["message_id"] or pending["proof_id"] == "admission_refused")
                       and pending["accepted_revision"] is None, "receipt_unknown")
                _match(revision == pending["revision"] + 1 and not text, "editor_advanced")
                next_text, result = pending["text"], "restored"
            else:
                _match(p.action == "discard")
                result = "discarded"
            db.execute("UPDATE desktop_pending SET result=?,text='' WHERE request_id=?",
                       (result, p.request_id))
    if next_text is not None:
        revision += 1
        db.execute("INSERT INTO desktop_text VALUES(?,?,?,?,?) ON CONFLICT(scope,session_id,draft_id)"
                   " DO UPDATE SET revision=excluded.revision,text=excluded.text", (*key, revision, next_text))
    db.execute("INSERT INTO desktop_text_ops VALUES(?,?,?,?,?,?,?)",
               (p.operation_id, *key, signature, revision, result))
    return revision, result


def _side(db, scope, parent, target):
    _, tenant, user, workspace, generation = json.loads(scope)
    _match(target and target != parent and preflight.visible(target, str(current().root))
           and db.execute("SELECT 1 FROM sessions WHERE id=? AND parent_id=? AND tenant_id=? AND user_id=?"
                          " AND workspace_id=? AND json_extract(metadata_json,'$.side_question')=1"
                          " AND json_extract(metadata_json,'$.workspace_generation')=?",
                          (target, parent, tenant, user, workspace, generation)).fetchone(),
           "side_session_unavailable")


def desktop_drafts(request: Request, payload: Draft, response: Response):
    gate = trusted_window(request)
    user = require_current_user(request)
    response.headers["Cache-Control"] = "no-store"
    p = payload
    owner = workdirs.WorkspaceContext(user.tenant_id, user.user_id, p.workspace_id)
    _match(workdirs.sanitize_workdir_name(p.workspace_id) == p.workspace_id)
    with _open(owner, p.session_id) as (db, scope, generation):
        draft_id = p.draft_id or ("session" if p.session_id else uuid.uuid4().hex)
        if p.session_id:
            if draft_id not in ("session", "side.new"):
                _match(draft_id.startswith("side."))
                _side(db, scope, p.session_id, draft_id[5:])
            if p.action == "prepare" and draft_id.startswith("side."):
                # The main composer's "单独提问" reserves its own draft as a
                # side request. A side editor may never submit a main turn.
                _match(p.kind == "side")
        key = scope, p.session_id, draft_id
        context = hmac.digest(gate.token.encode(), json.dumps(key).encode(), "sha256").hex()
        decision = None
        if p.action != "read":
            _match(p.draft_id and p.generation == generation
                   and hmac.compare_digest(p.context.encode(), context.encode()), "draft_context_changed")
            number, result = _mutate(db, key, p)
            decision = {"revision": number, "result": result}
        revision, text = _read(db, key)
        drafts = [row[0] for row in db.execute(
            "SELECT draft_id FROM desktop_text WHERE scope=? AND session_id='' AND text<>'' ORDER BY rowid DESC",
            (scope,))]
        return {"workspace_id": p.workspace_id, "session_id": p.session_id, "generation": generation,
                "draft_id": draft_id, "revision": revision, "text": text, "context": context,
                "pending": _pending(db, key), "drafts": drafts, "decision": decision}


def claim(connection, owner, sid, request_id, context, message, kind="chat", target=None):
    """Reserve the exact user-message ID before native, delegated or external execution."""
    gate = trusted_window(connection)
    with _open(owner, sid) as (db, scope, _):
        draft_id = "session"
        if kind == "side":
            _side(db, scope, sid, target)
            row = db.execute("SELECT draft_id FROM desktop_pending WHERE scope=? AND session_id=? AND request_id=?",
                             (scope, sid, request_id)).fetchone()
            _match(row and row[0] in ("session", "side.new", "side." + target))
            draft_id = row[0]
        else:
            _match(not target or target == sid)
        key = scope, sid, draft_id
        expected = hmac.digest(gate.token.encode(), json.dumps(key).encode(), "sha256").hex()
        _match(isinstance(context, str) and hmac.compare_digest(context.encode(), expected.encode()))
        message_id = str(uuid.uuid4())
        cursor = db.execute(f"UPDATE desktop_pending SET message_id=?,target_session=? WHERE {_WHERE} AND request_id=?"
                            " AND kind=? AND digest=? AND message_id IS NULL AND result IS NULL",
                            (message_id, target, *key, request_id, kind, _hash(message)))
        _match(cursor.rowcount == 1, "draft_not_reserved")
        return message_id


def refuse_before_run(owner, sid, request_id, message_id):
    # Only a definitive refusal at reserve time is safe to release. Keep the
    # claimed ID so a replay cannot dispatch while a client restores its text.
    with _open(owner, sid) as (db, scope, _):
        cursor = db.execute("UPDATE desktop_pending SET proof_id='admission_refused' WHERE scope=?"
                            " AND session_id=? AND request_id=? AND message_id=? AND kind IN ('chat','side')"
                            " AND accepted_revision IS NULL AND result IS NULL",
                            (scope, sid, request_id, message_id))
        _match(cursor.rowcount == 1)


def claim_aux(request, session, kind, message, *, target=None, request_id=None):
    """Side-chat creation, unlike committing its user message, is not acceptance."""
    context = request.headers.get("x-tcode-draft-context")
    if not context:
        return None
    rid = request.headers.get("x-tcode-draft-request", "")
    _match(rid and (request_id is None or rid == request_id))
    actor = require_current_user(request)
    owner = workdirs.WorkspaceContext(actor.tenant_id, actor.user_id, session.workspace_id)
    return claim(request, owner, session.id, rid, context, message, kind, target)


def accept_aux(request, session, claim_id, proof, revision):
    if not claim_id:
        return
    _match(proof and revision)
    actor = require_current_user(request)
    owner = workdirs.WorkspaceContext(actor.tenant_id, actor.user_id, session.workspace_id)
    with _open(owner, session.id) as (db, scope, _):
        cursor = db.execute("UPDATE desktop_pending SET accepted_revision=?,proof_id=? WHERE scope=?"
                            " AND session_id=? AND message_id=? AND result IS NULL AND kind IN ('goal','guidance')",
                            (revision, proof, scope, session.id, claim_id))
        _match(cursor.rowcount == 1)
