import asyncio
import json
import os
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event, get_ident
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from tcode_agent.runtime import async_watcher
from tcode_agent.runtime import remote_recovery as recovery
from tcode_agent.runtime.shared_tracker import TrackerIssueConflict
from tcode_agent.server.state import ServerState
from tcode_agent.server import workflow_api
from tcode_agent.session.manager import SessionManager
from tcode_agent.workflow.manager import WorkflowRunManager
from tcode_agent.workflow.models import WorkflowRun, WorkflowStageState
from tcode_agent.workspace import async_protein_run


def _seed_recovery_tasks(workdir, rows):
    with closing(recovery.SharedTracker._connect(workdir)) as conn, conn:
        conn.execute("BEGIN")
        for key, status, options in rows:
            conn.execute(
                """
                INSERT INTO tracker_tasks (
                    task_id, identifier, status, kind, session_id, parent_session_id, created_at, updated_at,
                    job_ref_json, workspace_json, resume_data_json, metadata_json,
                    claim_expires_at, deleted_at
                ) VALUES (?, ?, ?, ?, ?, ?, '', '', ?, ?, ?, ?, ?, ?)
                """,
                (key, options.get("identifier", f"LOCAL-{key}"), status,
                 options.get("kind", "symphony_local_issue"),
                 options.get("session_id", "worker"), options.get("parent_session_id", ""),
                 json.dumps(options.get("receipt", {})), json.dumps(options.get("workspace", {})),
                 json.dumps(options.get("resume", {})), options.get("raw_metadata") or json.dumps(options.get("metadata", {})),
                 options.get("lease", ""), options.get("deleted", "")),
            )


def test_broken_workspace_does_not_starve_receipt_collection(monkeypatch):
    monkeypatch.setattr(recovery, "tracker_roots", lambda _: ["first", "broken", "last"])
    monkeypatch.setattr(WorkflowRunManager, "list_recovery_runs", lambda *_args, **_kwargs: [])

    def task_leases(root):
        if root == "broken":
            raise OSError("workspace unavailable")
        return [(root, "")]

    monkeypatch.setattr(recovery.SharedTracker, "remote_recovery_task_leases", task_leases)
    collect = AsyncMock()
    monkeypatch.setattr(recovery, "reconcile_task", collect)
    asyncio.run(recovery.reconcile_roots("server"))
    assert sorted(call.args for call in collect.await_args_list) == [("first", "first"), ("last", "last")]


def test_watcher_recovers_unfinished_delivery_without_projecting_history(tmp_path, monkeypatch):
    root = str(tmp_path)
    receipt = {"job_id": "remote"}
    succeeded = {"async_watcher": {"sync_status": "succeeded"}}
    run_link = {"protein_run": {"workspace_id": "run", "control_workdir": root}}
    rows = [
        ("receipt", "completed", {"receipt": receipt}),
        ("transfer-failed", "failed", {"metadata": {"async_watcher": {"sync_status": " retry_wait "}}}),
        ("workspace-link", "completed", {"workspace": run_link, "metadata": succeeded}),
        ("resume-link", "completed", {"resume": {**run_link, "parent_session_id": "parent"}}),
        ("metadata-link", "duplicate", {"metadata": run_link}),
        ("no-receipt", "failed", {"raw_metadata": "damaged json"}),
        ("deleted", "failed", {"receipt": receipt, "deleted": "2026-12-08"}),
        ("other-kind", "failed", {"receipt": receipt, "kind": "other"}),
        ("discarded", "running", {"metadata": {"async_watcher": {"sync_status": "discarded"}}}),
        ("registered", "running", {}),
        ("open", "queued", {}),
        *((f"history-{i}", "completed", {"receipt": receipt, "metadata": succeeded}) for i in range(300)),
    ]
    _seed_recovery_tasks(root, rows)

    # Reopen an existing v2 file with old and malformed control data.
    with closing(recovery.SharedTracker._connect(root)) as conn:
        conn.executescript("""
            DROP INDEX idx_tracker_watcher_recovery;
            DROP INDEX idx_tracker_remote_recovery;
            PRAGMA user_version = 2;
        """)
    monkeypatch.setattr(async_watcher, "_registry", {"LOCAL-registered": {}})
    monkeypatch.setattr(async_watcher, "_enabled", lambda: True)
    monkeypatch.setattr(async_protein_run, "needs_terminal_recovery", lambda link, _: link["run_id"] == "run")
    discover = Mock(return_value=[{"identifier": "LOCAL-filesystem", "session_id": "worker"}])
    monkeypatch.setattr(async_protein_run, "discover_pending_runs", discover)
    register = Mock()
    monkeypatch.setattr(async_watcher, "register", register)
    project = Mock(wraps=recovery.SharedTracker._task_row_to_task)
    monkeypatch.setattr(recovery.SharedTracker, "_task_row_to_task", project)

    expected = ["receipt", "transfer-failed", "workspace-link", "resume-link", "metadata-link", "open"]
    assert async_watcher.recover_pending_from_tracker(root) == len(expected) + 1
    assert [call.args[0]["task_id"] for call in project.call_args_list] == expected
    assert [call.args[0] for call in register.call_args_list] == [f"LOCAL-{key}" for key in [*expected, "filesystem"]]
    assert register.call_args_list[3].args[1] == "parent"
    discover.assert_called_once_with(root, limit=None)


