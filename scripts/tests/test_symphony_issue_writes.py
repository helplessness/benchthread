import asyncio
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from threading import get_ident
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tcode_agent.atomic_storage import atomic_write_json
from tcode_agent.runtime.shared_tracker import SharedTracker
from tcode_agent.server import _shared, job_artifacts_api, symphony_api, workdirs


@pytest.fixture
def symphony_workspace(tmp_path, monkeypatch):
    context = workdirs.WorkspaceContext("tenant", "owner", "workspace")
    root = str(tmp_path)
    scoped = workdirs.resolve_user_workdir_path(
        root, context.workspace_id, tenant_id=context.tenant_id, user_id=context.user_id,
    )
    scoped.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("TCODE_WORKDIR", root)
    monkeypatch.delenv("TCODE_SHARED_TRACKER_DB_PATH", raising=False)
    monkeypatch.setattr(_shared.ServerState, "get_workdir", lambda: root)
    monkeypatch.setattr(symphony_api, "_workspace_context_from_request", lambda *args, **kwargs: context)
    monkeypatch.setattr(symphony_api, "_trigger_symphony_refresh", AsyncMock(return_value=True))
    app = FastAPI()
    app.include_router(symphony_api.router)
    app.include_router(job_artifacts_api.workspace_router)
    app.include_router(job_artifacts_api.router)
    with TestClient(app) as client:
        yield client, scoped, vars(context)


def test_symphony_list_artifact_reconciliation_keeps_concurrent_enqueue_and_cancellation(symphony_workspace, monkeypatch):
    client, workspace, owner = symphony_workspace
    for task_id in ("finishes", "cancel-race"):
        artifacts = workspace / task_id
        artifacts.mkdir()
        atomic_write_json(artifacts / "mcp_result.json", {"summary": "fixture complete"})
        SharedTracker.upsert_issue({
            "id": task_id, "identifier": f"LOCAL-{task_id}", "state": "In Progress",
            "workspace": {**owner, "workdir": str(artifacts)},
        }, str(workspace))

    reconcile = SharedTracker.reconcile_issue_results
    publish = Mock(wraps=SharedTracker._materialize_issue_store_conn)

    def interleave(observations, workdir):
        SharedTracker.upsert_issue({
            "id": "arrived", "identifier": "LOCAL-arrived", "state": "Todo", "workspace": owner,
        }, workdir)
        SharedTracker.record_result(task_id="cancel-race", status="cancelled", workdir=workdir)
        with patch.object(SharedTracker, "_materialize_issue_store_conn", publish):
            return reconcile(observations, workdir)

    monkeypatch.setattr(SharedTracker, "reconcile_issue_results", interleave)
    response = client.get("/api/symphony/local-issues")
    assert response.status_code == 200
    projection = {issue["id"]: issue for issue in response.json()["issues"]}
    assert projection["finishes"]["state"] == "Done"
    assert json.loads(projection["finishes"]["result_summary"]) == {"summary": "fixture complete"}
    assert projection["cancel-race"]["state"] == "Cancelled"
    publish.assert_called_once()
    assert SharedTracker.get_task(task_id="arrived", workdir=str(workspace))["status"] == "queued"
    assert SharedTracker.get_task(task_id="finishes", workdir=str(workspace))["status"] == "completed"
    assert not any(event["kind"] == "deleted" for event in SharedTracker.list_task_events("arrived", str(workspace)))
    publish.reset_mock()
    with patch.object(SharedTracker, "_materialize_issue_store_conn", publish):
        response = client.get("/api/symphony/local-issues")
    assert response.status_code == 200
    assert "arrived" in {issue["id"] for issue in response.json()["issues"]}
    publish.assert_not_called()


