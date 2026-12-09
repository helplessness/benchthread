import asyncio
import json
import sqlite3
from contextlib import closing
from threading import get_ident
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from scripts import shared_tracker_symphony_sidecar as symphony
from tcode_agent.runtime.shared_tracker import SharedTracker
from tcode_agent.runtime.symphony_projection import write_issue_projection
from tcode_agent.server import tracker_api


@pytest.mark.parametrize("action", ["create", "cancel"])
def test_tracker_write_lock_does_not_block_other_requests(tmp_path, monkeypatch, action):
    root = str(tmp_path)
    monkeypatch.setenv("TCODE_ENTERPRISE_MODE", "1")
    monkeypatch.setenv("TCODE_TRACKER_API_TOKEN", "tracker-fixture-token")
    monkeypatch.setenv("TCODE_USER_WORKDIRS_ROOT", str(tmp_path / "workdirs"))
    monkeypatch.delenv("TCODE_SHARED_TRACKER_DB_PATH", raising=False)
    monkeypatch.setattr(tracker_api.ServerState, "get_workdir", lambda: root)
    workdir = str(tracker_api.workdir_utils.resolve_user_workdir_path(
        root, "fixture", tenant_id="tenant", user_id="owner",
    ))
    path = SharedTracker.ensure_initialized(workdir)
    headers = {
        "X-Tracker-Token": "tracker-fixture-token", "X-TCode-Tenant-ID": "tenant",
        "X-TCode-User-ID": "owner", "X-TCode-Workspace-ID": "fixture",
    }
    task = {"id": "task", "identifier": "LOCAL-LOCKED", "state": "Todo", "session_id": "session"}
    payload = {"task": task}
    if action == "cancel":
        SharedTracker.upsert_issue({**task, "workspace": {"workspace_generation": 1}}, workdir)
        claim = SharedTracker.claim_next(
            worker_id="fixture-worker", channel="symphony", lease_seconds=60, allowed_servers=[], workdir=workdir,
        )
        assert claim is not None
        payload = {"claim_token": claim["claim_token"]}
    cancel_session = AsyncMock()
    monkeypatch.setattr(tracker_api, "cancel_team_background_tasks", AsyncMock())
    monkeypatch.setattr(tracker_api.ServerState, "cancel_session", cancel_session)
    write_name = "upsert_issue" if action == "create" else "cancel_task"
    write = getattr(SharedTracker, write_name)
    route = "/api/tracker/tasks" if action == "create" else "/api/tracker/tasks/task/cancel"
    app = FastAPI()
    app.include_router(tracker_api.router)

    @app.get("/probe")
    async def probe():
        return {"ok": True}

    async def verify():
        loop = asyncio.get_running_loop()
        loop_thread = get_ident()
        entered = asyncio.Event()

        def write_in_thread(*args, **kwargs):
            loop.call_soon_threadsafe(entered.set)
            assert get_ident() != loop_thread
            return write(*args, **kwargs)

        monkeypatch.setattr(SharedTracker, write_name, write_in_thread)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture.test") as client:
            assert (await client.post(route, json=payload)).status_code == 401
            with closing(sqlite3.connect(path)) as blocker:
                blocker.execute("BEGIN IMMEDIATE")
                request = asyncio.create_task(client.post(route, json=payload, headers=headers))
                try:
                    await asyncio.wait_for(entered.wait(), timeout=2)
                    assert not request.done()
                    assert (await asyncio.wait_for(client.get("/probe"), timeout=2)).json() == {"ok": True}
                    cancel_session.assert_not_awaited()
                finally:
                    blocker.rollback()
            response = await asyncio.wait_for(request, timeout=2)
            assert response.status_code == 200, response.text
            assert response.json()["task"]["status"] == ("queued" if action == "create" else "cancelled")
            foreign = {**headers, "X-TCode-Workspace-ID": "foreign"}
            assert (await client.get("/api/tracker/tasks/task", headers=foreign)).status_code == 404

    asyncio.run(verify())
    if action == "cancel":
        cancel_session.assert_awaited_once_with("session")


def test_tracker_heartbeat_renews_lease_without_republishing_unchanged_issues(tmp_path, monkeypatch):
    root = str(tmp_path)
    SharedTracker.upsert_issue({
        "id": "fixture",
        "identifier": "FIX-1",
        "state": "Todo",
        "execution_channel": "symphony",
        "workspace": {"workspace_generation": 1, "progress": 0},
    }, root)
    claim = SharedTracker.claim_next(
        worker_id="worker", channel="symphony", lease_seconds=30, allowed_servers=[], workdir=root,
    )
    assert claim is not None
    path = SharedTracker._projection_paths(root)["issues"]
    publish = Mock(wraps=SharedTracker._materialize_issue_store_conn)
    monkeypatch.setattr(SharedTracker, "_materialize_issue_store_conn", publish)
    monkeypatch.setattr(tracker_api, "_require_tracker_api_auth", lambda request: None)
    monkeypatch.setattr(tracker_api, "_tracker_request_scope", lambda request: (None, root))
    monkeypatch.setattr(tracker_api.workdir_utils, "workspace_generation", lambda *args: 1)
    app = FastAPI()
    app.include_router(tracker_api.router)
    endpoint = "/api/tracker/tasks/fixture/heartbeat"
    payload = {"worker_id": "worker", "claim_token": claim["claim_token"], "status": "running"}
    with TestClient(app) as client:
        started = client.post(endpoint, json=payload)
        assert started.status_code == 200
        assert started.json()["task"]["status"] == "running"
        publish.assert_called_once()
        projection = path.read_bytes()
        publish.reset_mock()

        renewed = client.post(endpoint, json={
            **payload, "lease_seconds": 120, "workspace_patch": {"progress": 0},
        })
        assert renewed.status_code == 200
        task = renewed.json()["task"]
        assert task == SharedTracker.get_task(task_id="fixture", workdir=root)
        assert task["claim_expires_at"] > started.json()["task"]["claim_expires_at"]
        assert task["claim_heartbeat_at"] > started.json()["task"]["claim_heartbeat_at"]
        assert path.read_bytes() == projection
        publish.assert_not_called()

        rejected = client.post(endpoint, json={**payload, "claim_token": "wrong"})
        assert rejected.status_code == 400
        publish.assert_not_called()
        updated = client.post(endpoint, json={
            **payload, "workspace_patch": {"progress": 10}, "result_summary": "已更新",
        })
        assert updated.status_code == 200
        publish.assert_called_once()
        issue = json.loads(path.read_bytes())["issues"][0]
        assert issue["workspace"]["progress"] == 10
        assert issue["result_summary"] == "已更新"

    with closing(SharedTracker._connect(root)) as conn:
        plan = conn.execute(
            "EXPLAIN QUERY PLAN SELECT * FROM tracker_tasks "
            "WHERE deleted_at = '' AND kind = ? ORDER BY created_at ASC",
            ("symphony_local_issue",),
        ).fetchall()
        details = [row["detail"] for row in plan]
        assert any("idx_tracker_tasks_kind_active_created" in detail for detail in details)
        assert all("TEMP B-TREE" not in detail for detail in details)