def test_watcher_recovery_keeps_live_registration_during_tracker_read(tmp_path, monkeypatch):
    root = str(tmp_path)
    _seed_recovery_tasks(root, [
        ("live", "running", {"session_id": "stored-session", "receipt": {"job_id": "stored-job"}}),
        ("restored", "running", {"session_id": "restored-session"}),
    ])
    monkeypatch.setattr(async_watcher, "_registry", {})
    monkeypatch.setattr(async_watcher, "_injected", set())
    monkeypatch.setattr(async_watcher, "_enabled", lambda: True)
    monkeypatch.setattr(async_watcher, "_record_async_runtime", Mock())
    monkeypatch.setattr(async_protein_run, "discover_pending_runs", lambda *_args, **_kwargs: [])
    load = recovery.SharedTracker.watcher_recovery_tasks

    async def verify():
        loop = asyncio.get_running_loop()
        loop_thread = get_ident()
        started = asyncio.Event()
        release = Event()

        def blocked_read(workdir, *, registered):
            loop.call_soon_threadsafe(started.set)
            assert get_ident() != loop_thread
            assert release.wait(timeout=2)
            assert registered == frozenset()
            return load(workdir, registered=registered)

        monkeypatch.setattr(recovery.SharedTracker, "watcher_recovery_tasks", blocked_read)
        pending = asyncio.create_task(async_watcher._recover_pending_from_tracker_async(root))
        try:
            await asyncio.wait_for(started.wait(), timeout=2)
            assert not pending.done()
            async_watcher.register("LOCAL-live", "live-session", job_id="live-job", workdir=root)
        finally:
            release.set()
        assert await asyncio.wait_for(pending, timeout=2) == 1

    asyncio.run(verify())
    assert async_watcher._registry["LOCAL-live"]["session_id"] == "live-session"
    assert async_watcher._registry["LOCAL-live"]["job_id"] == "live-job"
    assert async_watcher._registry["LOCAL-restored"]["session_id"] == "restored-session"


