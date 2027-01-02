"""Small, read-only job projections for already authorized sessions."""
from __future__ import annotations

import json
import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass

from .. import desktop_scope
from ..maintenance import runtime
from ..runtime.run_coordinator import AgentRunStore
from ..runtime.shared_tracker import SharedTracker
from ..runtime.task_runtime import (
    TASK_RUNTIME_KNOWN_STATUSES,
    TASK_RUNTIME_TERMINAL_STATUSES,
    task_runtime_id_for_external_job,
)
from .goal_jobs import _stamp
from .server_discovery import configured


@dataclass(frozen=True)
class Scope:
    sid: str
    tenant_id: str
    user_id: str
    workspace_id: str
    workdir: str
    generation: int | None
    parent: str
    site: str
    created_at: float

    @classmethod
    def of(cls, session):
        return cls(session.id, session.tenant_id, session.user_id, session.workspace_id,
                   session.workdir or "", (session.metadata or {}).get("workspace_generation"),
                   session.parent_id or "", (session.metadata or {}).get("private_site") or "",
                   session.created_at)

    @property
    def owner(self):
        return dict(tenant_id=self.tenant_id, user_id=self.user_id, workspace_id=self.workspace_id)

    def matches(self, *sources):
        expected = dict(self.owner, session_id=self.sid, workspace_generation=self.generation or 1,
                        private_site=self.site)
        return all(isinstance(source, dict) and all(
            source.get(k) in (None, "", value) for k, value in expected.items()
        ) for source in sources)

    def matches_receipt(self, event, jobs):
        if not isinstance(event, dict) or event.get("session_id") != self.sid:
            return False
        key = event.get("identifier")
        job = jobs.get(key) if isinstance(key, str) else None
        return bool(job and event.get("status") == job["status"]
                    and self.matches(event, event.get("owner") or {})
                    and (not job.get("_job_id") or event.get("job_id") == job["_job_id"])
                    and event.get("target_server") in (None, "", job["server"])
                    and event.get("target_tool") in (None, "", job["tool"]))


def _label(value):
    # Service/tool names and local handles only. No URLs, output text or parameters.
    from .input_limits import COMPOSER_CREDENTIAL
    return value if (isinstance(value, str) and re.fullmatch(r"[\w.:-]{1,120}", value)
                     and not COMPOSER_CREDENTIAL.search(value)) else ""


def _job(key, state, server, tool, updated, source, *, job_id=None, accepted_at=None):
    state = {"claimed": "running", "retrying": "queued", "review_pending": "waiting_review",
             "canceled": "cancelled"}.get(state, state)
    item = dict(identifier=_label(key), status=state if state in TASK_RUNTIME_KNOWN_STATUSES else "unknown",
                server=_label(server), tool=_label(tool), updated_at=_stamp(updated), source=source,
                _job_id=job_id)
    if accepted_at:
        item["accepted_at"] = accepted_at
    return item


def job_details(work, verified_events):
    """Join only delivery flags to authorized jobs. A completed job alone is not a receipt."""
    receipts = {e["identifier"]: e for e in verified_events if e.get("kind") == "async_completion"}
    for job in work:
        # Do not expose the gateway job id, receipt body, paths or result fields.
        item = {k: job[k] for k in ("identifier", "status", "server", "tool", "source", "updated_at",
                                    "accepted_at", "sync_pending") if k in job}
        if job["status"] in TASK_RUNTIME_TERMINAL_STATUSES:
            item["delivery_status"] = "unknown"
            if event := receipts.get(job["identifier"]):
                if event.get("delivery_status") in ("pending", "queued", "delivered", "stored"):
                    item["delivery_status"] = event["delivery_status"]
                if event.get("continuation_status") in ("available", "continued", "not_available"):
                    item["continuation_status"] = event["continuation_status"]
        yield item


