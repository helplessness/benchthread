"""Optional Web session link. No desktop path or private session is a station credential."""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from dataclasses import replace
from datetime import datetime, timezone

from fastapi import HTTPException

from ... import desktop_scope
from ...protocol.compute import Action, receipt_key
from ...protocol.inference import digest
from ...runtime import task_runtime_db as index
from ...runtime.jobs import (
    JobAccessError,
    JobCancellationUnsupported,
    JobCursorConflict,
    JobRecord,
    TaskRuntimeJobProvider,
)
from ...runtime.task_runtime import (
    TASK_RUNTIME_TERMINAL_STATUSES,
    TaskRuntimeStore,
    task_runtime_id_for_external_job,
)
from .catalog import Rejected, require
from .storage import station_io


def _link_subject(actor, sids):
    if actor.device:
        from .. import auth
        with auth._connect() as db:
            require(db.execute("SELECT 1 FROM site_studio_access WHERE device=?", (actor.device,)).fetchone(),
                    403, "forbidden")
    require(all(re.fullmatch(r"[\w.:-]{1,160}", sid) for sid in sids), 403, "forbidden")
    return actor.check()


def session_link(actor, sid):
    user = _link_subject(actor, [sid])
    try:
        path, context, _ = desktop_scope.session_record(sid, tenant_id=user.tenant_id, user_id=user.user_id)
    except desktop_scope.Unavailable:
        raise Rejected(404, "not_found") from None
    return path, dict(session_id=sid, workspace_id=context["workspace_id"], generation=context["generation"])