def test_remote_recovery_reads_due_ids_without_projecting_tasks(tmp_path, monkeypatch):
    root = str(tmp_path)
    active_lease = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    receipt = {"job_id": "remote"}
    rows = [
        ("cancel", "completed", {"workspace": {"cancellation": {"state": "pending"}}, "lease": active_lease}),
        ("submitted", "queued", {"receipt": receipt}),
        ("legacy-ref", "queued", {"workspace": {"job_id": "remote"}}),
        ("lost-receipt", "queued", {"workspace": {"local_submission": {"run_id": "local"}}}),
        ("transfer", "failed", {"receipt": receipt, "workspace": {"transfer_state": "retry_wait"}}),
        ("ready", "completed", {"receipt": receipt, "workspace": {"transfer_state": "ready"}}),
        ("active", "running", {"lease": active_lease}),
        ("expired", "claimed", {"lease": "2020-01-01T00:00:00Z"}),
        ("legacy-lease", "retrying", {"lease": "unknown"}),
        ("ordinary-queued", "queued", {}),
        ("deleted", "completed", {"receipt": receipt, "deleted": "2026-12-08"}),
    ]
    _seed_recovery_tasks(root, rows)
    tasks = recovery.SharedTracker.list_tasks(root)
    expected = [task["task_id"] for task in tasks if recovery.needs_recovery(task, recovery.time.time())]
    assert expected == ["cancel", "submitted", "legacy-ref", "lost-receipt", "transfer", "expired", "legacy-lease"]

    monkeypatch.setattr(recovery, "tracker_roots", lambda _: [root])
    monkeypatch.setattr(WorkflowRunManager, "list_recovery_runs", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(recovery.SharedTracker, "_task_row_to_task", Mock(side_effect=AssertionError("decoded task")))
    collect = AsyncMock()
    monkeypatch.setattr(recovery, "reconcile_task", collect)
    assert asyncio.run(recovery.reconcile_roots(root)) == [root]
    assert [call.args for call in collect.await_args_list] == [(key, root) for key in expected]


def _write_workflow(root, run_id, status, *, version=1, metadata=None):
    path = Path(root) / ".tcode" / "workflow" / "runs" / f"{run_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    run = WorkflowRun(run_id, "fixture", "session", status=status, version=version, metadata=metadata or {})
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(run.to_dict()), encoding="utf-8")
    if path.exists():
        # Atomic writers may preserve the timestamp. The replacement inode still changes.
        stamp = path.stat()
        os.utime(temporary, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    temporary.replace(path)


def test_recovery_skips_history_and_refreshes_workflows_after_task_reconciliation(tmp_path, monkeypatch):
    root = str(tmp_path)
    for index in range(8):
        _write_workflow(root, f"history-{index}", "completed")
    _write_workflow(root, "restarted", "completed")
    _write_workflow(root, "deleted", "queued")
    _write_workflow(root, "terminating", "terminated", metadata={
        "terminated": True, "termination_cleanup_pending": True,
    })
    _write_workflow(root, "terminated", "terminated", metadata={"terminated": True})
    monkeypatch.setattr(recovery, "tracker_roots", lambda _: [root])
    monkeypatch.setattr(recovery.SharedTracker, "remote_recovery_task_leases", lambda _: [("remote", "")])
    terminate = AsyncMock()
    monkeypatch.setattr(recovery, "reconcile_workflow_termination", terminate)

    async def reconcile(task_id, workdir):
        terminate.assert_awaited_once()
        assert terminate.await_args.args[0].run_id == "terminating"
        assert (task_id, workdir) == ("remote", root)
        _write_workflow(root, "restarted", "queued", version=2)
        _write_workflow(root, "new", "collecting")
        (tmp_path / ".tcode" / "workflow" / "runs" / "deleted.json").unlink()

    monkeypatch.setattr(recovery, "reconcile_task", reconcile)
    sync = Mock(side_effect=lambda run, _: run)
    schedule = Mock()
    monkeypatch.setattr(workflow_api, "_sync_workflow_async_waiting_run", sync)
    monkeypatch.setattr(workflow_api, "_schedule_workflow_auto_continue_for_run", schedule)
    load = Mock(wraps=WorkflowRunManager._load)
    monkeypatch.setattr(WorkflowRunManager, "_load", load)

    asyncio.run(recovery.reconcile_roots(root))
    assert [(call.args[0].run_id, call.args[0].version) for call in sync.call_args_list] == [
        ("new", 1), ("restarted", 2),
    ]
    assert schedule.call_count == 2
    for index in range(8):
        assert sum(call.args[0] == f"history-{index}" for call in load.call_args_list) == 1

    load.reset_mock()
    assert [run.run_id for run in WorkflowRunManager.list_recovery_runs("termination", workdir=root)] == ["terminating"]
    assert [run.run_id for run in WorkflowRunManager.list_recovery_runs("continuation", workdir=root)] == ["new", "restarted"]
    assert [call.args[0] for call in load.call_args_list] == ["terminating", "new", "restarted"]


def test_workflow_termination_reads_only_linked_tasks_and_keeps_owner_boundary(tmp_path, monkeypatch):
    root = str(tmp_path)
    scoped = str(tmp_path / "scoped")
    monkeypatch.setenv("TCODE_WORKDIR", root)
    monkeypatch.delenv("TCODE_SHARED_TRACKER_DB_PATH", raising=False)
    owner = {"tenant_id": "tenant", "user_id": "user", "workspace_id": "workspace"}
    _seed_recovery_tasks(scoped, [
        ("local", "queued", {"session_id": "other", "workspace": owner}),
        ("receipt", "running", {
            "session_id": "other", "receipt": {"job_id": "remote"},
            "workspace": {**owner, "job_id": "different"},
        }),
        ("deleted", "running", {"workspace": owner, "deleted": "2026-12-08"}),
        ("wrong-kind", "running", {"workspace": owner, "kind": "other"}),
        *((f"history-{i}", "completed", {"session_id": "old-worker"}) for i in range(100)),
    ])
    _seed_recovery_tasks(root, [
        ("root-identifier", "completed", {"workspace": owner, "session_id": "other"}),
        ("primary-session", "running", {"workspace": owner}),
        ("parent-session", "running", {"workspace": owner, "session_id": "other", "parent_session_id": "worker"}),
        ("legacy-session", "running", {"workspace": {**owner, "session_id": 321}, "session_id": "other"}),
        ("foreign", "running", {"workspace": {**owner, "workspace_id": "foreign"}}),
        ("already-pending", "completed", {"workspace": {**owner, "cancellation": {"state": "pending"}}}),
        *((f"root-history-{i}", "completed", {"session_id": "old-worker"}) for i in range(100)),
    ])
    _write_workflow(scoped, "terminated", "terminated", metadata={"terminated": True})
    stopped = WorkflowRunManager.get("terminated", workdir=scoped)
    stopped.stage_states = [
        WorkflowStageState("one", "One", "agent", "tool", metadata={
            "worker_session_id": "worker",
            "async_tool_refs": [
                {"issue_id": "local", "identifier": "LOCAL-local", "job_id": "remote"},
                {"identifier": "LOCAL-root-identifier"},
                {"id": "deleted"}, {"id": "wrong-kind"}, {"id": "missing"},
            ],
        }),
        WorkflowStageState("two", "Two", "agent", "tool", metadata={"worker_session_id": 321}),
    ]
    monkeypatch.setattr(SessionManager, "get", AsyncMock(return_value=SimpleNamespace(**owner)))
    cancel_session = AsyncMock()
    monkeypatch.setattr(ServerState, "cancel_session", cancel_session)
    project_task = recovery.SharedTracker._task_row_to_task
    project = Mock(wraps=project_task)
    monkeypatch.setattr(recovery.SharedTracker, "_task_row_to_task", project)

    asyncio.run(recovery.reconcile_workflow_termination(stopped, scoped))
    assert {call.args[0] for call in cancel_session.await_args_list} == {"worker", "321"}
    assert {call.args[0]["task_id"] for call in project.call_args_list} == {
        "local", "receipt", "root-identifier", "primary-session", "parent-session", "legacy-session",
        "foreign", "already-pending",
    }
    assert project.call_count == 13
    local = recovery.SharedTracker.get_task(task_id="local", workdir=scoped)
    assert local["status"] == "cancelled"
    assert local["workspace"]["cancellation"]["state"] == "confirmed"
    for task_id in ("primary-session", "parent-session", "legacy-session", "already-pending"):
        task = recovery.SharedTracker.get_task(task_id=task_id, workdir=root)
        assert task["workspace"]["cancellation"]["state"] == "pending"
    assert "cancellation" not in recovery.SharedTracker.get_task(task_id="foreign", workdir=root)["workspace"]
    assert len(recovery.SharedTracker.list_task_events("receipt", workdir=scoped)) == 1
    latest = WorkflowRunManager.get("terminated", workdir=scoped)
    assert latest.metadata["termination_pending_jobs"] == 5
    assert latest.metadata["termination_cleanup_error"] == "关联任务所有权尚待核对"


def test_cancellation_checks_owner_again_in_write_transaction(tmp_path):
    root = str(tmp_path)
    owner = {"tenant_id": "t", "user_id": "u", "workspace_id": "original"}
    _seed_recovery_tasks(root, [("changed", "running", {"workspace": owner})])
    tracker = recovery.SharedTracker
    assert tracker.workflow_termination_candidates(root, refs={"changed"}, worker_ids=set())
    with closing(tracker._connect(root)) as conn:
        conn.execute("DELETE FROM tracker_tasks WHERE task_id = 'changed'")
    _seed_recovery_tasks(root, [("changed", "running", {"workspace": {**owner, "workspace_id": "different"}})])

    with pytest.raises(TrackerIssueConflict, match="任务所有权"):
        tracker.request_cancellation(task_id="changed", workdir=root, expected_owner=owner)
    assert "cancellation" not in tracker.get_task(task_id="changed", workdir=root)["workspace"]