def test_symphony_list_reads_job_directory_from_escaped_description(symphony_workspace):
    client, workspace, owner = symphony_workspace
    real_directory = workspace / ('项目"结果\\目录' if os.name != "nt" else "项目结果")
    real_directory.mkdir()
    atomic_write_json(real_directory / "mcp_result.json", {"summary": "from actual job directory"})
    other_directory = workspace / "other"
    other_directory.mkdir()
    atomic_write_json(other_directory / "mcp_result.json", {"summary": "from unrelated directory"})
    real_input = json.dumps({"workdir": str(real_directory)})
    other_input = json.dumps({"workdir": str(other_directory)})

    for suffix, description, fields in (
        ("routed", f"Earlier tool arguments: {other_input}\nsubmit_job.input: {real_input}", {}),
        ("legacy", f"参数：{{\"input\": {real_input}}}", {}),
        ("workspace", f"submit_job.input: {other_input}", {"workdir": str(real_directory)}),
        ("unrelated", f"{other_input}\nsubmit_job.input: {{}}", {}),
    ):
        SharedTracker.upsert_issue({
            "id": suffix, "identifier": f"LOCAL-{suffix}", "state": "In Progress",
            "workspace": {**owner, **fields}, "description": description,
        }, str(workspace))

    response = client.get("/api/symphony/local-issues")
    assert response.status_code == 200
    issues = {issue["id"]: issue for issue in response.json()["issues"]}
    for suffix in ("routed", "legacy", "workspace"):
        assert issues[suffix]["state"] == "Done"
        assert json.loads(issues[suffix]["result_summary"]) == {"summary": "from actual job directory"}
    assert issues["unrelated"]["state"] == "In Progress"


@pytest.mark.parametrize(("method", "write_name"), [
    ("POST", "upsert_issue"), ("PATCH", "edit_issue"), ("DELETE", "delete_issue"),
])
def test_symphony_issue_mutations_wait_off_loop(tmp_path, monkeypatch, method, write_name):
    root = str(tmp_path)
    monkeypatch.setenv("TCODE_USER_WORKDIRS_ROOT", str(tmp_path / "workdirs"))
    monkeypatch.delenv("TCODE_SHARED_TRACKER_DB_PATH", raising=False)
    monkeypatch.setattr(_shared.ServerState, "get_workdir", lambda: root)
    owner = {"tenant_id": "tenant", "user_id": "owner", "workspace_id": "fixture"}
    headers = {"X-TCode-Tenant-ID": "tenant", "X-TCode-User-ID": "owner", "X-TCode-Workspace-ID": "fixture"}
    workdir = str(workdirs.resolve_user_workdir_path(root, "fixture", tenant_id="tenant", user_id="owner"))
    path = SharedTracker.ensure_initialized(workdir)
    payload = {"description": "  本地任务\u2028下一行  "}
    if method != "POST":
        SharedTracker.upsert_issue({
            "id": "fixture", "identifier": "LOCAL-OLD", "state": "Done" if method == "DELETE" else "Todo",
            "workspace": owner,
        }, workdir)
        payload = {"id": "fixture", "title": "edited"} if method == "PATCH" else {"id": "fixture"}
    write = getattr(SharedTracker, write_name)
    refresh = AsyncMock(return_value=True)
    monkeypatch.setattr(symphony_api, "_trigger_symphony_refresh", refresh)
    app = FastAPI()
    app.include_router(symphony_api.router)

    @app.get("/probe")
    async def probe():
        return {"ok": True}

    async def verify():
        loop = asyncio.get_running_loop()
        request_thread = get_ident()
        entered = asyncio.Event()

        def write_in_thread(*args, **kwargs):
            loop.call_soon_threadsafe(entered.set)
            assert get_ident() != request_thread
            return write(*args, **kwargs)

        monkeypatch.setattr(SharedTracker, write_name, write_in_thread)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture.test") as client:
            with closing(sqlite3.connect(path)) as blocker:
                blocker.execute("BEGIN IMMEDIATE")
                request = asyncio.create_task(client.request(
                    method, "/api/symphony/local-issue", headers=headers, json=payload,
                ))
                try:
                    await asyncio.wait_for(entered.wait(), timeout=2)
                    assert not request.done()
                    assert (await asyncio.wait_for(client.get("/probe"), timeout=2)).json() == {"ok": True}
                    refresh.assert_not_awaited()
                finally:
                    blocker.rollback()
            response = await asyncio.wait_for(request, timeout=2)
            assert response.status_code == 200, response.text
            return response.json()

    result = asyncio.run(verify())
    if method == "POST":
        refresh.assert_awaited_once()
        assert result["title"] == "本地任务"
        assert SharedTracker.get_issue(task_id=result["id"], workdir=workdir)["description"] == "本地任务\u2028下一行"
    elif method == "PATCH":
        refresh.assert_awaited_once()
        assert SharedTracker.get_issue(task_id="fixture", workdir=workdir)["title"] == "edited"
    else:
        refresh.assert_not_awaited()
        assert SharedTracker.find_symphony_issue("LOCAL-OLD", workdir, deleted=True) is not None


