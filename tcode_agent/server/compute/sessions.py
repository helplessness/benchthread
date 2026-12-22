"""Optional Web session link. No desktop path or private session is a station credential."""

from __future__ import annotations

import json
import re
from dataclasses import replace

from ... import desktop_scope
from ...protocol.compute import Action
from ...protocol.inference import digest
from ...runtime import task_runtime_db as index
from ...runtime.jobs import (
    JobAccessError,
    JobCancellationUnsupported,
    JobCursorConflict,
    TaskRuntimeJobProvider,
)
from ...runtime.task_runtime import (
    TASK_RUNTIME_TERMINAL_STATUSES,
    TaskRuntimeStore,
    task_runtime_id_for_external_job,
)
from .catalog import Rejected, require


def session_link(actor, sid):
    if actor.device:
        from .. import auth
        with auth._connect() as db:
            require(db.execute("SELECT 1 FROM site_studio_access WHERE device=?", (actor.device,)).fetchone(),
                    403, "forbidden")
    require(re.fullmatch(r"[\w.:-]{1,160}", sid), 403, "forbidden")
    user = actor.check()
    try:
        path, context, _ = desktop_scope.session_record(sid, tenant_id=user.tenant_id, user_id=user.user_id)
    except desktop_scope.Unavailable:
        raise Rejected(404, "not_found") from None
    return path, dict(session_id=sid, workspace_id=context["workspace_id"], generation=context["generation"])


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


class SessionJobs(TaskRuntimeJobProvider):
    """Old Session route with one reliable adapter: a verified link to the station's real decision."""

    def __init__(self, workdir, session_id, actor, service):
        super().__init__(workdir=workdir, session_id=session_id)
        self.actor = actor
        self.service = service

    def _station(self, record, owner):
        info = record["metadata"]
        key = info["site_execution"]
        path, link = session_link(self.actor, self._session_id)
        user = self.actor.check()
        if (
            not self.service
            or not self.service.enabled
            or record["runtime_kind"] != "mcp_job"
            or path != self.workdir
            or record["session_id"] != self._session_id
            or self.service.instance != info.get("instance_id")
            or record.get("external_id") != key
            or record["runtime_id"] != task_runtime_id_for_external_job(key)
            or info.get("workspace_generation") != link["generation"]
            or link["workspace_id"] != owner.workspace_id
            or index.owner_from_metadata(info) != owner.to_dict()
            or (user.tenant_id, user.user_id) != (owner.tenant_id, owner.user_id)
        ):
            raise JobAccessError("invalid link")
        with self.service.store.open() as db:
            row = self.service.read(db, self.actor, key)
            spec = json.loads(row["approved_spec_ref"])
            if spec.get("session") != link or info.get("origin_ref") != spec["request"]["origin_ref"]:
                raise JobAccessError("invalid link")
            return self.service.view(row, self.actor)

    async def _assert_owner(self, record, owner):
        await super()._assert_owner(record, owner)
        if (record.get("metadata") or {}).get("site_execution"):
            try:
                self._station(record, owner)
            except Rejected as error:
                raise JobAccessError("invalid link") from error

    def _record_projection(self, record, owner):
        view = super()._record_projection(record, owner)
        info = record.get("metadata") or {}
        if not info.get("site_execution"):
            return view
        try:
            row = self._station(record, owner)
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
            status={"succeeded": "completed"}.get(state, state),
            phase="cancel_pending" if pending else state,
            attempt=row["attempt"],
            revision=row["revision"],
            cancellation_supported=ok,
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
        try:
            # No await between the committed decision and the sole station action on this event loop.
            execution, prior = self._decide(job_id, owner, expected_cursor, action)
            if prior:
                try:
                    self.service.action(self.actor, execution, operation_id)
                    return await self.read(job_id, owner)
                except Rejected as error:
                    if error.code != "not_found":
                        raise
            # Whether first or recovering an unforwarded decision, station CAS uses the original
            # operation and revision. No caller of this route can send an MCP command.
            self.service.action(self.actor, execution, operation_id, action)
        except Rejected as error:
            if error.status in (403, 404):
                raise JobAccessError("invalid link") from None
            raise JobCursorConflict(error.code) from None
        return await self.read(job_id, owner)
