import asyncio
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tcode_agent.server import workdirs, workspaces_api
from tcode_agent.skill.index import SkillVectorIndex
from tcode_agent.skill.trace import SkillRoutingTraceStore
from tcode_agent.workspace_lifecycle import ManagedWorkspaceUnavailableError


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    root = str(tmp_path)
    context = workdirs.WorkspaceContext("tenant", "owner", "workspace")
    monkeypatch.setenv("TCODE_WORKSPACE_STATE_DB", str(tmp_path / "state.sqlite"))
    monkeypatch.setenv("TCODE_USER_WORKDIRS_ROOT", str(tmp_path / "workdirs"))
    path = workdirs.resolve_user_workdir_path(
        root, context.workspace_id, tenant_id=context.tenant_id, user_id=context.user_id,
    )
    path.mkdir(parents=True)
    workdirs.set_workspace_state(root, context, "deleted", display_name="历史项目")
    monkeypatch.setattr(workspaces_api.ServerState, "get_workdir", lambda: root)
    monkeypatch.setattr(workspaces_api, "_workspace_context_from_request", lambda *_args, **_kwargs: context)
    monkeypatch.setattr(workspaces_api, "_WORKSPACE_PURGE_TASKS", {})
    monkeypatch.setattr(workspaces_api, "_WORKSPACE_PURGE_RESULTS", {})
    return root, context, path


def test_late_skill_cache_does_not_recreate_purged_workspace(workspace, monkeypatch):
    root, context, path = workspace
    monkeypatch.setenv("TCODE_WORKDIR", root)
    options = dict(workdir=str(path), config={"catalog": {"write_snapshot": True}, "trace": {"enabled": True}})
    cache = path / ".tcode/skill-routing/index.json"

    for status in ("deleted", "purging", "purged"):
        workdirs.set_workspace_state(root, context, status)
        if status == "purged":
            path.rmdir()
        assert SkillRoutingTraceStore.write_catalog_snapshot({}, **options) is None
        assert SkillRoutingTraceStore.append_route_trace({}, **options) is None
        with pytest.raises(ManagedWorkspaceUnavailableError):
            SkillVectorIndex._save_cache(cache, {})
        assert not cache.parent.exists()
    assert not path.exists()
    assert asyncio.run(workspaces_api.list_deleted_workdirs(None))["workdirs"] == []

    path.mkdir()
    (path / "report.md").write_text("retained")
    item, = asyncio.run(workspaces_api.list_deleted_workdirs(None))["workdirs"]
    assert item["residual_files"] is True
    workdirs.set_workspace_state(root, context, "active")
    assert SkillRoutingTraceStore.write_catalog_snapshot({}, **options)
    assert SkillRoutingTraceStore.append_route_trace({}, **options)