def _local_jobs(directory, scopes, jobs):
    sample = next(iter(scopes.values()))
    records, tasks = SharedTracker.session_job_rows(
        directory, {sid: s.workspace_id for sid, s in scopes.items()},
        tenant_id=sample.tenant_id, user_id=sample.user_id)
    by_id = {t["task_id"]: t for t in tasks}
    by_key = {t["identifier"]: t for t in tasks if t["identifier"]}
    remote_ids = {}
    for task in tasks:
        scope, workspace = scopes[task["session_id"]], json.loads(task["workspace"])
        job_ref = json.loads(task["job_ref"])
        key = task["identifier"]
        if (not key or any(workspace.get(k) != v for k, v in scope.owner.items())
                or not scope.matches(workspace, json.loads(task["owner"]), json.loads(task["submitted"]), job_ref)
                or ((scope.generation or 1) > 1 and workspace.get("workspace_generation") != scope.generation)):
            continue
        refs = {v for v in (workspace.get("job_id"), job_ref.get("job_id"), job_ref.get("id")) if v}
        if len(refs) > 1:
            continue
        remote_ids[key] = next(iter(refs), None)
        jobs[scope.sid][key] = _job(key, task["status"], workspace.get("tool") or task["tool_server"],
                                    workspace.get("task_type") or task["tool_name"], task["updated_at"], "tracker",
                                    job_id=remote_ids[key], accepted_at=_stamp(task["created_at"]))

    for row in records:
        scope = scopes[row["session_id"]]
        key = row["identifier"]
        data, owner, submit, workspace = (json.loads(row[k]) for k in ("metadata", "owner", "submit", "workspace"))
        if (not key or row["runtime_id"] != task_runtime_id_for_external_job(key)
                or data["identifier"] not in (None, "", key) or data["site_execution"]
                or not scope.matches(data, owner, submit, workspace)
                or not all(any(src[k] == v for src in (data, owner, submit, workspace))
                           for k, v in scope.owner.items())):
            continue
        tracker_id = row["tracker_task_id"]
        tracker = by_id.get(tracker_id) if tracker_id else by_key.get(key)
        saved = jobs[scope.sid].get(key)
        if tracker_id or row["tracked"]:
            # A dangling, hidden, deleted or reassigned link grants no fallback.
            if not saved or tracker is None or tracker["identifier"] != key or tracker["session_id"] != scope.sid:
                continue
            job_id = remote_ids[key]
            if job_id and data.get("job_id") not in (None, "", key, job_id):
                continue
        elif (scope.generation or 1) > 1 and not any(src["workspace_generation"] == scope.generation
                                                    for src in (data, owner, submit, workspace)):
            continue
        item = _job(key, row["status"], data["target_server"] or data["server_name"],
                    data["target_tool"] or row["tool_name"], row["updated_at"], "runtime",
                    job_id=remote_ids.get(key) or data.get("job_id"),
                    accepted_at=(saved or {}).get("accepted_at"))
        if row["phase"] in {"sync_retry_wait", "sync_failed"}:
            item["status"] = "unknown"
            item["sync_pending"] = True
        if saved and not item.get("sync_pending"):
            # Earlier watchers wrote "completed" for *delivery* regardless
            # of outcome. Keep the linked task's confirmed terminal status
            # without rewriting history, receipts or unrelated runtime rows.
            if (tracker_id and row["phase"] == "injected" and item["status"] == "completed"
                    and saved["status"] in {"failed", "cancelled", "blocked"}):
                continue
            if (saved["status"] in TASK_RUNTIME_TERMINAL_STATUSES
                    and item["status"] not in TASK_RUNTIME_TERMINAL_STATUSES):
                continue
            if (saved["updated_at"] or 0) > (item["updated_at"] or 0):
                continue
        jobs[scope.sid][key] = item


def _linked_sessions(scopes):
    """A local reference to another site is not authority to read that site's jobs."""
    from .desktop_links import _links, session_stamp

    rows = _links("session_id IN (SELECT value FROM json_each(?))", json.dumps(list(scopes)))
    for row in rows:
        scope = scopes[row["session_id"]]
        if (scope.workspace_id == row["workspace_id"] and scope.generation == row["generation"]
                and row["session_stamp"] == session_stamp(scope, scope.generation, scope.sid, scope.created_at)):
            yield scope.sid


def _station_jobs(scopes, jobs, incomplete):
    """Use the authenticated station board, not stale local queue receipts."""
    from .compute.sessions import _job_status, _page_links, _valid_link
    from .site_identity import principal

    service = getattr(runtime.current(), "compute", None)
    actor = principal.get()
    if not service or not service.enabled:
        return
    ids = list(scopes)
    for start in range(0, len(ids), 500):
        batch = ids[start:start + 500]
        page = service.jobs(actor, board=("", batch), summary=True, limit=500)
        valid = _page_links(actor, page["jobs"])
        for entry in page["jobs"]:
            link = _valid_link(entry.get("session"), valid)
            if not link or link["session_id"] not in batch:
                continue
            scope = scopes[link["session_id"]]
            if link["workspace_id"] != scope.workspace_id or link["generation"] != scope.generation:
                continue
            key = entry["execution_id"]
            state = _job_status(entry) if entry["check_state"] == "known" else "unknown"
            jobs[scope.sid][key] = _job(key, state, entry["target_server"], entry["target_tool"],
                                        entry["updated_ms"], "station", job_id=key)
        if page.get("next") is not None:
            incomplete.update(batch)
    actor.check()


def activity_records(scopes: dict[str, Scope]):
    """Runs on a worker. Never initialize a runner, poll a remote service, or collect a result."""
    jobs = defaultdict(dict)
    incomplete = set()
    runs = {}
    if not scopes:
        return runs, jobs, incomplete
    sample = next(iter(scopes.values()))
    if runtime.background_allowed():
        try:
            runs = AgentRunStore.active_session_snapshot(
                f"{sample.tenant_id}:{sample.user_id}", {sid: s.workspace_id for sid, s in scopes.items()},
            )
        except (sqlite3.Error, OSError, RuntimeError):
            incomplete.update(scopes)
    if configured():
        try:
            _station_jobs(scopes, jobs, incomplete)
        except Exception:
            # A station read may be rejected mid-request. Never substitute local
            # job rows for an unavailable or unauthorized station board.
            jobs.clear()
            incomplete.update(scopes)
    else:
        from .state import ServerState

        if desktop_scope.local():
            try:
                incomplete.update(_linked_sessions(scopes))
            except (OSError, sqlite3.Error, desktop_scope.Unavailable):
                incomplete.update(scopes)
        directories = defaultdict(dict)
        for sid, scope in scopes.items():
            if scope.workdir:
                directories[scope.workdir][sid] = scope
            else:
                incomplete.add(sid)
        # Older deployments kept verified issues in the server's central store.
        root = ServerState.get_workdir()
        if SharedTracker.db_path(root).is_file():
            directories[root].update(scopes)
        for directory, group in directories.items():
            try:
                local = defaultdict(dict)
                _local_jobs(directory, group, local)
                for sid, tasks in local.items():
                    for key, item in tasks.items():
                        prior = jobs[sid].get(key)
                        if not prior or (prior["updated_at"] or 0) < (item["updated_at"] or 0):
                            jobs[sid][key] = item
            except (OSError, sqlite3.Error, RuntimeError, TypeError, ValueError, KeyError, AttributeError):
                incomplete.update(group)
    return runs, jobs, incomplete
