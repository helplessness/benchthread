"""P0-3. Physical stores, partitions and authorized original identities."""

from __future__ import annotations

import os
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from tcode_agent.maintenance.guard import Control
from tcode_agent.maintenance.inventory import read_task
from tcode_agent.maintenance.paths import Blocked
from tcode_agent.maintenance.recovery import Recovery
from tcode_agent.maintenance.snapshot import (
    _files, capture, inspect_snapshot, restore_copy, verified,
)
from tcode_agent.runtime.shared_tracker import SharedTracker as Tracker
from tcode_agent.runtime.task_runtime import TaskRuntimeStore as Runtime
from tcode_agent.session import SessionEventStore, SessionSQLiteStore


def seed_task(workspace, user):
    workspace.mkdir(parents=True, exist_ok=True)
    owner = {"tenant_id": "lab", "user_id": user, "workspace_id": "ws-" + user}
    session = "session-" + user
    task = "task-" + user
    link = {**owner, "workdir": str(workspace), "control_workdir": str(workspace)}
    Tracker.upsert_issue({
        "id": task, "identifier": "T-" + user, "session_id": session,
        "status": "running", "workspace": link, "title": task,
        "submit_input": {"workspace": link, "workdir": str(workspace)},
    }, workdir=str(workspace))
    for status in ("ready", "waiting_external"):
        Runtime.record_event(
            runtime_id="same", runtime_kind="mcp_job", status=status,
            external_id="T-" + user, tracker_task_id=task, session_id=session,
            metadata={**owner, "job_id": "pending-" + user, "receipt": "uncertain"},
            workdir=str(workspace),
        )
    return tuple(owner.values())


@pytest.mark.parametrize("layout", ["default", "derived", "shared"])
def test_two_workspaces_same_runtime_distinct_owners_and_receipts(station, monkeypatch, layout):
    parent = station.parent
    base = parent / "users" if layout == "shared" else station / "workdirs"
    if layout != "default":
        monkeypatch.setenv("TCODE_SHARED_TRACKER_DB_PATH", str(station / "tmp/tracker.sqlite"))
    if layout == "shared":
        monkeypatch.setenv("TCODE_USER_WORKDIRS_ROOT", str(base))
    with Control(station).hold(create=True) as c:
        owners, roots = {}, {}
        for user in ("a", "b"):
            root = roots[user] = base / "lab" / user / ("ws-" + user)
            owners[user] = seed_task(root, user)
            sid = "session-" + user
            session = dict(id=sid, title=user, tenant_id="lab", user_id=user,
                           workspace_id="ws-" + user, workdir=str(root), messages=[])
            SessionEventStore.record_snapshot(sid, snapshot=session)
            SessionSQLiteStore.upsert(session)
        extra = {"external-users": base} if layout == "shared" else {}
        dbs = {Tracker.db_path(str(path)) for path in roots.values()}
        assert len(dbs) == (1 if layout == "shared" else 2)
        if layout == "derived":
            assert all(p.name.startswith("tracker-") and p.name.endswith(".sqlite") for p in dbs)
        if layout == "shared":
            with pytest.raises(Blocked, match="external_root_required"):
                capture(c, freeze=False)
        early = capture(c, freeze=False, extra=extra)
        (station / "latest").write_bytes(b"final")
        capture(c, freeze=True, extra=extra)
        assert not inspect_snapshot(c, early)["boundary_match"]
        manifest = verified(c)[1]
        counts = manifest["inventory"]["counts"]
        assert counts["sessions"] == counts["partitions"] == counts["tasks"] == 2
        assert counts["references"] == counts["events"] == 4
        assert counts["tracker_task_events"] == counts["tracker_tasks"] == 2
        assert not manifest["inventory"]["issues"]
        candidate = restore_copy(c, parent / "staged")
        before = _files(candidate)
        check = Recovery(c)
        assert check.check_copy(candidate) == check.check_copy(candidate)
        for user, original in roots.items():
            workspace = (candidate / "external-users" / original.relative_to(base)
                         if layout == "shared" else candidate / "data" / original.relative_to(station))
            args = dict(workspace=workspace, runtime_id="same")
            for _ in range(2):
                item = read_task(candidate, manifest, owner=owners[user], **args)
                record = item["record"]
                assert record["status"] == "waiting_external"
                assert record["tracker_task_id"] == "task-" + user
                assert record["session_id"] == "session-" + user
                assert item["references"] == ["T-" + user, "pending-" + user]
                assert [n for n, _ in item["events"]] == [1, 2]
                assert record["metadata"]["receipt"] == "uncertain"
            wrong = owners["a" if user == "b" else "b"]
            with pytest.raises(Blocked, match="task_unavailable"):
                read_task(candidate, manifest, owner=wrong, **args)
            with pytest.raises(Blocked, match="unmapped_partition"):
                read_task(candidate, manifest, workspace=original, runtime_id="same", owner=owners[user])
            assert _files(candidate) == before
        db = next(iter(dbs))
        (candidate / "data" / db.relative_to(station)).unlink()
        with pytest.raises(Blocked, match="copy_mismatch"):
            check.check_copy(candidate)
        assert db.exists()