def _stamp(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat()


def queue_outcome(job):
    # Only an authoritative pre-dispatch expiry proves there was no execution.
    # Do not expose diagnostic details or infer this from a client timeout.
    if (job["execution_state"] == "failed" and job["check_state"] == "known"
            and job.get("reason_code") == "expired_before_send"):
        return {"reason_code": "expired_before_send"}
    return {}


def _job_status(job):
    """A worker exit is not final while its outputs still await publication."""
    if job["execution_state"] == "succeeded" and job.get("publication_state") == "pending":
        return "running" if job["check_state"] == "known" else "pending"
    return {"succeeded": "completed", "dispatching": "queued"}.get(
        job["execution_state"], job["execution_state"]
    )


def _issue(job, link):
    """Use the board's existing wire format. Never enqueue a second tracker issue."""
    key = job["execution_id"]
    status = _job_status(job)
    pending = bool(job["stop_origin"]) and status not in TASK_RUNTIME_TERMINAL_STATUSES
    saving = job["execution_state"] == "succeeded" and job["publication_state"] == "pending"
    workspace = dict(
        workspace_id=link["workspace_id"] if link else "", session_id=link["session_id"] if link else "",
        tool=job["target_server"], task_type=job["target_tool"], job_id=key,
        job_ref=dict(broker="tcode-site", job_id=key), issue_identifier=key,
        issue_state=status, tracker_status=status, status=status, lifecycle_status=status,
        submitted_at=job["accepted_at"], execution_channel="job-protocol",
        action_policy=dict(cancel="cancel" in job["allowed_actions"], delete=job.get("board_delete", False)),
    )
    workspace.update(queue_outcome(job))
    if not link:
        workspace["site_execution"] = dict(attempt=job["attempt"], revision=job["revision"],
                                           timeline=job.get("timeline", []))
    elif "timeline" in job:
        # A single, session-bound receipt can render its station timeline
        # immediately. Ordinary board pages stay compact.
        workspace["timeline"] = job["timeline"]
    if pending:
        workspace["cancellation"] = dict(state="pending")
    if job["started_ms"] is not None:
        workspace["started_at"] = _stamp(job["started_ms"])
    summary = ""
    if saving:
        workspace["transfer_state"] = "publishing" if status == "running" else "publication_held"
        summary = ("计算已完成，正在保存结果。" if status == "running"
                   else "计算已完成，结果尚未发布。请联系站点管理员核对，无需重复提交。")
    elif status in TASK_RUNTIME_TERMINAL_STATUSES:
        workspace["completed_at"] = _stamp(job["updated_ms"])
        artifact = job.get("artifact")
        if status == "completed" and (artifact or job.get("result") is not None):
            workspace["result_revision"] = job["revision"]
        if artifact:
            workspace["transfer_state"] = "catalog"
            workspace["artifact_catalog"] = dict(source="site", total_files=artifact["count"], ref=artifact["ref"])
            summary = f"已生成 {artifact['count']} 个文件，可按需下载。"
        elif job.get("result") is not None:
            # An input-only file grant can still produce a plain JSON result.
            summary = json.dumps(job["result"], ensure_ascii=False)[:2000]
        elif job["file_required"] and status == "completed":
            summary = "计算已完成，暂时无法读取结果文件。"
    else:
        # Keep the handoff hint conditional on the same proof and deadlines
        # as a single job read. This contains no file contents or credentials.
        workspace["handoff"] = {k: job[k] for k in (
            "execution_id", "instance_id", "request_id", "acceptance", "attempt", "revision",
            "execution_state", "handoff_state", "check_state", "stop_origin",
            "time_limits", "run_deadline_ms",
        )}
        if job["check_state"] != "known" and not pending:
            workspace["recovery"] = dict(state="retry_wait")
    return dict(id=key, identifier=key, title=job["target_label"], state=status, tracker_status=status,
                created_at=job["accepted_at"], updated_at=_stamp(job["updated_ms"]),
                execution_channel="job-protocol", result_summary=summary, workspace=workspace)


def _page_links(actor, jobs):
    sids = {job["session"]["session_id"] for job in jobs if job["session"]}
    if not sids:
        return {}
    try:
        user = _link_subject(actor, sids)
        records = desktop_scope.session_records(sids, tenant_id=user.tenant_id, user_id=user.user_id)
    except Rejected as exc:
        raise HTTPException(exc.status, "无法核对任务归属") from None
    except desktop_scope.Unavailable:
        raise HTTPException(503, "无法核对任务归属") from None
    return {sid: dict(session_id=sid, workspace_id=owner["workspace_id"], generation=owner["generation"])
            for sid, (_, owner, _) in records.items()}


def _valid_link(link, valid):
    return link if link and link == valid.get(link["session_id"]) else None


def job_summaries(actor, after, limit):
    """Account-scoped, read-only projection. No result resolution or write-side recovery."""
    from ...maintenance.runtime import current

    service = getattr(current(), "compute", None)
    if not service or not service.enabled:
        return dict(jobs=[], next=None)
    try:
        page = service.jobs(actor, after=after, limit=limit, overview=True, summary=True)
    except Rejected as exc:
        raise HTTPException(exc.status, "无法读取当前账号的任务") from None
    rows, valid = [], _page_links(actor, page["jobs"])
    for job in page["jobs"]:
        row = {key: job[key] for key in (
            "execution_id", "source", "attempt", "revision", "execution_state", "check_state",
            "publication_state", "file_required", "accepted_ms", "updated_ms", "target_label",
            "allowed_actions",
        )}
        row["stopping"] = bool(job["stop_origin"])
        row.update(queue_outcome(job))
        if job["execution_state"] in ("queued", "dispatching", "running"):
            # Bind to this exact read without exporting the caller's request ID.
            row["handoff"] = dict(
                instance_id=job["instance_id"], execution_id=job["execution_id"],
                attempt=job["attempt"], revision=job["revision"], acceptance=job["acceptance"],
                request_key=digest([job["instance_id"], job["execution_id"], job["request_id"]]),
                handoff_state=job["handoff_state"], run_deadline_ms=job["run_deadline_ms"],
                time_limits={key: job["time_limits"][key] for key in ("queue_deadline_ms", "total_deadline_ms")},
            )
        if job.get("delivery"):
            row["delivery"] = job["delivery"]
        row["session"] = _valid_link(job["session"], valid)
        row["detached"] = bool(job["session"] and not row["session"])
        if job["source"] == "desktop":
            row["receipt"] = receipt_key(job["request_id"], job["request_digest"], job["origin_ref"],
                                         job["target_id"], job["target_version"], job["contract_digest"])
        rows.append(row)
    actor.check()
    return dict(jobs=rows, next=page["next"])


def board_issues(actor, workspace, sessions, query, limit, account=False, after=0, receipt_session="", *, activity=False):
    """Read the owning installation's Job Protocol jobs in the normal async board."""
    from ...maintenance.runtime import current

    if len(sessions) > 500 or len(query) > 512:
        raise HTTPException(400, "任务筛选条件过长")
    if activity and (account or query or receipt_session or not (sessions or workspace)):
        raise HTTPException(400, "动态提醒需要指定会话或工作区")
    service = getattr(current(), "compute", None)
    issues = []
    cursor = None
    overview = account and not workspace and not sessions
    if service and service.enabled:
        try:
            if receipt_session:
                # Removing a row from the board does not erase the original chat receipt.
                # Resolve only that single result, never change a board search or its totals.
                require(not (account or sessions or after) and workspace and re.fullmatch(r"exec-[a-f0-9]{32}", query), 400)
                with service.store.board_snapshot(actor, query) as db:
                    row = service.read(db, actor, query)
                    link = json.loads(row["approved_spec_ref"]).get("session")
                    require(link and link["session_id"] == receipt_session and link["workspace_id"] == workspace
                            and row["execution_state"] in {"succeeded", "failed", "cancelled"}, 404)
                    hidden = db.execute("SELECT 1 FROM station_board_dismissal WHERE execution_id=?", (query,)).fetchone()
                    events = service.event_page(db, row, max(0, row["revision"] - 100))
                job = service.view(row, actor)
                job.update(session=link, board_delete=not hidden and service.can_dismiss(row),
                           timeline=_timeline(events))
                page = dict(jobs=[job])
            else:
                page = service.jobs(actor, q=query, limit=min(500, max(1, limit)), after=after,
                                    board=None if overview else (workspace, sessions), overview=overview,
                                    summary=activity)
        except Rejected as exc:
            raise HTTPException(exc.status, "无法读取当前账号的任务") from None
        cursor = page.get("next")
        valid = _page_links(actor, page["jobs"])
        for job in page["jobs"]:
            link = _valid_link(job["session"], valid)
            if overview and not link:
                try:
                    events = service.events(actor, job["execution_id"], max(0, job["revision"] - 100))
                except Rejected as exc:
                    raise HTTPException(exc.status, "无法读取原站任务") from None
                job["timeline"] = _timeline(e for e in events["events"] if e["revision"] <= job["revision"])
            if link or overview:
                # Closed IDs suppress stale runtime notices. Background refreshes
                # never need the result, file catalogue or timeline to do that.
                status = _job_status(job)
                if activity and status in TASK_RUNTIME_TERMINAL_STATUSES:
                    issues.append(dict(id=job["execution_id"], state=status))
                else:
                    issues.append(_issue(job, link))
        actor.check()
    return dict(count=len(issues), total=len(issues), issues=issues, has_more=cursor is not None, next=cursor,
                filters=dict(session_ids=sessions, workspace_id=workspace))


def require_session_idle(session):
    require_sessions_idle(session.tenant_id, session.user_id, [session.id])


_UNSETTLED = """SELECT 1 FROM station_request r LEFT JOIN dispatch_attempt d USING(execution_id)
    WHERE r.instance_id=? AND r.tenant_id=? AND r.user_id=?
      AND (r.handoff_state!='finished' OR d.execution_id IS NULL OR d.queue_state!='done'
           OR d.check_state!='known' OR d.execution_state NOT IN ('succeeded','failed','cancelled')
           OR d.publication_state NOT IN ('none','published'))"""


def has_unfinished_workspace_job(db, instance, tenant, user, workspace):
    # station_request.workspace_id is the execution sandbox. The frozen chat
    # link remains authoritative even after the session is hidden or removed.
    return db.execute(
        _UNSETTLED + " AND json_extract(r.approved_spec_ref,'$.session.workspace_id')=? LIMIT 1",
        (instance, tenant, user, workspace),
    ).fetchone() is not None


def require_sessions_idle(tenant, user, session_ids, *, busy_status=409):
    """Check the entire selection in one read, before scheduling its first deletion."""
    from ...maintenance.runtime import current

    service = getattr(current(), "compute", None)
    if not service:
        return
    if getattr(service, "admitting_session", None) in session_ids:
        raise HTTPException(busy_status, "会话正在提交计算，请在任务看板中确认状态后再删除")
    try:
        with service.store.open() as db:
            active = db.execute(
                _UNSETTLED + " AND json_extract(r.approved_spec_ref,'$.session.session_id') IN (SELECT value FROM json_each(?)) LIMIT 1",
                (service.instance, tenant, user, json.dumps(session_ids)),
            ).fetchone()
    except (Rejected, OSError, sqlite3.Error):
        raise HTTPException(503, "暂时无法核对会话任务，请稍后再试") from None
    if active:
        raise HTTPException(busy_status, "会话还有未结束的计算，请在任务看板中取消或等待完成后再删除")


def dismiss_issue(actor, payload):
    """Remove a finished job from this owner's board. Never cancel or erase its receipt."""
    from ...maintenance.runtime import current

    keys = {k.strip() for k in (payload.id, payload.identifier) if k and k.strip()}
    if payload.forget_unresolved_submission or len(keys) != 1:
        raise HTTPException(400, "请指定一条本站任务记录")
    key = keys.pop()
    service = getattr(current(), "compute", None)
    if not service or not re.fullmatch(r"exec-[a-f0-9]{32}", key):
        raise HTTPException(404, "找不到任务记录")
    try:
        service.writable()
        with service.store.open(write=True) as db:
            row = service.read(db, actor, key)
            # The verified execution owner may also dismiss an unlinked job.
            # This never modifies the session or the original receipt.
            require(service.can_dismiss(row), 409, "not_finished")
            actor.check()
            changed = db.execute(
                "INSERT INTO station_board_dismissal VALUES (?,?) ON CONFLICT(execution_id) DO NOTHING",
                (key, service.clock()),
            ).rowcount
    except Rejected as exc:
        if exc.status == 404:
            raise HTTPException(404, "找不到任务记录") from None
        if exc.status in (202, 409):
            raise HTTPException(409, "请等待任务结束并保存结果后再删除") from None
        raise HTTPException(exc.status, "暂时无法删除任务记录") from None
    except (OSError, sqlite3.Error):
        raise HTTPException(503, "暂时无法删除任务记录") from None
    return dict(status="deleted" if changed else "already_deleted", issue=dict(id=key, identifier=key))


def index_receipt(actor, link, receipt):
    """Link only on explicit submit. An unreachable session never owns or drives the queue."""
    path, valid = session_link(actor, link["session_id"])
    require(valid == link, 409, "version_conflict")
    user = actor.check()
    key = receipt["execution_id"]
    TaskRuntimeStore.record_event(
        runtime_id=task_runtime_id_for_external_job(key),
        runtime_kind="mcp_job",
        status="queued",
        phase="submitted",
        source="site",
        session_id=link["session_id"],
        workdir=path,
        external_id=key,
        only_if_missing=True,
        metadata=dict(
            tenant_id=user.tenant_id,
            user_id=user.user_id,
            workspace_id=link["workspace_id"],
            workspace_generation=link["generation"],
            site_execution=key,
            attempt=receipt["attempt"],
            instance_id=receipt["instance_id"],
            origin_ref=receipt["origin_ref"],
        ),
    )


def _continuous(db, scope, record, cursor):
    """A complete interval of administrative events, never a blind retry at the latest cursor."""
    key = record["runtime_id"]
    count = record["event_count"]
    if type(cursor) is not int or not 1 <= cursor <= count or count - cursor > 500:
        raise JobCursorConflict("cursor_invalid")
    size, first, last = db.execute(
        """SELECT count(*),min(seq),max(seq) FROM task_runtime_events
        WHERE scope_id=? AND runtime_id=?""",
        (scope, key),
    ).fetchone()
    if (size, first, last) != (count, 1, count):
        raise JobCursorConflict("event_gap")
    events = index.event_page(db, scope, key, cursor - 1, count - cursor + 1)
    if len(events) != count - cursor + 1 or events[-1][1]["event_id"] != record["last_event_id"]:
        raise JobCursorConflict("event_gap")
    for seq, event in events:
        if any(
            event.get(k, "") != record.get(k, "")
            for k in ("runtime_id", "runtime_kind", "session_id", "external_id", "tool_name", "title", "status")
        ):
            raise JobCursorConflict("version_conflict")
        if seq == cursor:
            continue
        if (
            event["phase"] not in ("heartbeat", "log", "lease_renewed")
            or set(event["metadata"]) - {"heartbeat", "lease_until", "log", "message"}
            or event["previous_status"] != event["status"]
        ):
            raise JobCursorConflict("version_conflict")


def _timeline(events):
    """Do not mix station revisions with the runtime cursor used for cancellation."""
    entries = []
    for event in events:
        state = event["execution_state"]
        if state == "succeeded":
            if event["publication_state"] == "pending":
                state = "running" if event["check_state"] == "known" else "unknown"
            else:
                state = "published" if event["publication_state"] == "published" else "completed"
        elif state not in TASK_RUNTIME_TERMINAL_STATUSES:
            if event["stop_origin"]:
                state = "cancel_pending"
            elif event["check_state"] != "known":
                state = "unknown"
            elif state == "dispatching" and event["handoff_state"] == "independent":
                state = "accepted"
        if not entries or entries[-1]["kind"] != state:
            entries.append(dict(kind=state, at=_stamp(event["updated_ms"])))
    return entries


class _MissingStationIndex(JobAccessError):
    """Only a read of the original execution may use its authenticated receipt."""


class SessionJobs(TaskRuntimeJobProvider):
    """Old Session route with one reliable adapter: a verified link to the station's real decision."""

    def __init__(self, workdir, session_id, actor, service):
        super().__init__(workdir=workdir, session_id=session_id)
        self.actor = actor
        self.service = service

    def _resolve_record(self, job_id):
        if not re.fullmatch(r"exec-[0-9a-f]{32}", job_id):
            return super()._resolve_record(job_id)
        # The submit tool may have recorded the same reference. Only the real
        # indexed job can be used, and _station still checks its original owner.
        key = task_runtime_id_for_external_job(job_id)
        record = TaskRuntimeStore.get(key, workdir=self.workdir)
        if record is None:
            raise _MissingStationIndex("missing index")
        if (record.get("metadata") or {}).get("site_execution") != job_id:
            raise JobAccessError("invalid link")
        return record

    def _station(self, record, owner, *, detail=False):
        return self._bound_job(record["metadata"]["site_execution"], owner, record, detail=detail)

    def _bound_job(self, key, owner, record, *, detail):
        path, link = session_link(self.actor, self._session_id)
        user = self.actor.check()
        if (
            not self.service
            or not self.service.enabled
            or path != self.workdir
            or link["workspace_id"] != owner.workspace_id
            or (user.tenant_id, user.user_id) != (owner.tenant_id, owner.user_id)
        ):
            raise JobAccessError("invalid link")
        with self.service.store.board_snapshot(self.actor, key) as db:
            row = self.service.read(db, self.actor, key)
            spec = json.loads(row["approved_spec_ref"])
            if spec.get("session") != link:
                raise JobAccessError("invalid link")
            if record is not None:
                info = record["metadata"]
                if (
                    record["runtime_kind"] != "mcp_job"
                    or record["session_id"] != self._session_id
                    or self.service.instance != info.get("instance_id")
                    or record.get("external_id") != key
                    or record["runtime_id"] != task_runtime_id_for_external_job(key)
                    or info.get("workspace_generation") != link["generation"]
                    or index.owner_from_metadata(info) != owner.to_dict()
                    or info.get("origin_ref") != spec["request"]["origin_ref"]
                ):
                    raise JobAccessError("invalid link")
            if detail:
                events = self.service.event_page(db, row, max(0, row["revision"] - 100))
        # The runtime projection needs status, actions and cursor only.
        # Opening results still performs the full current file checks.
        job = self.service.view(row, self.actor, summary=True)
        if detail:
            job["timeline"] = _timeline(events)
        self.service.store.guard()
        self.actor.check()
        return job

    async def read(self, job_id, owner):
        try:
            return await super().read(job_id, owner)
        except _MissingStationIndex:
            # Never infer ownership from a tool alias, recreate a missing event
            # stream on GET, or turn a station revision into a cancellation cursor.
            try:
                row = await asyncio.to_thread(self._bound_job, job_id, owner, None, detail=True)
            except Rejected as error:
                raise JobAccessError("invalid link") from error
            return JobRecord(
                job_id=task_runtime_id_for_external_job(job_id), provider="mcp_job",
                owner=owner, session_id=self._session_id, external_id=job_id,
                status=_job_status(row), phase=row["execution_state"], cursor=0,
                created_at=row["accepted_ms"] / 1000, updated_at=row["updated_ms"] / 1000,
                cancellation_supported=False, attempt=row["attempt"], revision=row["revision"],
                metadata=dict(site_execution=job_id, link_pending=True, site_timeline=row["timeline"]),
            )

    async def _assert_owner(self, record, owner):
        await super()._assert_owner(record, owner)
        if (record.get("metadata") or {}).get("site_execution"):
            try:
                # Session ownership rechecks the journal and station in fresh read scopes.
                await asyncio.to_thread(self._station, record, owner)
            except Rejected as error:
                raise JobAccessError("invalid link") from error

    def _record_projection(self, record, owner):
        view = super()._record_projection(record, owner)
        info = record.get("metadata") or {}
        if not info.get("site_execution"):
            return view
        try:
            row = self._station(record, owner, detail=True)
        except Rejected as error:
            raise JobAccessError("invalid link") from error
        ok = False
        if (
            "cancel" in row["allowed_actions"]
            and view.status not in TASK_RUNTIME_TERMINAL_STATUSES
            and row["attempt"] == info.get("attempt")
            and not info.get("cancel_operation")
        ):
            try:
                with index.connection(self.workdir) as partition:
                    if partition:
                        _continuous(*partition, record, view.cursor)
                        ok = True
            except (KeyError, ValueError, TypeError, JobCursorConflict):
                pass
        state = row["execution_state"]
        pending = bool(row["stop_origin"] or info.get("cancel_operation")) and state not in (
            "succeeded",
            "failed",
            "cancelled",
        )
        return replace(
            view,
            status=_job_status(row),
            phase="cancel_pending" if pending else state,
            attempt=row["attempt"],
            revision=row["revision"],
            cancellation_supported=ok,
            metadata={**view.metadata, "site_timeline": row["timeline"]},
        )

    def _decide(self, job_id, owner, expected_cursor, action):
        ref = self._resolve_record(job_id)
        if not (ref.get("metadata") or {}).get("site_execution"):
            raise JobCancellationUnsupported("unsupported_capability")
        with index.connection(self.workdir, write=True, create=False) as partition:
            if not partition:
                raise JobAccessError("missing job")
            db, scope = partition
            key = ref["runtime_id"]
            record = index.get_record(db, scope, key)
            if not record or record != ref:
                raise JobCursorConflict("version_conflict")
            view = self._station(record, owner)
            info = record["metadata"]
            operation = dict(id=action.operation_id, digest=digest([expected_cursor, action.model_dump()]))
            previous = info.get("cancel_operation")
            if previous:
                if previous != operation:
                    raise JobCursorConflict(
                        "idempotency_conflict"
                        if previous.get("id") == action.operation_id
                        else "version_conflict"
                    )
                return view["execution_id"], True
            if (
                action.expected_revision != view["revision"]
                or action.attempt != view["attempt"]
                or info.get("attempt") != action.attempt
                or record["status"] in TASK_RUNTIME_TERMINAL_STATUSES
            ):
                raise JobCursorConflict("version_conflict")
            if "cancel" not in view["allowed_actions"]:
                raise JobCancellationUnsupported("unsupported_capability")
            _continuous(db, scope, record, expected_cursor)
            new, event = TaskRuntimeStore._build_event(
                record,
                key=key,
                runtime_kind="mcp_job",
                status=record["status"],
                phase="cancel_requested",
                source="job-runtime-api",
                metadata={"cancel_operation": operation},
                context={},
            )
            index.publish_event(db, scope, key, new, event, record)
            return view["execution_id"], False

    async def cancel(
        self, job_id, owner, *, expected_cursor, operation_id=None, expected_revision=None, attempt=None
    ):
        if not (operation_id and expected_revision and attempt):
            raise JobCursorConflict("operation_required")
        action = Action(
            action="cancel", operation_id=operation_id, expected_revision=expected_revision, attempt=attempt
        )
        if not self.service:
            raise JobAccessError("invalid link")
        try:
            # No cancellation point between the journal decision and its
            # one station action. HTTP and MCP share this serialization.
            async with self.service.action_lock:
                await station_io(self._cancel, job_id, owner, expected_cursor, action)
        except Rejected as error:
            if error.status in (403, 404):
                raise JobAccessError("invalid link") from None
            raise JobCursorConflict(error.code) from None
        return await self.read(job_id, owner)

    def _cancel(self, job_id, owner, expected_cursor, action):
        execution, prior = self._decide(job_id, owner, expected_cursor, action)
        if prior:
            try:
                return self.service.action(self.actor, execution, action.operation_id)
            except Rejected as error:
                if error.code != "not_found":
                    raise
        # A recovered decision retains its operation and revision. This
        # route never sends an MCP command.
        return self.service.action(self.actor, execution, action.operation_id, action)
