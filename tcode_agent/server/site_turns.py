"""Ordinary native sends on a named site. No background re-dispatch.

The live session lease serializes running turns. SQLite also fences two
processes and remembers the original operation across restarts. A reservation
alone is never evidence to discard a draft. A message insert is.
"""
from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import uuid
from contextlib import closing
from dataclasses import dataclass
import re

from ..protocol.inference import digest
from ..session.manager import SessionManager
from ..sqlite_runtime import connect as sqlite_connect
from ..types import Message
from ..session.store_sqlite import SessionSQLiteStore as Store
from . import site_history

_SCHEMA = """
CREATE TABLE IF NOT EXISTS site_text_draft(
    scope TEXT PRIMARY KEY, sid TEXT NOT NULL, revision INTEGER NOT NULL, text TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS site_text_ops(
    scope TEXT NOT NULL, operation TEXT NOT NULL, signature TEXT NOT NULL, revision INTEGER NOT NULL,
    PRIMARY KEY(scope,operation)
);
CREATE TABLE IF NOT EXISTS site_draft_sends(
    scope TEXT NOT NULL, request TEXT NOT NULL, revision INTEGER NOT NULL,
    PRIMARY KEY(scope,request)
);
CREATE TABLE IF NOT EXISTS site_chat_receipts(
    scope TEXT NOT NULL, sid TEXT NOT NULL, request TEXT NOT NULL,
    version TEXT NOT NULL, signature TEXT NOT NULL, message TEXT NOT NULL UNIQUE,
    accepted INTEGER, PRIMARY KEY(scope,request), UNIQUE(scope,version)
);
CREATE INDEX IF NOT EXISTS site_chat_generation ON site_chat_receipts(scope);
CREATE TABLE IF NOT EXISTS site_chat_attachments(
    message TEXT PRIMARY KEY, refs TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS site_chat_forget_attachments AFTER DELETE ON site_chat_receipts
BEGIN
    DELETE FROM site_chat_attachments WHERE message=OLD.message;
END;
CREATE TRIGGER IF NOT EXISTS site_text_accept AFTER UPDATE OF accepted ON site_chat_receipts
WHEN OLD.accepted IS NULL AND NEW.accepted IS NOT NULL
BEGIN
    UPDATE site_text_draft SET text='',revision=revision+1 WHERE scope=NEW.scope AND sid=NEW.sid
      AND revision=(SELECT revision FROM site_draft_sends WHERE scope=NEW.scope AND request=NEW.request);
END;
CREATE TRIGGER IF NOT EXISTS site_chat_accept AFTER INSERT ON messages
WHEN NEW.role='user' AND json_valid(NEW.message_json)
BEGIN
    UPDATE site_chat_receipts SET accepted=NEW.session_revision
    WHERE accepted IS NULL AND sid=NEW.session_id AND message=json_extract(NEW.message_json,'$.id');
END;
"""


