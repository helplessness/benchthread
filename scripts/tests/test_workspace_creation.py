import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Event
from unittest.mock import patch

import pytest
from fastapi import HTTPException

from tcode_agent import workspace_lifecycle
from tcode_agent.runtime.shared_tracker import SharedTracker
from tcode_agent.server import _shared, workdirs
from tcode_agent.server.workdirs import create_user_workdir, list_user_workdirs


@pytest.fixture
def legacy_workspace_state(tmp_path, monkeypatch):
    path = tmp_path / "state.sqlite"
    monkeypatch.setenv("TCODE_WORKSPACE_STATE_DB", str(path))
    monkeypatch.setenv("TCODE_USER_WORKDIRS_ROOT", str(tmp_path / "users"))
    root = str(tmp_path)
    ctx = workdirs.WorkspaceContext("t", "u", "w")
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            PRAGMA journal_mode = WAL;
            PRAGMA user_version = 27;
            CREATE TABLE workspace_states (
                tenant_id TEXT NOT NULL, user_id TEXT NOT NULL, workspace_id TEXT NOT NULL,
                status TEXT NOT NULL, last_error TEXT NOT NULL DEFAULT '',
                delete_started_at REAL NOT NULL DEFAULT 0, deleted_at REAL NOT NULL DEFAULT 0,
                updated_at REAL NOT NULL,
                PRIMARY KEY (tenant_id, user_id, workspace_id)
            );
            INSERT INTO workspace_states (tenant_id, user_id, workspace_id, status, updated_at)
            VALUES ('t', 'u', 'w', 'active', 1);
            CREATE TABLE tcode_schema_versions (component TEXT PRIMARY KEY, version INTEGER NOT NULL);
            INSERT INTO tcode_schema_versions VALUES ('desktop_fixture', 9);
        """)
    return root, path, ctx


def test_overlapping_workspace_migrations_preserve_existing_state(legacy_workspace_state, monkeypatch):
    root, path, ctx = legacy_workspace_state
    started = Event()
    connect = workdirs.sqlite_connect

    def traced(*args, **kwargs):
        conn = connect(*args, **kwargs)
        conn.set_trace_callback(lambda sql: started.set() if sql.startswith("BEGIN IMMEDIATE") else None)
        return conn

    with closing(connect(path)) as first, ThreadPoolExecutor(1) as pool:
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


def test_workspace_schema_upgrade_rolls_back_and_warm_reads_skip_ddl(legacy_workspace_state, monkeypatch):
    root, path, ctx = legacy_workspace_state
    directory = workdirs.resolve_user_workdir_path(root, ctx.workspace_id, tenant_id=ctx.tenant_id, user_id=ctx.user_id)
    assert workspace_lifecycle.managed_workspace_generation_for_path(directory, server_workdir=root) == 1
    migrate = workdirs._migrate_workspace_states
    connect = workdirs.sqlite_connect
    connections = []
    statements = []

    def trace(*args, **kwargs):
        conn = connect(*args, **kwargs)
        connections.append(conn)
        conn.set_trace_callback(statements.append)
        return conn

    def interrupt(connection):
        migrate(connection)
        raise sqlite3.OperationalError("fixture migration failure")

    monkeypatch.setattr(workdirs, "sqlite_connect", trace)
    with monkeypatch.context() as patch:
        patch.setattr(workdirs, "_migrate_workspace_states", interrupt)
        with pytest.raises(sqlite3.OperationalError, match="fixture migration failure"):
            workdirs.workspace_state(root, ctx)

    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        connections[0].execute("SELECT 1")
    with closing(sqlite3.connect(path)) as db:
        assert "generation" not in {row[1] for row in db.execute("PRAGMA table_info(workspace_states)")}
        assert db.execute("SELECT * FROM tcode_schema_versions").fetchall() == [("desktop_fixture", 9)]

    assert workdirs.workspace_state(root, ctx)["generation"] == 1
    assert workdirs.set_workspace_state(root, ctx, "purging")["generation"] == 2
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 27
        assert db.execute("SELECT version FROM tcode_schema_versions WHERE component='desktop_fixture'").fetchone() == (9,)

    monkeypatch.setattr(workspace_lifecycle, "sqlite_connect", trace)
    statements.clear()
    for _ in range(3):
        assert workdirs.workspace_state(root, ctx)["generation"] == 2
        assert workspace_lifecycle.managed_workspace_generation_for_path(directory, server_workdir=root) == 2
    assert not any(sql.lstrip().startswith(("CREATE ", "ALTER ", "PRAGMA table_info")) for sql in statements)


def test_can_create_more_than_five_workspaces(tmp_path, monkeypatch):
    monkeypatch.setenv("TCODE_MAX_WORKSPACES_PER_USER", "1")
    root = str(tmp_path)
    for index in range(7):
        create_user_workdir(root, f"project-{index}")
    assert {row["name"] for row in list_user_workdirs(root)} >= {
        f"project-{index}" for index in range(7)
    }


@pytest.fixture
def creation_workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("TCODE_USER_WORKDIRS_ROOT", str(tmp_path / "workdirs"))
    monkeypatch.setenv("TCODE_WORKSPACE_STATE_DB", str(tmp_path / "workspace-state.sqlite"))
    root = str(tmp_path)
    owner = {"tenant_id": "tenant", "user_id": "owner"}
    context = workdirs.WorkspaceContext(**owner, workspace_id="example")
    target = workdirs.resolve_user_workdir_path(root, context.workspace_id, **owner)
    return root, owner, context, target


@pytest.mark.parametrize("purged", [False, True])
def test_conflicting_workspace_creation_preserves_the_winning_directory(creation_workspace, monkeypatch, purged):
    root, owner, context, target = creation_workspace
    if purged:
        workdirs.set_workspace_state(root, context, "purged")
        target.mkdir(parents=True)
        (target / "old.txt").write_text("residual file")
    mkdir = Path.mkdir

    def other_creator_first(path, *args, **kwargs):
        mkdir(path, *args, **kwargs)
        if path == target:
            (path / "winner.txt").write_text("other request")
            raise FileExistsError("other request created the directory first")

    monkeypatch.setattr(Path, "mkdir", other_creator_first)
    with pytest.raises(HTTPException) as conflict:
        create_user_workdir(root, context.workspace_id, **owner)

    assert conflict.value.status_code == 409
    assert (target / "winner.txt").read_text() == "other request"
    assert not (target / "old.txt").exists()
    if purged:
        backups = list(workdirs.workspace_storage_root(root).glob(".tcode-recreate/*/*/*/workspace/old.txt"))
        assert len(backups) == 1 and backups[0].read_text() == "residual file"
        assert workdirs.workspace_state(root, context)["status"] == "purged"


def test_failed_workspace_recreation_restores_residue_when_target_is_free(creation_workspace, monkeypatch):
    root, owner, context, target = creation_workspace
    old_state = workdirs.set_workspace_state(root, context, "purged")
    target.mkdir(parents=True)
    (target / "old.txt").write_text("residual file")

    def fail(*_args, **_kwargs):
        raise sqlite3.OperationalError("fixture state write failed")

    with monkeypatch.context() as patch:
        patch.setattr(workdirs, "set_workspace_state", fail)
        with pytest.raises(sqlite3.OperationalError, match="fixture state write failed"):
            create_user_workdir(root, context.workspace_id, **owner)
    assert (target / "old.txt").read_text() == "residual file"
    assert workdirs.workspace_state(root, context) == old_state

    created = create_user_workdir(root, context.workspace_id, **owner)
    assert created["path"] == str(target)
    assert not (target / "old.txt").exists()
    assert workdirs.workspace_state(root, context)["generation"] == old_state["generation"]


def test_workspace_creation_leaves_replaced_directory_alone(creation_workspace, monkeypatch):
    root, owner, context, target = creation_workspace

    def replace_during_copy(_root, directory):
        directory.rename(directory.with_name("moved"))
        directory.mkdir()
        (directory / "winner.txt").write_text("replacement")
        return ""

    monkeypatch.setattr(workdirs, "copy_template_to_workdir", replace_during_copy)
    with pytest.raises(HTTPException) as conflict:
        create_user_workdir(root, context.workspace_id, **owner)
    assert conflict.value.status_code == 409
    assert (target / "winner.txt").read_text() == "replacement"
    assert workdirs.workspace_state(root, context) is None


def test_purged_workspace_cannot_take_over_a_linked_directory(creation_workspace):
    root, owner, context, target = creation_workspace
    workdirs.set_workspace_state(root, context, "purged")
    active = target.with_name("active")
    active.mkdir(parents=True)
    (active / "keep.txt").write_text("another workspace")
    try:
        target.symlink_to(active, target_is_directory=True)
    except (NotImplementedError, OSError):
        pytest.skip("directory symlink is not available")

    with pytest.raises(HTTPException) as conflict:
        create_user_workdir(root, context.workspace_id, **owner)
    assert conflict.value.status_code == 403
    assert target.is_symlink()
    assert (active / "keep.txt").read_text() == "another workspace"


def test_workspace_navigation_and_tracker_discovery_read_owner_state_once(tmp_path, monkeypatch):
    root = str(tmp_path)
    owner = dict(tenant_id="tenant", user_id="owner")
    context = workdirs.WorkspaceContext(**owner, workspace_id="active")
    monkeypatch.setenv("TCODE_USER_WORKDIRS_ROOT", str(tmp_path / "users"))
    monkeypatch.setenv("TCODE_WORKSPACE_STATE_DB", str(tmp_path / "state.sqlite3"))
    monkeypatch.setenv("TCODE_WORKDIR", root)
    monkeypatch.setenv("TCODE_SHARED_TRACKER_DB_PATH", str(tmp_path / "trackers" / "root.sqlite"))
    monkeypatch.setattr(_shared.ServerState, "get_workdir", lambda: root)

    names = ("active", "legacy", "deleting", "purge-failed", "hidden-without-directory")
    paths = {name: workdirs.resolve_user_workdir_path(root, name, **owner) for name in names}
    for name in names[:-1]:
        paths[name].mkdir(parents=True)
    for index in range(61):
        (paths["active"].parent / f"empty-{index:02}").mkdir()
    workdirs.set_workspace_state(root, context, "active", display_name="我的项目")
    for name, status in (("deleting", "deleting"), ("purge-failed", "purge_failed"),
                         ("hidden-without-directory", "deleted")):
        workdirs.set_workspace_state(root, workdirs.WorkspaceContext(**owner, workspace_id=name), status)
    foreign = workdirs.resolve_user_workdir_path(root, "deleting", tenant_id=owner["tenant_id"], user_id="other")
    foreign.mkdir(parents=True)
    workdirs.set_workspace_state(root, workdirs.WorkspaceContext(owner["tenant_id"], "other", "deleting"), "deleting")
    for workspace in (*paths.values(), foreign, root):
        db = SharedTracker.db_path(str(workspace))
        db.parent.mkdir(parents=True, exist_ok=True)
        db.touch()

    with patch.object(workdirs, "_workspace_state_connection", wraps=workdirs._workspace_state_connection) as connections:
        visible = list_user_workdirs(root, **owner)
        navigation_opens = connections.call_count
        connections.reset_mock()
        tracker_roots = _shared._owner_local_issue_store_workdirs(context)
        tracker_opens = connections.call_count

    assert [row["name"] for row in visible] == ["active", *(f"empty-{index:02}" for index in range(61)), "legacy"]
    assert visible[0]["display_name"] == "我的项目"
    assert visible[-1]["display_name"] == "legacy"
    assert tracker_roots == [
        str(paths[name]) for name in ("active", "legacy", "hidden-without-directory", "purge-failed", "deleting")
    ] + [root]
    assert not paths["hidden-without-directory"].exists()
    assert (navigation_opens, tracker_opens) == (1, 1)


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
