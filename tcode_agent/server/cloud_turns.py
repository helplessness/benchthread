"""O owns a foreground Agent after admission. No client-side executor or replay.

The site receipt remains the idempotency boundary. Its supplement contains
a model binding and progress, never credentials, prompts or a second transcript.
"""
from __future__ import annotations

import asyncio
from contextlib import closing
from hashlib import sha256
import json
import logging
import uuid

from ..protocol.inference import canonical, digest
from ..providers.site import InferenceError
from ..types import ToolResult
from . import site_files, site_identity as identity, site_turns
from .desktop_permissions import request_user_approval
from .inference_turn import report
from .site_identity import require
from .state import ServerState
from .stream_activity import ReplyWait

log = logging.getLogger(__name__)
INSTANCE = uuid.uuid4().hex
LIVE = ("running", "approval", "writing")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS site_cloud_turns(
    message TEXT PRIMARY KEY, owner TEXT NOT NULL, model TEXT NOT NULL,
    process TEXT NOT NULL, state TEXT NOT NULL, steps INTEGER NOT NULL DEFAULT 1,
    tool TEXT, artifact TEXT, updated INTEGER NOT NULL
);
CREATE TRIGGER IF NOT EXISTS forget_cloud_turn AFTER DELETE ON site_chat_receipts
BEGIN
    DELETE FROM site_cloud_turns WHERE message=OLD.message;
END;
"""


def owner(p):
    grant = p.external
    require(identity.cloud_session(p), 403)
    return digest([grant.issuer, grant.subject, grant.audience, grant.link_id,
                   p.user.tenant_id, p.user.user_id])


def account_may_answer(p, sid):
    runtime = ServerState.sessions.get(sid) or {}
    return bool(p and identity.cloud_session(p) and runtime.get("cloud_owner") == owner(p))


def latest(session, p, request="", *, with_report=False):
    """One original thread, across verified device handoffs and client restarts."""
    with closing(site_turns._reader()) as db:
        if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='site_cloud_turns'").fetchone():
            return None
        row = db.execute("""SELECT c.*,r.request FROM site_chat_receipts r JOIN site_cloud_turns c USING(message)
            WHERE r.scope=? AND r.sid=? AND r.accepted IS NOT NULL AND c.owner=?
            AND (?='' OR r.request=?) AND (NOT ? OR c.artifact IS NOT NULL)
            ORDER BY r.rowid DESC LIMIT 1""",
            (site_turns._scope(session), session.id, owner(p), request, request, with_report)).fetchone()
        if row:
            return dict(row)


def status(session, p, request=""):
    row = latest(session, p, request)
    if row is None:
        return {"status": "not_found"}
    state = row["state"]
    # A process loss is not evidence that a tool didn't run. Do not spend
    # again, re-send a model prompt or reconstruct a pending approval.
    if state in LIVE and (row["process"] != INSTANCE or
            ServerState.active_chat_request_ids.get(session.id) != row["request"]):
        state = "unknown"
    result = dict(request_id=row["request"], status=state, steps=row["steps"])
    # Keep the last sealed report reachable across follow-ups. Exact receipt
    # lookups must never attach a different turn's artifact.
    report_row = row if row["artifact"] else None
    if not report_row and not request:
        report_row = latest(session, p, with_report=True)
    if report_row:
        result["report"] = json.loads(report_row["artifact"])
        result["previous_report"] = report_row["message"] != row["message"]
    return result


def begin(p, session, target, message):
    with closing(site_turns.Store._connect()) as db, db:
        db.executescript(_SCHEMA)
        created = db.execute("""INSERT INTO site_cloud_turns(message,owner,model,process,state,updated)
            SELECT message,?,?,?,'running',unixepoch() FROM site_chat_receipts
            WHERE scope=? AND sid=? AND message=? AND accepted IS NOT NULL""",
            (owner(p), target["ref"], INSTANCE, site_turns._scope(session), session.id, message))
        require(created.rowcount == 1, 409)


def advance(message, state, before=LIVE, *, step=False, tool=None, artifact=None):
    with closing(site_turns.Store._connect()) as db, db:
        marks = ",".join("?" for _ in before)
        result = db.execute(f"""UPDATE site_cloud_turns SET state=?,updated=unixepoch(),steps=steps+?,
            tool=coalesce(?,tool),artifact=coalesce(?,artifact) WHERE message=? AND process=?
            AND state IN ({marks}) AND (? IS NULL OR tool IS NULL)""",
            (state, int(step), tool, json.dumps(artifact) if artifact else None, message, INSTANCE, *before, tool))
        require(result.rowcount == 1, 409, "context_stale")


def save_report(turn, checked):
    """Create one immutable personal Artifact using O's ordinary file policy."""
    turn.check()
    p = turn.principal
    require(p.external.active(report_outage=True), 403)
    access = site_files._resolve(p)
    name = checked.arguments["filePath"]
    data = checked.arguments["content"].encode()
    file = dict(relative_path=name, size=len(data), sha256=sha256(data).hexdigest())
    # One server-side intent, one transfer. No path from the model is opened.
    token = digest(["cloud-report", owner(p), turn.message, checked.call_id])[7:]
    transfer = dict(binding=access.binding, id=token)
    access.invoke("reserve", dict(transfer, manifest=dict(kind="artifact", name=name, files=[file])))
    try:
        access.invoke("part", dict(transfer, index=0, offset=0), data)
        turn.check()
        require(p.external.active(report_outage=True), 403)
        receipt = access.invoke("seal", transfer)
        require(receipt["state"] == "sealed", 409)
        result = dict(name=name, ref=receipt["ref"])
    except BaseException:
        try:
            access.invoke("abandon", transfer)
        except Exception:
            pass  # Already sealed or authority withdrawn. Never recreate.
        raise
    advance(turn.message, "running", ("writing",), artifact=result)
    return result


