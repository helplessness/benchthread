"""Owner-checked desktop job actions. Only the original tracker may request cancellation."""
from __future__ import annotations

import asyncio
import json

from fastapi import HTTPException

from ...runtime.async_completion import verified_event_result
from ...runtime.remote_recovery import reconcile_task
from ...runtime.shared_tracker import SharedTracker
from ..session_activity_jobs import Scope, activity_records
from ..state import ServerState
from .access import digest, require
from .workspace import _results, _summary


def version(device, row):
    return digest(json.dumps([device.focus, row["identifier"], row["accepted_at"],
                              row.get("_job_id"), row["server"], row["tool"]]))


def source_version(device, event):
    """Only link the workspace files advertised by the host for this receipt."""
    from ...runtime.async_resume import _workspace_files
    files = _workspace_files(event)
    if files:
        return digest(json.dumps([device.focus, event.get("id"), event.get("identifier"),
                                  event.get("job_id"), event.get("run_id"), files]))
    return ""


def detail(session, jobs, device, view):
    """Retain access to the confirmed result after the one-use continuation is consumed."""
    events = _results(session)
    for item in view["tasks"]:
        key = item["identifier"]
        row = jobs.get(key)
        if not row or row.get("sync_pending"):
            continue
        if (key.startswith("LOCAL-") and row.get("accepted_at") and
                row["status"] in ("queued", "running", "submitted", "pending")):
            item["cancel"] = version(device, row)
        event = events.get(key)
        if verified(session, event, jobs):
            from . import viewer
            if device.agent and (source := source_version(device, event)):
                item["source"] = source
            if uri := viewer.block(session, event):
                item["app"] = viewer.key(device, event, uri)
            if text := _summary(event):
                item["summary"] = text[:3000]


def verified(session, event, jobs):
    receipt = (event or {}).get("result_receipt")
    return bool(event and Scope.of(session).matches_receipt(event, jobs)
                and event.get("delivery_status") in ("delivered", "stored")
                and (receipt is None or (isinstance(receipt, dict)
                     and receipt.get("job_id") in (None, "", event.get("job_id"))))
                and verified_event_result(event))


def owned_task(session, identifier, job):
    scope = Scope.of(session)
    found = []
    for directory in dict.fromkeys([scope.workdir, ServerState.get_workdir()]):
        if not directory or not SharedTracker.db_path(directory).is_file():
            continue
        row = SharedTracker.get_task(identifier=identifier, workdir=directory)
        if not row or row["deleted_at"] or row["session_id"] != session.id:
            continue
        w = row["workspace"]
        if not (scope.matches(w, row["job_ref"]) and all(w.get(k) == v for k, v in scope.owner.items())
                and (w.get("workspace_generation") or 1) == scope.generation and
                row["kind"] == "symphony_local_issue" and row["identifier"] == identifier):
            continue
        refs = {v for v in (w.get("job_id"), row["job_ref"].get("job_id"), row["job_ref"].get("id")) if v}
        if refs != ({job["_job_id"]} if job.get("_job_id") else set()):
            continue
        found.append((directory, row))
    require(len(found) == 1, 409, "任务来源待核实，请在电脑上查看")
    return found[0]


async def cancel(gateway, device, data):
    require(device.agent)
    require(set(data) == {"task", "version"} and data["task"].startswith("LOCAL-"), 400)
    identifier = data["task"]
    async with gateway.writes:
        gateway.check_current(device)
        s = await gateway.reader.resolve(device.selection)
        scope = Scope.of(s)
        _, tasks, incomplete = await asyncio.to_thread(activity_records, {s.id: scope})
        job = tasks[s.id].get(identifier)
        require(s.id not in incomplete and job and job.get("accepted_at") and not job.get("sync_pending")
                and job["status"] in ("queued", "running", "submitted", "pending")
                and data["version"] == version(device, job), 409, "任务状态已改变，请重新核对")
        directory, task = await asyncio.to_thread(owned_task, s, identifier, job)
        await gateway.reader.resolve(device.selection)
        gateway.check_current(device)
        if (task["workspace"].get("cancellation") or {}).get("state") == "pending":
            return {"status": "pending"}
        try:
            # CAS at the writer. No user-supplied tracker ID, PID, URL or provider job ID.
            result = await asyncio.to_thread(SharedTracker.request_cancellation, task_id=task["task_id"],
                                             expected_task=task, expected_owner=scope.owner,
                                             workdir=directory, reject_terminal=True)
        except ValueError:
            raise HTTPException(409, "任务已变化，请刷新查看") from None
    gateway.changed(s.id, committed=True)
    if result["status"] == "cancelled":
        return {"status": "cancelled"}
    # Intent is durable before remote I/O. The normal recovery lease owns
    # reconciliation after a closed phone tab, timeout or process restart.
    try:
        await reconcile_task(task["task_id"], directory)
    except Exception:
        return {"status": "pending"}
    latest = await asyncio.to_thread(SharedTracker.get_task, task_id=task["task_id"], workdir=directory)
    gateway.changed(s.id, committed=True)
    return {"status": "cancelled" if latest and latest["status"] == "cancelled" else "pending"}