class Conflict(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__({
            "idempotency_conflict": "相同请求号的内容已变化，已拒绝。请核对原请求。",
            "duplicate": "此请求已有记录。请查看会话及原请求回执，勿重复发送。",
            "outcome_unknown": "此版本已有待核实请求。请保留草稿，核对原请求。",
        }.get(code, "会话已变化。请刷新会话、核对草稿后再发送。"))


def _scope(session):
    return digest(["site-chat-v1", session.metadata["private_site"], session.tenant_id,
                   session.user_id, session.workspace_id, session.metadata["workspace_generation"],
                   session.id, str(session.created_at)])


def _schema(db):
    # Only writers call this, before BEGIN IMMEDIATE. Older sites can have
    # the draft trigger without the attachment table or its cleanup trigger.
    db.executescript(_SCHEMA)


def _text(db, scope):
    if db.execute("SELECT 1 FROM sqlite_schema WHERE name='site_text_draft'").fetchone():
        row = db.execute("SELECT revision,text FROM site_text_draft WHERE scope=?", (scope,)).fetchone()
        if row:
            return row[0], row[1]
    return 0, ""


def _reader():
    # These lookups do not own WAL checkpointing or last-writer cleanup.
    # A live read transaction must still see the latest committed turn.
    db = sqlite_connect(Store.db_path().absolute().as_uri() + "?mode=ro", uri=True, timeout=30)
    db.row_factory = sqlite3.Row
    return db


def draft(session, *, operation="", revision=None, text=None):
    """Only an explicit edit persists text. Reopening and receipt lookup never write."""
    scope = _scope(session)
    with closing(_reader() if text is None else Store._connect()) as db, db:
        if text is not None:
            _schema(db)
            db.execute("BEGIN IMMEDIATE")
            # A save can be queued before deletion and reach SQLite afterwards.
            if not db.execute("""SELECT 1 FROM sessions WHERE id=? AND tenant_id=? AND user_id=?
                                AND workspace_id=? AND created_at=?""",
                              (session.id, session.tenant_id, session.user_id,
                               session.workspace_id, session.created_at)).fetchone():
                raise Conflict("context_stale")
        if not site_history.private(session) or SessionManager.is_archived_session(session):
            raise Conflict("context_stale")
        current, saved = _text(db, scope)
        result = dict(draft_id=scope, revision=current, text=saved)
        if text is None and not operation:
            return result
        if text is None and not db.execute("SELECT 1 FROM sqlite_schema WHERE name='site_text_ops'").fetchone():
            return {"status": "not_found"}
        prior = db.execute("SELECT signature,revision FROM site_text_ops WHERE scope=? AND operation=?",
                           (scope, operation)).fetchone()
        if text is None:
            return {"status": "saved", "revision": prior[1]} if prior else {"status": "not_found"}
        signature = digest([scope, revision, text])
        if prior:
            if prior[0] != signature:
                raise Conflict("idempotency_conflict")
            return dict(draft_id=scope, revision=prior[1], current=current, operation=operation)
        if not operation or current != revision:
            raise Conflict("draft_conflict")
        db.execute("""INSERT INTO site_text_draft VALUES(?,?,?,?) ON CONFLICT(scope) DO UPDATE
                      SET revision=excluded.revision,text=excluded.text""", (scope, session.id, current+1, text))
        db.execute("INSERT INTO site_text_ops VALUES(?,?,?,?)", (scope, operation, signature, current+1))
        return dict(draft_id=scope, revision=current+1, current=current+1, operation=operation)


def history_version(session, db=None) -> tuple[str, bool]:
    # A crash *before* the user row commits leaves an unknown receipt. Fence
    # old tabs, but allow an explicit new send after the user refreshes and
    # checks the original. Never delete the old number or retry it.
    if db is None:
        with closing(_reader()) as connection:
            return history_version(session, connection)
    scope = _scope(session)
    latest = None
    if db.execute("SELECT 1 FROM sqlite_schema WHERE name='site_chat_receipts'").fetchone():
        latest = db.execute("SELECT request,accepted FROM site_chat_receipts WHERE scope=? ORDER BY rowid DESC LIMIT 1",
                            (scope,)).fetchone()
    token = digest([scope, session.current_revision, latest[0] if latest else None])
    # A task-card action must not adopt a newer version across an unknown
    # reservation, or a receipt committed after we read the transcript.
    confirmed = latest is None or (latest[1] is not None and latest[1] <= session.current_revision)
    return token, confirmed


def version(session, db=None):
    return history_version(session, db)[0]


def _row(db, scope, request):
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='site_chat_receipts'").fetchone():
        return None
    return db.execute("SELECT signature,message,accepted FROM site_chat_receipts WHERE scope=? AND request=?",
                      (scope, request)).fetchone()


def attachments(session, message_id):
    """Never derive a personal file reference from assistant Markdown or a filename."""
    with closing(_reader()) as db:
        if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='site_chat_attachments'").fetchone():
            return {}
        row = db.execute("""SELECT a.refs FROM site_chat_receipts r JOIN site_chat_attachments a USING(message)
            WHERE r.sid=? AND r.scope=? AND r.message=? AND r.accepted IS NOT NULL""",
                         (session.id, _scope(session), message_id)).fetchone()
    return json.loads(row[0]) if row else {}


def receipt(session, request):
    with closing(_reader()) as db:
        row = _row(db, _scope(session), request)
    if row is None:
        return {"status": "not_found"}
    return {"request_id": request, "status": "accepted" if row[2] is not None else "unknown",
            "user_message_id": row[1] if row[2] is not None else None, "accepted_revision": row[2]}


@dataclass(frozen=True)
class Send:
    scope: str
    request: str
    expected: str
    signature: str
    draft_revision: int | None = None
    draft_text: str = ""

    def check(self, db, session):
        old = _row(db, self.scope, self.request)
        if old:
            raise Conflict("duplicate" if old[0] == self.signature else "idempotency_conflict")
        if self.draft_revision is not None and _text(db, self.scope) != (self.draft_revision, self.draft_text):
            raise Conflict("draft_conflict")
        if self.expected != version(session, db) or not site_history.private(session):
            raise Conflict("context_stale")

    async def admit(self, session, message_id, text, owner, *, attachments=None):
        # Even contract planning and workflow discovery can consult a model.
        # Persist the actual user message and prove the corresponding commit
        # before entering either path. A server crash here cannot auto-resend.
        def save(current):
            if SessionManager.is_archived_session(current):
                raise Conflict("context_stale")
            self.reserve(current, message_id, attachments=attachments)
            item = Message("user", text, id=message_id, metadata={"source_runtime_id": "tcode-native"})
            current.messages.append(item)
            if current.display_messages:
                current.display_messages.append(item)
            return True

        if not await SessionManager.mutate(session.id, save, **owner):
            raise Conflict("context_stale")
        record = receipt(session, self.request)
        if record.get("user_message_id") != message_id:
            raise Conflict("outcome_unknown")

    def reserve(self, session, message_id, *, attachments=None):
        with closing(Store._connect()) as db, db:
            _schema(db)
            db.execute("BEGIN IMMEDIATE")
            self.check(db, session)
            row = db.execute("SELECT current_revision FROM sessions WHERE id=? AND tenant_id=? "
                             "AND user_id=? AND workspace_id=?",
                             (session.id, session.tenant_id, session.user_id, session.workspace_id)).fetchone()
            if not row or row[0] != session.current_revision:
                raise Conflict("context_stale")
            inserted = db.execute("""INSERT OR IGNORE INTO site_chat_receipts
                (scope,sid,request,version,signature,message) VALUES (?,?,?,?,?,?)""",
                (self.scope, session.id, self.request, self.expected, self.signature, message_id))
            if not inserted.rowcount:
                raise Conflict("outcome_unknown")
            if attachments:
                # Keep only the versions admitted by this turn, outside the transcript and prompt.
                db.execute("INSERT INTO site_chat_attachments VALUES(?,?)", (message_id, json.dumps(attachments)))
            if self.draft_revision is not None:
                db.execute("INSERT INTO site_draft_sends VALUES(?,?,?)", (self.scope, self.request, self.draft_revision))


class ForegroundGuidance:
    """Feed the existing Guidance v2 queue into the same authenticated Web turn loop.

    A basic site has no background executor. Only this turn's own queue may follow
    it, with a new message receipt and without inheriting attachments or approvals.
    """

    def __init__(self, session, runtime, principal):
        from ._shared import _guidance_owner_scope_from_session, _guidance_store_workdir
        self.sid = session.id
        self.owner = _guidance_owner_scope_from_session(session)
        self.workdir = _guidance_store_workdir()
        self.principal = principal
        self.run = "site-chat:" + uuid.uuid4().hex
        self.runtime = runtime
        runtime["site_chat_run"] = self.run
        self.message_id = None
        self.applying = None

    async def next_frame(self, previous):
        from ..runtime.guidance_store import GuidanceSQLiteStore
        from .state import ServerState

        if (ServerState.session_cancelled(self.sid) or not self.principal.valid()
                or not site_history.basic_project_reads() or self.runtime.get("site_chat_run") != self.run):
            return None
        session = await SessionManager.get(self.sid, tenant_id=self.owner.tenant_id,
                                           user_id=self.owner.user_id, workspace_id=self.owner.workspace_id)
        if not site_history.private(session) or SessionManager.is_archived_session(session):
            return None
        self.message_id = str(uuid.uuid4())
        item = await asyncio.to_thread(
            GuidanceSQLiteStore.claim_next_queue, session_id=self.sid, owner_id=self.run,
            foreground_run=self.run, new_turn_id="turn-" + self.message_id,
            owner=self.owner, workdir=self.workdir,
        )
        if item is None:
            return None
        self.applying, = await asyncio.to_thread(
            GuidanceSQLiteStore.mark_applying, items=[item], owner=self.owner, workdir=self.workdir,
        )
        frame = {k: previous[k] for k in ("model", "model_ref", "agent_name") if k in previous}
        frame.update(session_id=self.sid, workspace_id=self.owner.workspace_id, request_id="queue-" + item.id,
                     message=item.message, chat_version=version(session), stream=True)
        return json.dumps(frame, ensure_ascii=False)

    async def admitted(self):
        from ..runtime.guidance_store import GuidanceSQLiteStore
        await asyncio.to_thread(
            GuidanceSQLiteStore.mark_applied, items=[self.applying], effect="started_next_turn",
            owner=self.owner, workdir=self.workdir,
        )
        self.applying = None

    async def close(self):
        from ..runtime.guidance_store import GuidanceSQLiteStore
        if self.runtime.get("site_chat_run") == self.run:
            self.runtime.pop("site_chat_run", None)
        try:
            await asyncio.to_thread(GuidanceSQLiteStore.expire_site_foreground, workdir=self.workdir, run_id=self.run)
        except Exception:
            logging.getLogger(__name__).exception("Could not settle interrupted site guidance")


def prepare(session, frame):
    rid = frame.get("request_id")
    if not (isinstance(rid, str) and re.fullmatch(r"[a-zA-Z0-9._:-]{1,160}", rid)
            and session and frame.get("session_id") == session.id and site_history.private(session)):
        raise Conflict("context_stale")
    scope = _scope(session)
    try:
        revision = frame.get("saved_draft_revision")
        text = frame.get("message")
        if revision is not None and (type(revision) is not int or revision < 1 or not isinstance(text, str) or not text):
            raise Conflict("draft_conflict")
        op = Send(scope, rid, frame.get("chat_version"), digest([scope, frame]), revision, text or "")
    except (TypeError, ValueError, RecursionError):
        raise Conflict("context_stale") from None
    with closing(Store._connect()) as db:
        op.check(db, session)
    return op
