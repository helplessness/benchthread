#!/usr/bin/env python3
"""Project canonical Tracker tasks into Symphony's disposable JSON inbox.

The JSON file is never imported back into SharedTracker. Adapter/runner state
returns through the authenticated Tracker execution-report API.
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Optional

import aiohttp


def _bootstrap_path() -> Path:
    script_dir = Path(__file__).resolve().parent
    tcode_root = script_dir.parent
    if str(tcode_root) not in sys.path:
        sys.path.insert(0, str(tcode_root))
    return tcode_root


TCODE_ROOT = _bootstrap_path()

from tcode_agent.runtime import tracker_worker
from tcode_agent.runtime.shared_tracker import tracker_status_to_issue_state
from tcode_agent.runtime.symphony_projection import (
    issue_projection_lock, read_issue_projection, write_issue_projection,
)

tracker_worker.load_worker_env(TCODE_ROOT)
_PROCESS_WORKER_ID = f"symphony-sidecar-{uuid.uuid4().hex[:8]}"


def _worker_id() -> str:
    return str(os.environ.get("TCODE_SYMPHONY_SIDECAR_ID", "") or "").strip() or _PROCESS_WORKER_ID


def _allowed_servers() -> list[str]:
    raw = str(os.environ.get("TCODE_SYMPHONY_ALLOWED_SERVERS", "") or "")
    return [item.strip() for item in raw.split(",") if item.strip()]


def _poll_interval() -> float:
    return tracker_worker.poll_interval("TCODE_SYMPHONY_SIDECAR_POLL_SECONDS")


def _lease_seconds() -> int:
    return tracker_worker.lease_seconds("TCODE_SYMPHONY_SIDECAR_LEASE_SECONDS")


def _symphony_api_base() -> str:
    return str(os.environ.get("SYMPHONY_API_BASE", "http://127.0.0.1:7890") or "").rstrip("/")


def _issue_store_path() -> Path:
    configured = str(os.environ.get("SYMPHONY_MEMORY_ISSUES_FILE", "") or "").strip()
    if configured:
        return Path(configured)
    root = str(os.environ.get("TCODE_PROJECT_ROOT", TCODE_ROOT.parent.as_posix()) or TCODE_ROOT.parent.as_posix())
    return Path(root) / "tcode" / "tmp" / "symphony_memory_issues.json"


async def _claim_next(session: aiohttp.ClientSession) -> Optional[dict[str, Any]]:
    return await tracker_worker.claim_next(
        session, channel="symphony", worker_id=_worker_id(),
        lease_seconds=_lease_seconds(), allowed_servers=_allowed_servers(),
    )


async def _trigger_refresh() -> bool:
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(
                f"{_symphony_api_base()}/api/v1/refresh",
                json={},
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                return resp.status < 400
    except Exception:
        return False


def _materialize_issue(
    task: dict[str, Any],
    *,
    state_override: str = "",
) -> dict[str, Any]:
    path = _issue_store_path()
    with issue_projection_lock(path):
        task_id = str(task.get("task_id", "") or task.get("id", "") or "").strip()
        identifier = str(task.get("identifier", "") or "").strip()
        workspace = (
            dict(task.get("workspace"))
            if isinstance(task.get("workspace"), dict)
            else {}
        )
        job_ref = task.get("job_ref") if isinstance(task.get("job_ref"), dict) else {}
        if job_ref:
            workspace["job_ref"] = dict(job_ref)
        tracker_status = str(
            task.get("tracker_status") or task.get("status") or "queued"
        ).strip().lower()
        issue_record = {
            "id": task_id,
            "identifier": identifier,
            "title": str(task.get("title", "") or ""),
            "description": str(task.get("description", "") or ""),
            # A freshly claimed Tracker task is projected as Todo exactly once
            # so Symphony can consume it. No JSON state is ever imported back.
            "state": str(state_override or "").strip()
            or tracker_status_to_issue_state(tracker_status),
            "tracker_status": tracker_status,
            "labels": task.get("labels") if isinstance(task.get("labels"), list) else ["local", "symphony"],
            "created_at": str(task.get("created_at", "") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())),
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "workspace": workspace,
            "result_summary": str(task.get("result_summary", "") or ""),
            "error_summary": str(task.get("error_summary", "") or ""),
            "fingerprint": str(task.get("fingerprint", "") or ""),
            "resume_data": task.get("resume_data") if isinstance(task.get("resume_data"), dict) else {},
            "_tracker_projection": {
                "source": "shared_tracker.sqlite",
                "authoritative": False,
                "version": 1,
                "workspace_generation": int(workspace.get("workspace_generation") or 1),
            },
        }

        def updated_issues():
            replaced = False
            for issue in read_issue_projection(path):
                if not replaced and (issue.get("id") == task_id or (
                    identifier and issue.get("identifier") == identifier
                )):
                    yield issue_record
                    replaced = True
                else:
                    yield issue
            if not replaced:
                yield issue_record

        write_issue_projection(path, updated_issues(), sidecar_issues=True)
        return issue_record


async def _run_claimed_task(session: aiohttp.ClientSession, task: dict[str, Any]) -> None:
    task_id = str(task.get("task_id", "") or task.get("id", "") or "").strip()
    claim_token = str(task.get("claim_token", "") or "").strip()
    scope = task.get("_tracker_scope") if isinstance(task.get("_tracker_scope"), dict) else None
    if not task_id or not claim_token:
        return

    _materialize_issue(task, state_override="Todo")
    await _trigger_refresh()

    while True:
        try:
            latest = await tracker_worker.get_task(session, task_id, scope)
            tracker_status = str(
                latest.get("tracker_status") or latest.get("status") or ""
            ).strip().lower()
            if tracker_status in {"completed", "failed", "cancelled", "duplicate"}:
                _materialize_issue(latest)
                await _trigger_refresh()
                return
            await tracker_worker.heartbeat(
                session, task_id, claim_token, worker_id=_worker_id(),
                lease_seconds=_lease_seconds(), status="running", scope=scope,
            )
        except tracker_worker.TrackerRequestError as exc:
            if not 400 <= exc.status_code < 500:
                raise
            terminal_status = "cancelled" if exc.status_code in {409, 410} else "failed"
            _materialize_issue({
                **task,
                "status": terminal_status,
                "tracker_status": terminal_status,
                "error_summary": f"tracker rejected execution: {exc}",
            })
            await _trigger_refresh()
            return
        await asyncio.sleep(_poll_interval())


async def main() -> int:
    return await tracker_worker.run_worker_loop(
        label="symphony-sidecar", claim=_claim_next, process=_run_claimed_task, interval=_poll_interval,
    )


if __name__ == "__main__":
    from tcode_agent.maintenance.runtime import running
    with running(os.environ.get("TCODE_WORKDIR"), worker=True):
        raise SystemExit(asyncio.run(main()))
