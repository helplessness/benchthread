import asyncio
import sqlite3
from contextlib import closing
from threading import Event, get_ident
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from tcode_agent.runtime import async_watcher
from tcode_agent.runtime.shared_tracker import SharedTracker
from tcode_agent.runtime.task_runtime import TaskRuntimeStore, task_runtime_id_for_external_job
from tcode_agent.server import symphony_api
from tcode_agent.session.manager import SessionManager


def _seed_issues(workdir, rows):
    with closing(SharedTracker._connect(workdir)) as conn, conn:
        conn.execute("BEGIN")
        conn.executemany(
            """
            INSERT INTO tracker_tasks (
                task_id, identifier, status, kind, created_at, updated_at, deleted_at
            ) VALUES (?, ?, ?, ?, ?, '', ?)
            """,
            rows,
        )


def test_registered_issue_page_only_decodes_matching_tasks_in_scope_order(tmp_path, monkeypatch):
    root = str(tmp_path)
    scoped = str(tmp_path / "workspace")
    kind = "symphony_local_issue"
    _seed_issues(root, [
        ("root-job", " \tLOCAL-1\r", "completed", kind, "1", ""),
        ("root-other", "LOCAL-2", "running", kind, "2", ""),
        ("deleted", "LOCAL-3", "completed", kind, "3", "4"),
        ("generic", "LOCAL-4", "completed", "other", "4", ""),
        *((str(n), f"LOCAL-history-{n}", "completed", kind, "5", "") for n in range(1_000)),
    ])
    _seed_issues(scoped, [("scoped-job", "LOCAL-1", "running", kind, "2", "")])
    monkeypatch.setattr(async_watcher, "_registry", {
        "LOCAL-1": {"workdir": scoped}, "LOCAL-2": {}, "LOCAL-3": {}, "LOCAL-4": {},
    })
    project = Mock(wraps=SharedTracker._task_row_to_issue)
    monkeypatch.setattr(SharedTracker, "_task_row_to_issue", project)

    scopes = async_watcher._registry_issue_scopes(root)
    matches = async_watcher._read_registry_issues(tuple(async_watcher._registry), scopes)
    assert [(row["id"], row["_tracker_workdir"]) for row in matches] == [
        ("scoped-job", scoped), ("root-other", root),
    ]
    assert [call.args[0]["task_id"] for call in project.call_args_list] == [
        "root-job", "root-other", "scoped-job",
    ]
    fallback_scopes = async_watcher._registry_issue_scopes(scoped, server_workdir=root)
    fallback = async_watcher._read_registry_issues(("LOCAL-1",), fallback_scopes)
    assert [(row["id"], row["_tracker_workdir"]) for row in fallback] == [("root-job", root)]


def test_watcher_ignores_status_read_for_replaced_registration(tmp_path, monkeypatch):
    root = str(tmp_path)
    identifier = "LOCAL-old"
    _seed_issues(root, [("task", identifier, "completed", "symphony_local_issue", "", "")])
    monkeypatch.setattr(async_watcher, "_registry", {identifier: {"session_id": "old"}})
    inject = AsyncMock()
    monkeypatch.setattr(async_watcher, "_inject_result", inject)
    read = SharedTracker.issues_by_identifiers

    async def verify():
        loop = asyncio.get_running_loop()
        loop_thread = get_ident()
        entered = asyncio.Event()
        release = Event()

        def read_in_thread(identifiers, *, workdir):
            loop.call_soon_threadsafe(entered.set)
            assert get_ident() != loop_thread
            assert release.wait(timeout=2)
            return read(identifiers, workdir=workdir)

        monkeypatch.setattr(SharedTracker, "issues_by_identifiers", read_in_thread)
        observer = asyncio.create_task(async_watcher._check_completed_jobs(workdir=root))
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            async_watcher._registry[identifier] = {"session_id": "new"}
        finally:
            release.set()
        await asyncio.wait_for(observer, timeout=2)

    asyncio.run(verify())
    inject.assert_not_awaited()
    assert async_watcher._registry[identifier] == {"session_id": "new"}


def test_watcher_waits_for_observation_commit_without_repeating_delivery(tmp_path, monkeypatch):
    root = str(tmp_path)
    identifier = "LOCAL-finished"
    _seed_issues(root, [("task", identifier, "completed", "symphony_local_issue", "", "")])
    monkeypatch.setattr(async_watcher, "_registry", {identifier: {"session_id": "fixture", "workdir": root}})
    monkeypatch.setattr(async_watcher, "_injected", set())
    inject = AsyncMock()
    monkeypatch.setattr(async_watcher, "_inject_result", inject)
    record = async_watcher._record_async_runtime

    async def verify():
        loop = asyncio.get_running_loop()
        loop_thread = get_ident()
        writing = asyncio.Event()

        def record_in_thread(*args, **kwargs):
            loop.call_soon_threadsafe(writing.set)
            assert get_ident() != loop_thread
            return record(*args, **kwargs)

        monkeypatch.setattr(async_watcher, "_record_async_runtime", record_in_thread)
        with closing(sqlite3.connect(SharedTracker.db_path(root))) as blocker:
            blocker.execute("BEGIN IMMEDIATE")
            first = asyncio.create_task(async_watcher._check_completed_jobs(workdir=root))
            try:
                await asyncio.wait_for(writing.wait(), timeout=2)
                assert not first.done()
                await asyncio.wait_for(async_watcher._check_completed_jobs(workdir=root), timeout=2)
                inject.assert_not_awaited()
            finally:
                blocker.rollback()
        await asyncio.wait_for(first, timeout=2)

    asyncio.run(verify())
    inject.assert_awaited_once()


