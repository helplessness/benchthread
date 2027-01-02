"""Metered, one-attempt Go requests. An ambiguous result cannot authorize another request."""
from __future__ import annotations

import asyncio
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
import hashlib
import json
import math
import os
import sqlite3
import threading
import time
from uuid import uuid4

import httpx

from ..atomic_storage import file_transaction
from .go_profile import BASE_URL, ROOT, GoBlocked, GoRateLimited, Profile, USER_AGENT, current_profile
from .opencode_go import opencode_go_headers
from ..runtime.model_calls import call_context, observe_http_attempt

ROUTES = {"chat": BASE_URL + "/chat/completions", "embedding": BASE_URL + "/embeddings",
          "decision": ROOT + "/systemone/v1/systemone"}

# Indexing can run in daemon threads which outlive the originating chat.
# Keep the process alive for their receipts, but never submit a new POST at exit.
_gate = threading.Condition()
_closing = False
_inflight = set()


def require_admission():
    if _closing:
        raise GoBlocked("工作台正在关闭，已阻止新的 Go 请求。")


def start_admission():
    global _closing
    with _gate:
        _closing = False


def stop_admission():
    global _closing
    with _gate:
        _closing = True


async def drain(timeout=4.0):
    stop_admission()
    with _gate:
        if not _inflight:
            return True

    def wait():
        with _gate:
            return _gate.wait_for(lambda: not _inflight, timeout=timeout)

    return await asyncio.to_thread(wait)


def _digest(text):
    return hashlib.sha256(str(text).encode()).hexdigest() if text else ""