def test_skill_snapshot_cannot_recreate_root_lost_after_check(workspace, monkeypatch):
    root, context, path = workspace
    monkeypatch.setenv("TCODE_WORKDIR", root)
    workdirs.set_workspace_state(root, context, "active")
    mkdir = Path.mkdir

    def purge_before_mkdir(directory, *args, **kwargs):
        if directory == path / ".tcode" and path.exists():
            path.rmdir()
        return mkdir(directory, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", purge_before_mkdir)
    assert SkillRoutingTraceStore.write_catalog_snapshot(
        {}, workdir=str(path), config={"catalog": {"write_snapshot": True}},
    ) is None
    assert not path.exists()


def test_stale_cleanup_cannot_purge_new_recycle_bin_entry(workspace):
    root, context, path = workspace
    before = workdirs.workspace_state(root, context)
    app = FastAPI()
    app.include_router(workspaces_api.router)
    with TestClient(app) as client:
        response = client.post("/api/workdirs/workspace/purge", json={
            "confirm_workspace_id": "workspace", "expected_updated_at": before["updated_at"] - 1,
        })
    assert response.status_code == 409
    assert workdirs.workspace_state(root, context) == before
    assert path.is_dir()


def test_workspace_state_write_reads_generation_after_taking_write_lock(workspace, monkeypatch):
    root, context, _ = workspace
    entered = Event()
    connect = workdirs.sqlite_connect
    connections = []

    def trace(*args, **kwargs):
        db = connect(*args, **kwargs)
        connections.append(db)

        def statement(sql):
            if sql.lstrip().startswith(("BEGIN IMMEDIATE", "INSERT INTO workspace_states")):
                entered.set()

        db.set_trace_callback(statement)
        return db

    with closing(sqlite3.connect(workdirs.workspace_state_db_path(root))) as holder, ThreadPoolExecutor(1) as pool:
        holder.execute("BEGIN IMMEDIATE")
        holder.execute("UPDATE workspace_states SET status='purging', generation=2")
        monkeypatch.setattr(workdirs, "sqlite_connect", trace)
        restore = pool.submit(workdirs.set_workspace_state, root, context, "active")
        try:
            assert entered.wait(5)
        finally:
            holder.commit()
        state = restore.result(timeout=5)

    assert len(connections) == 1
    assert state["generation"] == 2
    assert state["status"] == "active"
    assert state["display_name"] == "历史项目"
    assert workdirs.workspace_state(root, context) == state


def test_restore_rejects_purge_started_while_sandbox_was_restoring(workspace, monkeypatch):
    root, context, path = workspace

    async def restore_workspace(**_owner):
        workdirs.set_workspace_state(root, context, "purging", purge_stage="fencing")

    app = FastAPI()
    app.include_router(workspaces_api.router)
    monkeypatch.setattr(workspaces_api, "sandbox_enabled", lambda: True)
    monkeypatch.setattr(workspaces_api, "get_sandbox_runtime", lambda: SimpleNamespace(restore_workspace=restore_workspace))
    quiesce = AsyncMock()
    monkeypatch.setattr(workspaces_api, "_quiesce_workspace_sessions", quiesce)
    with TestClient(app) as client:
        assert client.post("/api/workdirs/workspace/restore").status_code == 409
        assert client.delete("/api/workdirs/workspace").status_code == 409

    state = workdirs.workspace_state(root, context)
    assert (state["status"], state["generation"], state["purge_stage"]) == ("purging", 2, "fencing")
    assert path.is_dir()
    quiesce.assert_not_awaited()


def test_purge_request_does_not_schedule_after_a_concurrent_restore(workspace, monkeypatch):
    root, context, path = workspace
    publish = workdirs.set_workspace_state

    def restore_before_purge(*args, **kwargs):
        publish(root, context, "active")
        return publish(*args, **kwargs)

    app = FastAPI()
    app.include_router(workspaces_api.router)
    monkeypatch.setattr(workdirs, "set_workspace_state", restore_before_purge)
    purge = AsyncMock()
    monkeypatch.setattr(workspaces_api, "_purge_workspace_data", purge)
    with TestClient(app) as client:
        response = client.post("/api/workdirs/workspace/purge", json={"confirm_workspace_id": "workspace"})

    assert response.status_code == 409
    assert workdirs.workspace_state(root, context)["status"] == "active"
    assert not workspaces_api._WORKSPACE_PURGE_TASKS
    assert path.is_dir()
    purge.assert_not_called()


def test_purge_worker_stops_when_a_checkpoint_is_superseded(workspace, monkeypatch):
    root, context, path = workspace
    workdirs.set_workspace_state(root, context, "purging")

    async def terminate(*_args, **_kwargs):
        workdirs.set_workspace_state(root, context, "purging", purge_stage="newer attempt")
        return {}

    quiesce = AsyncMock()
    monkeypatch.setattr(workspaces_api, "_terminate_workspace_tracker_jobs", terminate)
    monkeypatch.setattr(workspaces_api, "_quiesce_workspace_sessions", quiesce)

    async def resume():
        assert workspaces_api._resume_interrupted_workspace_purges() == 1
        return await workspaces_api._WORKSPACE_PURGE_TASKS[workspaces_api._workspace_owner_key(context)]

    result = asyncio.run(resume())

    assert result["workspace_state"]["purge_stage"] == "newer attempt"
    assert workdirs.workspace_state(root, context) == result["workspace_state"]
    assert path.is_dir()
    quiesce.assert_not_awaited()