def test_projection_is_published_atomically_and_sidecar_retains_other_tasks(tmp_path, monkeypatch):
    path = tmp_path / "inbox.json"
    monkeypatch.setenv("SYMPHONY_MEMORY_ISSUES_FILE", str(path))
    write_issue_projection(path, iter([{"id": "unrelated", "title": "旧任务"}]))
    previous = path.read_bytes()

    def interrupted_rows():
        yield {"id": "partial"}
        raise RuntimeError("interrupted before publish")

    with pytest.raises(RuntimeError, match="interrupted before publish"):
        write_issue_projection(path, interrupted_rows())
    assert path.read_bytes() == previous
    assert not list(tmp_path.glob("*.tmp"))

    task = {"task_id": "fixture", "status": "claimed", "workspace": {"workspace_generation": 2}}
    symphony._materialize_issue(task, state_override="Todo")
    inbox = json.loads(path.read_bytes())
    assert inbox["_projection"]["authoritative"] is False
    first, claimed = inbox["issues"]
    assert first == {"id": "unrelated", "title": "旧任务"}
    assert claimed["state"] == "Todo"
    assert claimed["tracker_status"] == "claimed"
    assert claimed["_tracker_projection"]["workspace_generation"] == 2

    symphony._materialize_issue({**task, "status": "cancelled"})
    first_after, cancelled = json.loads(path.read_bytes())["issues"]
    assert first_after == first
    assert cancelled["id"] == claimed["id"]
    assert cancelled["state"] == "Cancelled"


def test_shared_projection_keeps_sidecar_handoffs_until_the_adapter_reports(tmp_path, monkeypatch):
    root = str(tmp_path)
    path = SharedTracker._projection_paths(root)["issues"]
    monkeypatch.setenv("SYMPHONY_MEMORY_ISSUES_FILE", str(path))
    local = {"tenant_id": "tenant", "user_id": "user", "workspace_id": "local", "workspace_generation": 1}
    foreign = {**local, "workspace_id": "another"}
    SharedTracker.upsert_issue({
        "id": "local", "identifier": "LOCAL-1", "state": "Todo",
        "execution_channel": "symphony", "workspace": local,
    }, root)
    claimed = SharedTracker.claim_next(
        worker_id="sidecar", channel="symphony", lease_seconds=30, allowed_servers=[], workdir=root,
    )
    assert claimed is not None
    symphony._materialize_issue(claimed, state_override="Todo")
    symphony._materialize_issue({
        "id": "foreign", "identifier": "OTHER-1", "status": "claimed", "workspace": foreign,
    }, state_override="Todo")
    # Exercise an existing inbox from before the streaming layout was added.
    path.write_text(json.dumps(json.loads(path.read_bytes()), indent=2), encoding="utf-8")

    def issues_by_id():
        return {issue["id"]: issue for issue in json.loads(path.read_bytes())["issues"]}

    SharedTracker.upsert_issue({"id": "new", "identifier": "NEW-1", "state": "Todo"}, root)
    issues = issues_by_id()
    assert set(issues) == {"local", "foreign", "new"}
    assert issues["local"]["state"] == issues["foreign"]["state"] == "Todo"

    SharedTracker.heartbeat(
        task_id="local", claim_token=claimed["claim_token"], worker_id="sidecar", status="running",
        lease_seconds=30, workspace_patch={"progress": 42}, workdir=root,
    )
    issues = issues_by_id()
    assert issues["local"]["state"] == "Todo"
    assert issues["local"]["workspace"]["progress"] == 42
    assert issues["local"]["tracker_status"] == "running"

    SharedTracker.record_result(
        task_id="local", status="running", source="symphony_adapter", workdir=root,
        metadata_patch={"execution_started_at": "2026-02-01T00:00:00Z"},
    )
    issues = issues_by_id()
    assert issues["local"]["state"] == "In Progress"
    assert "_tracker_projection" not in issues["local"]
    assert issues["foreign"]["state"] == "Todo"

    SharedTracker.record_result(task_id="local", status="completed", result_summary="done", workdir=root)
    assert issues_by_id()["local"]["state"] == "Done"