def test_periodic_result_lookup_runs_off_loop_before_continuation(tmp_path, monkeypatch):
    workdir = str(tmp_path)
    atomic_write_json(tmp_path / "mcp_result.json", {"summary": "fixture completed"})
    SharedTracker.upsert_issue({
        "id": "task", "identifier": "LOCAL-TASK", "state": "In Progress",
        "workspace": {"workdir": workdir},
    }, workdir)
    load = _shared._load_symphony_memory_issue_store
    loop_thread = get_ident()

    def read_store(path):
        assert get_ident() != loop_thread
        return load(path)

    async def continue_from(store, *, workdir):
        assert get_ident() == loop_thread
        assert store["issues"][0]["state"] == "Done"
        return False

    monkeypatch.setattr(_shared, "_ASYNC_ISSUE_AUTO_RESUME_LOCK", None)
    monkeypatch.setattr(_shared, "_discover_local_issue_store_workdirs", lambda: [workdir])
    monkeypatch.setattr(_shared, "_load_symphony_memory_issue_store", read_store)
    continuation = AsyncMock(side_effect=continue_from)
    monkeypatch.setattr(_shared, "_process_async_issue_auto_resumes", continuation)
    asyncio.run(_shared._run_async_issue_auto_resume_once())
    continuation.assert_awaited_once()
    assert SharedTracker.get_task(task_id="task", workdir=workdir)["status"] == "completed"