@contextmanager
def ledger(profile: Profile):
    # Co-located with the host profile, never a model-controlled project artifact.
    path = profile.directory / "usage.sqlite3"
    if path.is_symlink():
        raise GoBlocked("Go 用量记录路径无效")
    with closing(sqlite3.connect(path, timeout=5)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("""CREATE TABLE IF NOT EXISTS go_calls(
            id TEXT PRIMARY KEY, created REAL, pid INTEGER, account TEXT, revision TEXT,
            kind TEXT, model TEXT, endpoint TEXT, session TEXT, stage TEXT, parent_call TEXT,
            status TEXT, http_status INTEGER, source TEXT, cost REAL, allowance REAL, list_cost REAL,
            tokens INTEGER, reported_model TEXT, finished REAL, meters TEXT)""")
        db.execute("""CREATE TABLE IF NOT EXISTS go_quarantine(
            id TEXT PRIMARY KEY REFERENCES go_calls(id), reviewed REAL NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS go_pauses(
            account TEXT PRIMARY KEY, resume_at REAL NOT NULL)""")
        db.execute("BEGIN IMMEDIATE")
        yield db


def _resume_at(db, profile):
    row = db.execute("SELECT resume_at FROM go_pauses WHERE account=? AND resume_at>?",
                     (profile.account, time.time())).fetchone()
    return row[0] if row else None


def _retry_time(value):
    now = time.time()
    try:
        seconds = int(value) if value and value.isdecimal() else parsedate_to_datetime(value).timestamp() - now
        if 0 < seconds < 10**9:
            return now + seconds
    except (TypeError, ValueError, OverflowError, AttributeError):
        pass
    return now + 60


def _live(pid):
    if pid == os.getpid():
        return True
    if os.name == "nt":
        # os.kill(pid, 0) on Windows can terminate the process.
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _amount(n):
    return n if type(n) in (int, float) and math.isfinite(n) and n >= 0 else None


@dataclass
class Attempt:
    profile: Profile
    kind: str
    session: str
    stage: str = ""
    id: str = ""
    status: int | None = None
    done: bool = False
    connected: bool = False
    sending: bool = False
    stream_usage: tuple | None = None
    _meters: dict = field(default_factory=dict)

    def trace(self, event, info):
        # No request content, credentials or stack traces go into the ledger.
        if event.endswith((".connect_tcp.started", ".start_tls.started")):
            self.connected = True
        if event.endswith(".send_request_headers.started"):
            self.sending = True

    async def trace_async(self, event, info):
        self.trace(event, info)

    @property
    def model(self):
        return self.profile.model if self.kind == "chat" else getattr(self.profile, self.kind)

    @property
    def url(self):
        return ROUTES[self.kind]

    def __enter__(self):
        # Use the same lock order as account changes / disconnection. A
        # successful exit must not race an earlier preflight resuming a POST.
        with _gate, file_transaction(self.profile.directory / "profile.json"):
            require_admission()
            if not self.model or current_profile() != self.profile:
                raise GoBlocked("Go 订阅授权或模型已变更")
            self._register()
            _inflight.add(self.id)
        return self

    def _register(self):
        trace = call_context.get() or {}
        with ledger(self.profile) as db:
            if resume_at := _resume_at(db, self.profile):
                raise GoRateLimited(f"Go 已暂停，请在 {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(resume_at))} 后继续。")
            pending = db.execute("""SELECT status,pid,q.id IS NOT NULL AS retired
                FROM go_calls LEFT JOIN go_quarantine q USING(id) WHERE account=?
                AND status IN ('sending','unverified','wrong_source') AND (q.id IS NULL OR session=?)""",
                (self.profile.account, _digest(trace.get("session_id") or self.session)))
            for row in pending:
                if row["retired"]:
                    raise GoBlocked("此会话已隔离，不能重发。请新建会话继续使用 Go。")
                if row["status"] != "sending" or not _live(row["pid"]):
                    raise GoBlocked("Go 存在待核实的请求，已暂停。请在主机订阅设置中核对中断记录。")
            self.id = uuid4().hex
            db.execute("""INSERT INTO go_calls
                (id,created,pid,account,revision,kind,model,endpoint,session,stage,parent_call,status,meters)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,'sending',?)""",
                (self.id, time.time(), os.getpid(), self.profile.account, self.profile.revision, self.kind,
                 self.model, self.url, _digest(trace.get("session_id") or self.session),
                 str(trace.get("stage") or self.stage or self.kind)[:80], trace.get("call_id") or "",
                 json.dumps(self._meters)))
        observe_http_attempt(0)

    def headers(self, key):
        return {**opencode_go_headers(BASE_URL, self.session), "User-Agent": USER_AGENT,
                "Authorization": "Bearer " + key, "Content-Type": "application/json"}

    def start(self, status, headers=None):
        self.status = status
        if status != 200:
            if status in (400, 401, 402, 403, 404, 413, 422, 429):
                resume = _retry_time((headers or {}).get("retry-after")) if status == 429 else None
                self.finish("rejected", resume_at=resume)
            if status == 429:
                raise GoRateLimited("OpenCode Go 订阅额度不足或请求限流（HTTP 429），已暂停。")
            raise GoBlocked(f"OpenCode Go 订阅请求未成功（HTTP {status}），已停止，不切换模型。")

    def verify(self, usage, reported_model=None, *, final=True):
        usage = usage if isinstance(usage, dict) else {}
        data = usage.get("opencode") or {}
        if not isinstance(data, dict):
            data = {}
        source = data.get("billing_source")
        cost, allowance = _amount(usage.get("cost")), _amount(data.get("allowance"))
        valid = (source in ("go", "go-plus") and cost == 0 and allowance is not None
                 and not data.get("estimated") and reported_model == self.model)
        if valid and not final:
            return  # An incomplete stream cannot authorize tool dispatch.
        state = "verified" if valid else "wrong_source" if source or cost else "unverified"
        total = _amount(usage.get("total_tokens"))
        if total is None and all(_amount(usage.get(k)) is not None for k in ("input_tokens", "output_tokens")):
            total = usage["input_tokens"] + usage["output_tokens"]
        # NULL denotes no receipt attempt. An empty model marks a received
        # but invalid response and must never qualify for stream isolation.
        self.finish(state, source if source in ("go", "go-plus", "free", "balance", "byok") else None,
                    cost, allowance, _amount(data.get("list_cost")), total,
                    reported_model if isinstance(reported_model, str) and len(reported_model) <= 128 else "")
        if not valid and final:
            raise GoBlocked("未收到有效的 Go 订阅计费回执，已暂停所有新推理，请核对 Console 账单。")

    def finish(self, state, source=None, cost=None, allowance=None, list_cost=None, tokens=None, reported=None,
               *, resume_at=None):
        with ledger(self.profile) as db:
            if resume_at:
                db.execute("""INSERT INTO go_pauses VALUES (?,?) ON CONFLICT(account) DO UPDATE
                    SET resume_at=max(resume_at, excluded.resume_at)""", (self.profile.account, resume_at))
            db.execute("""UPDATE go_calls SET status=?,http_status=?,source=?,cost=?,allowance=?,list_cost=?,
                tokens=?,reported_model=?,finished=? WHERE id=? AND status='sending'""",
                (state, self.status, source, cost, allowance, list_cost, tokens, reported, time.time(), self.id))
        self.done = True

    def __exit__(self, *args):
        try:
            if not self.done and self.stream_usage:
                # Preserve disputed billing even on cancellation, without
                # masking GeneratorExit or accepting a partial reply.
                self.verify(*self.stream_usage, final=False)
            if not self.done:
                self.finish("not_sent" if self.connected and not self.sending and self.status is None else "unverified")
        finally:
            with _gate:
                _inflight.discard(self.id)
                _gate.notify_all()


def _recovery(row):
    if (not row or row["status"] not in ("unverified", "sending") or not row["session"]
            or any(row[k] is not None for k in ("source", "cost", "allowance", "list_cost", "tokens", "reported_model"))):
        return None
    if row["http_status"] is None:
        return "transport"
    if row["kind"] == "chat" and row["http_status"] == 200:
        return "stream"
    return None


def quarantine(profile: Profile, request_id: str, *, interrupted_stream: bool = False):
    """Operator retires one failed session permanently. Its missing receipt remains unverified."""
    profile.preflight()
    with file_transaction(profile.directory / "profile.json"), ledger(profile) as db:
        if current_profile() != profile:
            raise GoBlocked("订阅已变更，请刷新后重试。")
        row = db.execute("SELECT * FROM go_calls WHERE account=? AND id=?", (profile.account, request_id)).fetchone()
        if row and row["status"] == "sending" and not _live(row["pid"]):
            db.execute("UPDATE go_calls SET status='unverified',finished=? WHERE id=?",
                       (time.time(), request_id))
            row = db.execute("SELECT * FROM go_calls WHERE id=?", (request_id,)).fetchone()
        # A host operator may also explicitly retire an interrupted stream
        # after the server sent headers but before any final receipt. Never
        # waive a disputed charge, rejected model, or partial billing record.
        recovery = _recovery(row)
        if (not recovery or row["status"] != "unverified"
                or (recovery == "stream" and not interrupted_stream)):
            raise GoBlocked("只能隔离没有收到回执的中断请求。计费或模型异常不能解除。")
        db.execute("INSERT OR IGNORE INTO go_quarantine VALUES (?,?)", (request_id, time.time()))


def audit(profile: Profile):
    """A credential-free host view. A retired turn is never counted as verified."""
    with ledger(profile) as db:
        totals = db.execute("""SELECT COUNT(*) AS attempts,
            COUNT(*) FILTER (WHERE status='verified') AS verified,
            COALESCE(SUM(tokens) FILTER (WHERE status='verified'),0) AS tokens,
            COALESCE(SUM(cost),0) AS reported_charge,
            COALESCE(SUM(allowance) FILTER (WHERE status='verified'),0) AS allowance,
            COALESCE(SUM(list_cost) FILTER (WHERE status='verified'),0) AS list_cost,
            COUNT(*) FILTER (WHERE status='rejected') AS rejected,
            COUNT(*) FILTER (WHERE status='not_sent') AS not_sent,
            COUNT(*) FILTER (WHERE status='unverified') AS unverified,
            COUNT(*) FILTER (WHERE status='wrong_source') AS wrong_source,
            COUNT(*) FILTER (WHERE status='sending') AS sending,
            COUNT(*) FILTER (WHERE id IN (SELECT id FROM go_quarantine)) AS retired
            FROM go_calls WHERE account=?""", (profile.account,)).fetchone()
        # Keep the desktop breakdown on the same snapshot as the totals. Never
        # project session identifiers, task labels, request bodies or raw traces.
        models = db.execute("""SELECT model, kind, COUNT(*) AS verified,
            CASE WHEN COUNT(tokens)=COUNT(*) THEN SUM(tokens) END AS tokens,
            SUM(allowance) AS allowance FROM go_calls
            WHERE account=? AND status='verified' GROUP BY model, kind
            ORDER BY MAX(finished) DESC, model, kind""", (profile.account,)).fetchall()
        pending = db.execute("""SELECT *
            FROM go_calls WHERE account=? AND status IN ('unverified','wrong_source','sending')
            AND id NOT IN (SELECT id FROM go_quarantine) ORDER BY created DESC""", (profile.account,))
        fields = ("id", "created", "kind", "model", "status", "http_status")
        unresolved = [dict({k: row[k] for k in fields}, recovery=_recovery(row)) for row in pending
                      if row['status'] != 'sending' or not _live(row['pid'])]
        return {**dict(totals), "models": [dict(row) for row in models],
                "pending": unresolved, "resume_at": _resume_at(db, profile)}


def new_attempt(profile, kind, session, stage, usage):
    request = Attempt(profile, kind, (call_context.get() or {}).get("session_id") or session or uuid4().hex, stage)
    request._meters = {k: meter["percent"] for k, meter in usage.items()}
    return request


def request_json(profile: Profile, kind: str, payload: dict, *, session="", stage="", timeout=60):
    """Synchronous auxiliary calls share exactly the same account, protection, and receipt rules."""
    if kind != "embedding" or "model" in payload or payload.get("stream"):
        raise GoBlocked("Go 请求类型无效")
    try:
        with httpx.Client(trust_env=False, follow_redirects=False, timeout=timeout) as client:
            key, usage = profile.preflight(client, kind=kind)
            with new_attempt(profile, kind, session, stage, usage) as request:
                result = client.post(request.url, headers=request.headers(key), json={**payload, "model": request.model},
                                     extensions={"trace": request.trace})
                request.start(result.status_code, result.headers)
                body = result.json()
                request.verify(body.get("usage"), body.get("model"))
                return body
    except (httpx.HTTPError, ValueError, AttributeError):
        raise GoBlocked("Go 响应不完整，已暂停，不会自动重发。") from None