def test_delivery_waits_off_loop_for_sync_state_before_collection(tmp_path, monkeypatch):
    root = str(tmp_path)
    identifier = "LOCAL-DELIVERY"
    issue = SharedTracker.upsert_issue({"id": "task", "identifier": identifier, "state": "Done"}, root)
    reg = {"session_id": "session", "workdir": root}
    monkeypatch.setattr(async_watcher, "_registry", {identifier: reg})
    monkeypatch.setattr(SessionManager, "get", AsyncMock(return_value=SimpleNamespace(metadata={})))
    persist = async_watcher._patch_tracker_sync_state

    async def collect(*args):
        row = await asyncio.to_thread(SharedTracker.get_task, task_id="task", workdir=root)
        assert row["metadata"]["async_watcher"]["sync_status"] == "syncing"
        raise ConnectionError("fixture offline")

    remote = AsyncMock(side_effect=collect)
    monkeypatch.setattr(async_watcher, "_collect_job_result", remote)

    async def verify():
        loop = asyncio.get_running_loop()
        loop_thread = get_ident()
        started = asyncio.Event()

        def persist_in_thread(**kwargs):
            loop.call_soon_threadsafe(started.set)
            assert get_ident() != loop_thread
            return persist(**kwargs)

        monkeypatch.setattr(async_watcher, "_patch_tracker_sync_state", persist_in_thread)
        with closing(sqlite3.connect(SharedTracker.db_path(root))) as blocker:
            blocker.execute("BEGIN IMMEDIATE")
            task = asyncio.create_task(async_watcher._inject_result(
                identifier=identifier, reg=reg, issue=issue, workdir=root,
            ))
            try:
                await asyncio.wait_for(started.wait(), timeout=2)
                assert not task.done()
                remote.assert_not_awaited()
            finally:
                blocker.rollback()
        assert not await asyncio.wait_for(task, timeout=2)

    asyncio.run(verify())
    remote.assert_awaited_once()
    row = SharedTracker.get_task(task_id="task", workdir=root)
    assert row["metadata"]["async_watcher"]["sync_status"] == "retry_wait"
    assert reg["retry_count"] == 1


@pytest.mark.parametrize("exists", [True, False])
def test_manual_delivery_serializes_retry_and_preserves_missing_registration(tmp_path, monkeypatch, exists):
    root = str(tmp_path)
    identifier = "LOCAL-RETRY"
    old = {"session_id": "old", "workdir": root}
    monkeypatch.setattr(async_watcher, "_registry", {identifier: old})
    monkeypatch.setattr(async_watcher, "_injected", {identifier})
    monkeypatch.setattr(async_watcher, "_observing", set())
    monkeypatch.setattr(async_watcher, "_enabled", lambda: True)
    SharedTracker.ensure_initialized(root)
    if exists:
        _seed_issues(root, [("task", identifier, "completed", "symphony_local_issue", "", "")])
    inject = AsyncMock(return_value=True)
    monkeypatch.setattr(async_watcher, "_inject_result", inject)
    read = async_watcher._read_registry_issues

    async def verify():
        loop = asyncio.get_running_loop()
        loop_thread = get_ident()
        started = asyncio.Event()
        release = Event()

        def read_in_thread(*args):
            loop.call_soon_threadsafe(started.set)
            assert get_ident() != loop_thread
            assert release.wait(timeout=2)
            return read(*args)

        monkeypatch.setattr(async_watcher, "_read_registry_issues", read_in_thread)
        pending = asyncio.create_task(async_watcher.reconcile_job(identifier, session_id="current", workdir=root))
        try:
            await asyncio.wait_for(started.wait(), timeout=2)
            retry = await async_watcher.reconcile_job(identifier, session_id="competing", workdir=root)
            assert retry["status"] == "syncing"
            inject.assert_not_awaited()
        finally:
            release.set()
        return await asyncio.wait_for(pending, timeout=2)

    result = asyncio.run(verify())
    if exists:
        assert result["status"] == "succeeded"
        inject.assert_awaited_once()
        assert inject.await_args.kwargs["reg"]["session_id"] == "current"
    else:
        assert result["status"] == "not_found"
        inject.assert_not_awaited()
        assert async_watcher._registry[identifier] is old and identifier in async_watcher._injected
        assert TaskRuntimeStore.get(task_runtime_id_for_external_job(identifier), workdir=root) is None


def test_symphony_callback_checks_only_the_named_registration(tmp_path, monkeypatch):
    root = str(tmp_path)
    _seed_issues(root, [
        (key, key, "completed", "symphony_local_issue", "", "")
        for key in ("LOCAL-first", "LOCAL-second")
    ])
    monkeypatch.setattr(async_watcher, "_registry", {
        "LOCAL-first": {"session_id": "one"}, "LOCAL-second": {"session_id": "two"},
    })
    monkeypatch.setattr(async_watcher, "_injected", set())
    monkeypatch.setattr(async_watcher, "_record_async_runtime", Mock())
    monkeypatch.setattr(symphony_api.ServerState, "get_workdir", lambda: root)
    inject = AsyncMock(return_value=True)
    monkeypatch.setattr(async_watcher, "_inject_result", inject)

    async def run():
        await symphony_api.symphony_job_callback(symphony_api.SymphonyJobCallbackRequest(
            identifier="LOCAL-missing", state="Done",
        ))
        inject.assert_not_awaited()
        await symphony_api.symphony_job_callback(symphony_api.SymphonyJobCallbackRequest(
            identifier="LOCAL-second", state="Done",
        ))
        inject.assert_awaited_once()
        assert inject.await_args.kwargs["identifier"] == "LOCAL-second"
        assert inject.await_args.kwargs["issue"]["_tracker_workdir"] == root

    asyncio.run(run())