def test_periodic_store_discovery_resolves_each_directory_once(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    storage = root / "accounts"
    tenant = storage / "tenant" / "owner"
    real = tenant / "z-real"
    other = storage / "other-tenant" / "owner" / "workspace"
    missing_db = tenant / "empty"
    for workdir in (real, other, missing_db):
        (workdir / "tmp").mkdir(parents=True)
    for workdir in (real, other):
        (workdir / "tmp" / "shared_tracker.sqlite").touch()
    alias = tenant / "a-alias"
    try:
        alias.symlink_to(real, target_is_directory=True)
    except OSError as error:
        pytest.skip(f"Directory symlinks are unavailable: {error}")

    monkeypatch.setenv("TCODE_USER_WORKDIRS_ROOT", "accounts")
    monkeypatch.setattr(_shared.ServerState, "get_workdir", lambda: str(root))
    resolve = Path.resolve
    resolved_paths = []

    def count_resolve(path, *args, **kwargs):
        resolved_paths.append(path)
        return resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", count_resolve)
    assert _shared._discover_local_issue_store_workdirs() == [str(root), str(other), str(alias)]
    assert resolved_paths == [root, storage, other, alias, real]


def test_symphony_manual_create_edit_cancel_and_delete_target_one_issue(symphony_workspace, monkeypatch):
    client, workspace, owner = symphony_workspace
    endpoint = "/api/symphony/local-issue"
    response = client.post(endpoint, json={"description": "fixture issue"})
    assert response.status_code == 200
    task_id = response.json()["id"]
    SharedTracker.upsert_issue({
        "id": "other", "identifier": "LOCAL-other", "state": "Todo", "workspace": owner,
    }, str(workspace))
    edit = SharedTracker.edit_issue

    def worker_updates_before_edit(issue_id, **kwargs):
        SharedTracker.patch_task(task_id=issue_id, workspace_patch={"agent_progress": 42}, workdir=str(workspace))
        return edit(issue_id, **kwargs)

    with patch.object(SharedTracker, "edit_issue", worker_updates_before_edit):
        response = client.patch(endpoint, json={"id": task_id, "title": "renamed", "labels": ["one"]})
    assert response.status_code == 200
    issue = response.json()["issue"]
    assert issue["title"] == "renamed"
    assert issue["workspace"]["agent_progress"] == 42
    assert issue["labels"] == ["one"]
    assert client.request("DELETE", endpoint, json={"id": task_id}).status_code == 400
    with patch.object(SharedTracker, "edit_issue", worker_updates_before_edit):
        assert client.patch(endpoint, json={"id": task_id, "state": "Done"}).status_code == 409
    assert SharedTracker.get_task(task_id=task_id, workdir=str(workspace))["status"] == "queued"

    response = client.patch(endpoint, json={"id": task_id, "title": "stopped", "state": "Cancelled"})
    assert response.status_code == 200
    assert response.json()["cancellation"]["cancelled"] is True
    assert response.json()["issue"]["title"] == "stopped"
    assert client.patch(endpoint, json={"id": task_id, "state": "Cancelled"}).status_code == 409

    publish = Mock(side_effect=OSError("fixture write failure"))
    with patch.object(SharedTracker, "_materialize_issue_store_conn", publish):
        assert client.request("DELETE", endpoint, json={"id": task_id}).status_code == 500
    assert SharedTracker.get_task(task_id=task_id, workdir=str(workspace))["status"] == "cancelled"
    assert not any(event["kind"] == "deleted" for event in SharedTracker.list_task_events(task_id, str(workspace)))

    assert client.request("DELETE", endpoint, json={"id": task_id}).json()["status"] == "deleted"
    assert client.request("DELETE", endpoint, json={"id": task_id}).json()["status"] == "already_deleted"
    assert SharedTracker.get_task(task_id="other", workdir=str(workspace))["status"] == "queued"


def test_symphony_owner_lookup_reads_on_worker_and_filters_both_live_and_deleted(symphony_workspace, monkeypatch):
    _, workspace, owner = symphony_workspace
    root = _shared.ServerState.get_workdir()
    context = workdirs.WorkspaceContext(**owner)
    for identifier, state in (("LOCAL-LIVE", "In Progress"), ("LOCAL-DELETED", "Done")):
        for store, task_id, claims, updated_at in (
            (str(workspace), "owned", owner, "2026-01-01T00:00:00Z"),
            (root, "foreign", {**owner, "user_id": "another-user"}, "2026-02-01T00:00:00Z"),
        ):
            key = f"{task_id}-{identifier}"
            SharedTracker.upsert_issue({
                "id": key, "identifier": identifier, "state": state,
                "updated_at": updated_at, "workspace": claims,
            }, store)
            if state == "Done":
                SharedTracker.delete_issue(task_id=key, workdir=store)

    reads = []
    find = SharedTracker.find_symphony_issue
    reconcile = _shared._reconcile_symphony_artifact_results

    def read_issue(identifier, workdir, **kwargs):
        reads.append(("deleted" if kwargs.get("deleted") else "live", workdir, get_ident()))
        return find(identifier, workdir, **kwargs)

    def read_artifacts(issues, workdir):
        reads.append(("artifacts", workdir, get_ident()))
        assert [issue["id"] for issue in issues] == ["owned-LOCAL-LIVE"]
        return reconcile(issues, workdir)

    monkeypatch.setattr(SharedTracker, "find_symphony_issue", read_issue)
    monkeypatch.setattr(_shared, "_reconcile_symphony_artifact_results", read_artifacts)

    async def verify():
        thread = get_ident()
        live = await _shared._locate_symphony_issue_store_entry(
            issue_identifier="LOCAL-LIVE", context=context, owner_wide=True,
        )
        assert live[0] == str(workspace) and live[1]["id"] == "owned-LOCAL-LIVE"
        deleted = await _shared._locate_deleted_symphony_issue(
            issue_identifier="LOCAL-DELETED", context=context,
        )
        assert deleted["id"] == "owned-LOCAL-DELETED"
        assert {(kind, path) for kind, path, _ in reads} == {
            ("live", str(workspace)), ("live", root), ("artifacts", str(workspace)),
            ("deleted", str(workspace)), ("deleted", root),
        }
        assert all(worker != thread for _, _, worker in reads)

    asyncio.run(verify())


def test_resume_updates_only_metadata_and_retains_new_issue(tmp_path, monkeypatch):
    workdir = str(tmp_path)
    monkeypatch.delenv("TCODE_SHARED_TRACKER_DB_PATH", raising=False)
    finished = SharedTracker.upsert_issue({
        "id": "finished", "identifier": "LOCAL-finished", "state": "Done",
        "resume_data": {"workflow_run_id": "fixture-workflow", "continuation_policy": "auto"},
    }, workdir)
    observed_before_resume = dict(finished)
    publish = Mock(wraps=SharedTracker._materialize_issue_store_conn)
    monkeypatch.setattr(SharedTracker, "_materialize_issue_store_conn", publish)

    async def resume(issue, *, workdir):
        assert issue["auto_resume_status"] == "running"
        SharedTracker.upsert_issue({"id": "newer", "identifier": "LOCAL-newer", "state": "Todo"}, workdir)
        return {"status": "completed"}

    monkeypatch.setattr(_shared, "_resume_session_after_async_issue", resume)
    assert asyncio.run(_shared._process_async_issue_auto_resumes({"issues": [finished]}, workdir=workdir))
    latest = SharedTracker.get_issue(task_id="finished", workdir=workdir)
    assert latest["auto_resume_status"] == "completed"
    assert latest["updated_at"] == finished["updated_at"]
    assert SharedTracker.get_task(task_id="newer", workdir=workdir)["status"] == "queued"
    assert not SharedTracker.record_issue_resume(observed_before_resume, {"auto_resume_status": "failed"}, workdir)
    publish.assert_called_once()
    path = SharedTracker._projection_paths(workdir)["issues"]
    inbox = {issue["id"]: issue for issue in json.loads(path.read_bytes())["issues"]}
    assert inbox["finished"]["state"] == "Done"
    assert "auto_resume_status" not in inbox["finished"]
    assert inbox["newer"]["state"] == "Todo"


@pytest.mark.parametrize("cancel_before_commit", [False, True])
def test_resume_waits_for_sqlite_without_blocking_the_loop(tmp_path, monkeypatch, cancel_before_commit):
    workdir = str(tmp_path)
    monkeypatch.delenv("TCODE_SHARED_TRACKER_DB_PATH", raising=False)
    issue = SharedTracker.upsert_issue({
        "id": "fixture", "identifier": "LOCAL-LOCKED", "state": "Done",
        "resume_data": {"workflow_run_id": "fixture-workflow", "continuation_policy": "auto"},
    }, workdir)
    record = SharedTracker.record_issue_resume
    resume = AsyncMock(return_value={"status": "completed"})
    monkeypatch.setattr(_shared, "_resume_session_after_async_issue", resume)

    async def verify():
        loop = asyncio.get_running_loop()
        loop_thread = get_ident()
        entered = asyncio.Event()
        settled = asyncio.Event()

        def write(*args):
            loop.call_soon_threadsafe(entered.set)
            try:
                assert get_ident() != loop_thread
                return record(*args)
            finally:
                loop.call_soon_threadsafe(settled.set)

        monkeypatch.setattr(SharedTracker, "record_issue_resume", write)
        with closing(sqlite3.connect(SharedTracker.db_path(workdir))) as blocker:
            blocker.execute("BEGIN IMMEDIATE")
            task = asyncio.create_task(_shared._process_async_issue_auto_resumes({"issues": [issue]}, workdir=workdir))
            try:
                await asyncio.wait_for(entered.wait(), timeout=2)
                assert not task.done()
                resume.assert_not_awaited()
                if cancel_before_commit:
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
            finally:
                blocker.rollback()

        if cancel_before_commit:
            await asyncio.wait_for(settled.wait(), timeout=2)
            resume.assert_not_awaited()
            latest = SharedTracker.get_issue(task_id="fixture", workdir=workdir)
            assert latest["auto_resume_status"] == "running"
            assert await _shared._process_async_issue_auto_resumes({"issues": [latest]}, workdir=workdir)
        else:
            assert await asyncio.wait_for(task, timeout=2)
        resume.assert_awaited_once()

    asyncio.run(verify())
    assert SharedTracker.get_issue(task_id="fixture", workdir=workdir)["auto_resume_status"] == "completed"


def test_symphony_list_uses_the_selected_tracker_for_timelines(symphony_workspace, monkeypatch):
    client, workspace, owner = symphony_workspace
    root = _shared.ServerState.get_workdir()
    scoped = str(workspace)

    def issue(workdir, task_id, title, event, updated_at, *, has_job=True):
        job_id = f"tcode-job-{task_id}"
        SharedTracker.upsert_issue({
            "id": task_id, "identifier": f"LOCAL-{task_id}", "title": title, "state": "In Progress",
            "updated_at": updated_at,
            "workspace": {**owner, **({"job_ref": {"job_id": job_id, "broker": "tcode-local"}} if has_job else {})},
        }, workdir)
        SharedTracker.append_event(task_id=task_id, kind=event, source="fixture", workdir=workdir)

    older, newer = "2026-01-01T00:00:00Z", "2026-02-01T00:00:00Z"
    issue(root, "shared", "root copy", "root-only", newer)
    issue(scoped, "shared", "scoped copy", "scoped-only", older)
    issue(scoped, "second", "scoped second", "second-event", older)
    issue(root, "legacy", "legacy task", "legacy-event", newer)
    issue(root, "deleted", "obsolete task", "obsolete-event", newer)
    issue(scoped, "deleted", "deleted scoped task", "removed-event", older)
    SharedTracker.delete_issue(task_id="deleted", workdir=scoped)
    issue(scoped, "no-job", "waiting for receipt", "queue-event", newer, has_job=False)

    read_events = Mock(wraps=SharedTracker.list_task_events_by_id)
    with patch.object(SharedTracker, "list_task_events_by_id", read_events):
        listed = client.get("/api/symphony/local-issues")
    assert listed.status_code == 200
    issues = {issue["id"]: issue for issue in listed.json()["issues"]}
    assert set(issues) == {"shared", "second", "legacy", "no-job"}
    assert listed.json()["total"] == 4
    assert issues["shared"]["title"] == "scoped copy"
    assert "scoped-only" in {event["kind"] for event in issues["shared"]["timeline"]}
    assert "root-only" not in {event["kind"] for event in issues["shared"]["timeline"]}
    assert "legacy-event" in {event["kind"] for event in issues["legacy"]["timeline"]}
    assert issues["no-job"]["timeline"] == []
    assert "tracker_workdir" not in issues["shared"]
    assert read_events.call_count == 2
    assert {call.args[1]: set(call.args[0]) for call in read_events.call_args_list} == {
        scoped: {"shared", "second"}, root: {"legacy"},
    }

    monkeypatch.setattr(job_artifacts_api, "auth_required", lambda: True)
    context = workdirs.WorkspaceContext(**owner)
    monkeypatch.setattr(job_artifacts_api, "_workspace_context_from_request", lambda request: context)
    monkeypatch.setattr(job_artifacts_api, "_load_job_workspace", AsyncMock(return_value=({}, {
        "job_id": "tcode-job-shared", "status": "running",
        "owner": {"tenant_id": context.tenant_id, "subject": context.user_id},
        "workspace_id": context.workspace_id,
    })))
    details = client.get("/api/jobs/tcode-job-shared/timeline")
    assert details.status_code == 200, details.text
    assert details.json()["timeline"] == issues["shared"]["timeline"]
    assert details.json()["lifecycle_status"] == issues["shared"]["workspace"]["lifecycle_status"]