def test_legacy_is_never_imported_by_query_or_initialization(station):
    assert Runtime.get("missing", workdir=str(station)) is None
    assert Tracker.list_tasks(workdir=str(station)) == []
    assert Tracker.load_issue_store(workdir=str(station)) == {"issues": []}
    assert not station.exists()
    legacy = station / ".tcode/runtime/task_runtime"
    legacy.mkdir(parents=True)
    (legacy / "runtimes.json").write_text("{}")
    original = _files(station)
    with pytest.raises(RuntimeError, match="task_import_required"):
        Runtime.get("old", workdir=str(station))
    assert _files(station) == original


def test_moved_store_read_does_not_register_an_empty_partition(station, monkeypatch):
    db = station / "tmp/tracker.sqlite"
    monkeypatch.setenv("TCODE_SHARED_TRACKER_DB_PATH", str(db))
    first = station.parent / "original"
    other = station.parent / "changed"
    seed_task(first, "test")
    assert Runtime.get("same", workdir=str(first))["session_id"] == "session-test"
    with pytest.raises(RuntimeError, match="task_partition_unmapped"):
        Runtime.get("same", workdir=str(other))
    assert not other.exists()
    with closing(sqlite3.connect(db)) as read:
        assert read.execute("SELECT workdir FROM task_runtime_imports").fetchall() == [(str(first),)]


@pytest.mark.parametrize("problem", ["lost", "foreign-db", "owner", "events", "refs", "old", "tracker"])
def test_invalid_or_rolled_back_partition_cannot_be_declared_empty(station, problem):
    with Control(station).hold(create=True) as c:
        root = station / "workdirs/lab/a/ws-a"
        seed_task(root, "a")
        db = Tracker.db_path(str(root))
        capture(c, freeze=False)
        if problem == "lost":
            db.unlink()
        elif problem == "foreign-db":
            shutil.copyfile(db, station / "unknown.sqlite")
        else:
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.execute({
                    "owner": "UPDATE task_runtime_records SET user_id='changed'",
                    "events": "DELETE FROM task_runtime_events WHERE seq=2",
                    "refs": "DELETE FROM task_runtime_references",
                    "old": "UPDATE task_runtime_imports SET workdir='/not-a-mount'",
                    "tracker": "UPDATE tracker_tasks SET session_id='alien'",
                }[problem])
        capture(c, freeze=True)
        assert inspect_snapshot(c)["issues"]
        copy = restore_copy(c, station.parent / "blocked")
        with pytest.raises(Blocked, match="unverified_boundary"):
            Recovery(c).check_copy(copy)


@pytest.mark.parametrize("derived", [True, False])
def test_actual_background_discovery_matches_all_partition_paths(station, monkeypatch, derived):
    from tcode_agent.server import _shared

    if derived:
        monkeypatch.setenv("TCODE_SHARED_TRACKER_DB_PATH", str(station / "tmp/db.sqlite"))
    monkeypatch.setattr(_shared.ServerState, "get_workdir", staticmethod(lambda: str(station)))
    expected = [str(station)]
    for user in ["alice", "bob"]:
        workspace = station / "workdirs/lab" / user / "work"
        workspace.mkdir(parents=True)
        Tracker.ensure_initialized(str(workspace))
        expected.append(str(workspace))
    assert _shared._discover_local_issue_store_workdirs() == expected
    assert _shared._discover_local_issue_store_workdirs() == expected
