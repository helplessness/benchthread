"""Ordinary native sends on a named site. No background re-dispatch.

The live session lease serializes running turns. SQLite also fences two
processes and remembers the original operation across restarts. A reservation
alone is never evidence to discard a draft. A message insert is.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
import re

from ..protocol.inference import digest
from ..session.manager import SessionManager
from ..types import Message
from ..session.store_sqlite import SessionSQLiteStore as Store
from . import site_history

_SCHEMA = """
CREATE TABLE IF NOT EXISTS site_chat_receipts(
    scope TEXT NOT NULL, sid TEXT NOT NULL, request TEXT NOT NULL,
    version TEXT NOT NULL, signature TEXT NOT NULL, message TEXT NOT NULL UNIQUE,
    accepted INTEGER, PRIMARY KEY(scope,request), UNIQUE(scope,version)
);
CREATE INDEX IF NOT EXISTS site_chat_generation ON site_chat_receipts(scope);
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


def version(session, db=None):
    # A crash *before* the user row commits leaves an unknown receipt. Fence
    # old tabs, but allow an explicit new send after the user refreshes and
    # checks the original. Never delete the old number or retry it.
    if db is None:
        with closing(Store._connect()) as connection:
            return version(session, connection)
    scope = _scope(session)
    latest = None
    if db.execute("SELECT 1 FROM sqlite_schema WHERE name='site_chat_receipts'").fetchone():
        latest = db.execute("SELECT request FROM site_chat_receipts WHERE scope=? ORDER BY rowid DESC LIMIT 1",
                            (scope,)).fetchone()
    return digest([scope, session.current_revision, latest[0] if latest else None])


def _row(db, scope, request):
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='site_chat_receipts'").fetchone():
        return None
    return db.execute("SELECT signature,message,accepted FROM site_chat_receipts WHERE scope=? AND request=?",
                      (scope, request)).fetchone()


def receipt(session, request):
    with closing(Store._connect()) as db:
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

    def check(self, db, session):
        old = _row(db, self.scope, self.request)
        if old:
            raise Conflict("duplicate" if old[0] == self.signature else "idempotency_conflict")
        if self.expected != version(session, db) or not site_history.private(session):
            raise Conflict("context_stale")

    async def admit(self, session, message_id, text, owner):
        # Even contract planning and workflow discovery can consult a model.
        # Persist the actual user message and prove the corresponding commit
        # before entering either path. A server crash here cannot auto-resend.
        def save(current):
            if SessionManager.is_archived_session(current):
                raise Conflict("context_stale")
            self.reserve(current, message_id)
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

    def reserve(self, session, message_id):
        with closing(Store._connect()) as db, db:
            if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='site_chat_accept'").fetchone():
                db.executescript(_SCHEMA)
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


def prepare(session, frame):
    rid = frame.get("request_id")
    if not (isinstance(rid, str) and re.fullmatch(r"[a-zA-Z0-9._:-]{1,160}", rid)
            and session and frame.get("session_id") == session.id and site_history.private(session)):
        raise Conflict("context_stale")
    scope = _scope(session)
    try:
        op = Send(scope, rid, frame.get("chat_version"), digest([scope, frame]))
    except (TypeError, ValueError, RecursionError):
        raise Conflict("context_stale") from None
    with closing(Store._connect()) as db:
        op.check(db, session)
    return op
