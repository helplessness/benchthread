import sqlite3
from contextlib import closing

import pytest

from tcode_agent import sqlite_runtime
from tcode_agent.runtime import shared_tracker
from tcode_agent.runtime.shared_tracker import SharedTracker
from tcode_agent.server import workdirs


def test_current_tracker_lookup_reuses_its_connection_without_schema_statements(tmp_path, monkeypatch):
    workdir = str(tmp_path)
    SharedTracker.upsert_issue({"id": "task", "identifier": "LOCAL-TASK", "state": "Done"}, workdir)
    connect = shared_tracker.sqlite_connect
    statements = []
    connections = []

    def trace_connection(*args, **kwargs):
        conn = connect(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        connections.append(conn)
        return conn

    monkeypatch.setattr(shared_tracker, "sqlite_connect", trace_connection)
    for _ in range(3):
        assert SharedTracker.get_task(task_id="task", workdir=workdir)["status"] == "completed"
    assert len(connections) == 3
    assert not any(sql.lstrip().upper().startswith(("CREATE ", "DROP ", "ALTER ")) for sql in statements)


def test_tracker_migration_failure_rolls_back_before_retry(tmp_path, monkeypatch):
    workdir = str(tmp_path)
    create_schema = SharedTracker._create_schema

    def interrupted_migration(cls, conn):
        create_schema(conn)
        raise sqlite3.OperationalError("fixture migration failure")

    with monkeypatch.context() as patch:
        patch.setattr(SharedTracker, "_create_schema", classmethod(interrupted_migration))
        with pytest.raises(sqlite3.OperationalError, match="fixture migration failure"):
            SharedTracker.ensure_initialized(workdir)

    path = SharedTracker.db_path(workdir)
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
        assert not conn.execute("SELECT name FROM sqlite_master WHERE name = 'tracker_tasks'").fetchall()

    assert SharedTracker.ensure_initialized(workdir) == path
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] > 0
        assert conn.execute("SELECT COUNT(*) FROM tracker_tasks").fetchone()[0] == 0


@pytest.mark.parametrize("table", ["task_runtime_events", "workspace_states"])
def test_store_retries_busy_wal_initialization(tmp_path, monkeypatch, table):
    monkeypatch.delenv("TCODE_SHARED_TRACKER_DB_PATH", raising=False)
    monkeypatch.delenv("TCODE_WORKSPACE_STATE_DB", raising=False)
    workdir = str(tmp_path)
    if table == "workspace_states":
        path = workdirs.workspace_state_db_path(workdir)
        store = workdirs
    else:
        path = SharedTracker.db_path(workdir)
        store = shared_tracker
    path.parent.mkdir()
    connect = store.sqlite_connect
    retry_delays = []

    def connect_without_busy_handler(*args, **kwargs):
        kwargs["timeout"] = 0
        return connect(*args, **kwargs)

    with closing(sqlite3.connect(path)) as holder:
        holder.execute("BEGIN IMMEDIATE")

        def finish_other_transaction(delay):
            retry_delays.append(delay)
            holder.rollback()

        monkeypatch.setattr(store, "sqlite_connect", connect_without_busy_handler)
        monkeypatch.setattr(sqlite_runtime, "sleep", finish_other_transaction)
        if table == "workspace_states":
            assert workdirs.workspace_state(workdir, workdirs.WorkspaceContext("t", "u", "w")) is None
        else:
            assert SharedTracker.ensure_initialized(workdir) == path

    assert len(retry_delays) == 1
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


def test_tracker_reads_schema_version_from_replacement_database(tmp_path):
    workdir = str(tmp_path)
    SharedTracker.upsert_issue({"id": "previous", "identifier": "LOCAL-PREVIOUS"}, workdir)
    path = SharedTracker.db_path(workdir)
    replacement = tmp_path / "replacement.sqlite"
    with closing(sqlite3.connect(replacement)) as conn:
        conn.execute("PRAGMA user_version = 0")
    replacement.replace(path)

    assert SharedTracker.get_task(task_id="previous", workdir=workdir) is None
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] > 0
        assert conn.execute("SELECT COUNT(*) FROM tracker_tasks").fetchone()[0] == 0