async def write_report(turn, session, call, send):
    checked = report([dict(id=call.call_id, function=dict(name=call.tool_name,
                     arguments=canonical(call.arguments).decode()))])
    require(turn.approval.selection.reports and turn.target["tools"] and not session.metadata.get("plan_mode"))
    await turn.guard()
    signature = digest([turn.sid, turn.message, checked.call_id, checked.arguments])
    await asyncio.to_thread(advance, turn.message, "approval", ("running",), tool=signature)
    answer = await request_user_approval(turn.sid, "write", {
        "cloud_suggestion": True, "origin": turn.target["origin"], "model": turn.target["catalog"]["label"],
        "workspace": turn.owner.workspace_id, **checked.arguments,
    }, send=send, timeout=max(1, turn.principal.external.expires_at - identity.now()))
    if answer != "once":
        raise InferenceError("permission_denied")
    await turn.guard()
    await asyncio.to_thread(advance, turn.message, "writing", ("approval",))
    # Once an approved transfer is in flight, let the single write reach
    # a known outcome. Cancelling its waiter would not stop the worker thread.
    saving = asyncio.create_task(asyncio.to_thread(save_report, turn, checked))
    try:
        await asyncio.shield(saving)
    except asyncio.CancelledError:
        await asyncio.gather(saving, return_exceptions=True)
        raise
    except Exception as exc:
        log.warning("Cloud report unavailable (%s)", type(exc).__name__)
        raise InferenceError("write_failed") from None
    return ToolResult("生成报告", "已在当前账号的云端文件中新建报告。")


async def supervise(turn, work):
    """Retain the same server task through disconnects. Revoke even while idle."""
    child = asyncio.create_task(work(), name="cloud-agent")
    try:
        while not child.done():
            await asyncio.wait([child], timeout=5)
            if not child.done():
                await turn.guard()
        return await child
    finally:
        if not child.done():
            child.cancel()
            await asyncio.gather(child, return_exceptions=True)


def own(turn, session, work, lease):
    """Transfer the existing ServerState claim and capacity lease, without re-admission."""
    sid = turn.sid
    runtime = ServerState.get_or_create_session(sid, "build", workdir=session.workdir)
    runtime.update(tenant_id=turn.owner.tenant_id, user_id=turn.owner.user_id,
                   workspace_id=turn.owner.workspace_id, workdir=session.workdir,
                   cloud_owner=owner(turn.principal))
    released = False

    def finish(task):
        nonlocal released
        if not released:
            released = True
            if ServerState.finish_chat_turn(sid, task) or sid not in ServerState.turn_tasks:
                runtime.pop("cloud_owner", None)
            lease.release()

    async def execute():
        wait = ReplyWait(session)
        supervisor = asyncio.create_task(supervise(turn, work))
        try:
            await wait.next(supervisor, None)
        finally:
            if not supervisor.done():
                supervisor.cancel()
                await asyncio.gather(supervisor, return_exceptions=True)
            wait.release()
            finish(asyncio.current_task())

    def closed(task):
        # Also release a lease if cancelled before the coroutine's first tick.
        finish(task)
        if not task.cancelled():
            task.exception()

    task = asyncio.create_task(execute(), name="cloud-session")
    ServerState.set_turn_task(sid, task)
    task.add_done_callback(closed)
    return task
