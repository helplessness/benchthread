from tcode_agent.server.workdirs import create_user_workdir, list_user_workdirs
import pytest
from fastapi import HTTPException
from tcode_agent.server import workdirs


def test_overlapping_workspace_migrations_preserve_existing_state(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import closing
    from threading import Event

    monkeypatch.setenv("TCODE_WORKSPACE_STATE_DB", str(tmp_path / "state.sqlite"))
    root = str(tmp_path)
    ctx = workdirs.WorkspaceContext("t", "u", "w")
    workdirs.set_workspace_state(root, ctx, "active")
    started = Event()
    connect = workdirs.sqlite_connect
    def traced(*args, **kwargs):
        conn = connect(*args, **kwargs)
        conn.set_trace_callback(lambda sql: started.set() if (
            sql.startswith("BEGIN IMMEDIATE") or "ADD COLUMN display_name" in sql
        ) else None)
        return conn

    with closing(connect(workdirs.workspace_state_db_path(root))) as first, ThreadPoolExecutor(1) as pool:
        first.execute("ALTER TABLE workspace_states DROP COLUMN display_name")
        first.execute("BEGIN IMMEDIATE")
        first.execute("ALTER TABLE workspace_states ADD COLUMN display_name TEXT NOT NULL DEFAULT ''")
        first.execute("UPDATE workspace_states SET display_name='我的项目'")
        monkeypatch.setattr(workdirs, "sqlite_connect", traced)
        second = pool.submit(workdirs.workspace_state, root, ctx)
        try:
            assert started.wait(3)
        finally:
            first.commit()
        assert second.result(timeout=3)["display_name"] == "我的项目"


def test_can_create_more_than_five_workspaces(tmp_path, monkeypatch):
    monkeypatch.setenv("TCODE_MAX_WORKSPACES_PER_USER", "1")
    root = str(tmp_path)
    for index in range(7):
        create_user_workdir(root, f"project-{index}")
    assert {row["name"] for row in list_user_workdirs(root)} >= {
        f"project-{index}" for index in range(7)
    }


def test_chinese_workspace_name_survives_selection_and_restore(tmp_path, monkeypatch):
    root = str(tmp_path)
    monkeypatch.setenv("TCODE_USER_WORKDIRS_ROOT", str(tmp_path / "users"))
    monkeypatch.setenv("TCODE_WORKSPACE_STATE_DB", str(tmp_path / "state.sqlite3"))
    label = "红景天苷调研-2026"
    owner = dict(tenant_id="tenant", user_id="owner")
    created = create_user_workdir(root, label, **owner)
    wid = created["workspace_id"]
    assert wid.isascii() and created["display_name"] == label
    assert create_user_workdir(root, "酶学调研-2026", **owner)["workspace_id"] != wid
    assert create_user_workdir(root, "2026", **owner)["workspace_id"] == "2026"
    with pytest.raises(HTTPException) as duplicate:
        create_user_workdir(root, label, **owner)
    assert duplicate.value.status_code == 409
    with pytest.raises(HTTPException):
        create_user_workdir(root, "../红景天苷", **owner)
    ctx = workdirs.WorkspaceContext(**owner, workspace_id=wid)
    path = workdirs.resolve_user_workdir_path(root, wid, **owner)
    assert path.is_dir() and path.name == wid
    workdirs.set_workspace_state(root, ctx, "deleted")
    assert workdirs.list_workspace_states(root, statuses={"deleted"}, **owner)[0]["display_name"] == label
    workdirs.set_workspace_state(root, ctx, "active")
    assert {w["name"]:w["display_name"] for w in list_user_workdirs(root, **owner)}[wid] == label
