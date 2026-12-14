import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest

from tcode_agent.runtime import task_runtime_db
from tcode_agent.runtime.shared_tracker import SharedTracker
from tcode_agent.runtime.task_runtime import TaskRuntimeStore


def test_linked_transition_keeps_other_records(tmp_path):
    workdir = str(tmp_path)
    for runtime_id, session_id, status in (
        ("primary", "session", "waiting_external"),
        ("secondary", "session", "running"),
        ("other-session", "other", "running"),
        ("cancelled", "session", "cancelled"),
    ):
        TaskRuntimeStore.record_event(
            runtime_id=runtime_id, runtime_kind="mcp_job", status=status, session_id=session_id,
            metadata={"external_refs": {"job_id": "remote"}}, workdir=workdir,
        )

    result = TaskRuntimeStore.transition_linked_open(
        "remote", status="completed", session_id="session", workdir=workdir,
    )
    assert [item["runtime_id"] for item in result] == ["primary", "secondary"]
    assert [item["event_count"] for item in result] == [2, 2]
    assert TaskRuntimeStore.get("other-session", workdir=workdir)["status"] == "running"
    assert TaskRuntimeStore.get("cancelled", workdir=workdir)["status"] == "cancelled"
    events = TaskRuntimeStore.events(workdir=workdir)[-2:]
    assert [item["previous_status"] for item in events] == ["waiting_external", "running"]
    assert [item["event_id"] for item in events] == [item["last_event_id"] for item in result]
    result[0]["metadata"]["external_refs"]["job_id"] = "changed outside store"
    assert TaskRuntimeStore.get("primary", workdir=workdir)["metadata"]["external_refs"]["job_id"] == "remote"
    assert not TaskRuntimeStore.transition_linked_open(
        "remote", status="completed", session_id="session", workdir=workdir,
    )


def test_recovered_registration_does_not_replace_an_existing_runtime(tmp_path):
    args = {"runtime_id": "task", "runtime_kind": "mcp_job", "workdir": str(tmp_path)}
    initial = TaskRuntimeStore.record_event(**args, status="queued", only_if_missing=True)
    assert initial["event_count"] == 1
    finished = TaskRuntimeStore.record_event(**args, status="completed", session_id="current")

    late_registration = TaskRuntimeStore.record_event(
        **args, status="queued", session_id="old", only_if_missing=True,
    )

    assert late_registration == finished
    assert TaskRuntimeStore.get("task", workdir=str(tmp_path)) == finished
    assert [event["status"] for event in TaskRuntimeStore.events(workdir=str(tmp_path))] == ["queued", "completed"]


def test_linked_terminal_updates_cannot_both_modify_the_same_open_record(tmp_path):
    workdir = str(tmp_path)
    TaskRuntimeStore.record_event(
        runtime_id="task", runtime_kind="mcp_job", status="running",
        external_id="remote", workdir=workdir,
    )

    def transition(status):
        return TaskRuntimeStore.transition_linked_open("remote", status=status, workdir=workdir)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(transition, ("completed", "cancelled")))
    assert sorted(map(len, results)) == [0, 1]
    assert len(TaskRuntimeStore.events(workdir=workdir)) == 2


def test_failed_event_insert_rolls_back_record_and_aliases(tmp_path):
    workdir = str(tmp_path)
    assert TaskRuntimeStore.list(workdir=workdir) == []
    assert list(tmp_path.iterdir()) == []
    original = TaskRuntimeStore.record_event(
        runtime_id="task", runtime_kind="tool", status="running", workdir=workdir,
        external_id="original",
    )
    with closing(SharedTracker._connect(workdir)) as conn:
        conn.execute("""
            CREATE TRIGGER fail_append BEFORE INSERT ON task_runtime_events
            BEGIN SELECT RAISE(ABORT, 'fixture insert failed'); END;
        """)

    with pytest.raises(sqlite3.IntegrityError, match="fixture insert failed"):
        TaskRuntimeStore.record_event(
            runtime_id="task", runtime_kind="tool", status="completed", workdir=workdir,
            external_id="replacement",
        )
    assert TaskRuntimeStore.get("task", workdir=workdir) == original
    assert TaskRuntimeStore.find_by_reference("original", workdir=workdir) == [original]
    assert TaskRuntimeStore.find_by_reference("replacement", workdir=workdir) == []
    assert [event["status"] for event in TaskRuntimeStore.events(workdir=workdir)] == ["running"]


def test_legacy_import_and_shared_db_workspace_isolation(tmp_path, monkeypatch):
    db_path = tmp_path / "configured.sqlite"
    monkeypatch.setenv("TCODE_SHARED_TRACKER_DB_PATH", str(db_path))
    monkeypatch.delenv("TCODE_WORKDIR", raising=False)
    first = str(tmp_path / "workspace")
    second = str(tmp_path / "other-workspace")
    owner = {"tenant_id": "tenant", "user_id": "owner", "workspace_id": "ws"}
    task = SharedTracker.upsert_issue(
        {"id": "tracker-id", "identifier": "ISSUE-1", "workspace": owner}, first,
    )
    with closing(SharedTracker._connect(first)) as conn:
        conn.executescript("""
            DROP TABLE task_runtime_events;
            DROP TABLE task_runtime_references;
            DROP TABLE task_runtime_records;
            DROP TABLE task_runtime_imports;
            PRAGMA user_version = 1;
        """)
    legacy = tmp_path / "workspace" / ".tcode/runtime/task_runtime"
    legacy.mkdir(parents=True)
    index = legacy / "runtimes.json"
    index.write_text(json.dumps({"task": {
        "runtime_id": "task", "runtime_kind": "mcp_job", "external_id": "ISSUE-1",
        "status": "running", "event_count": 4, "metadata": {"owner": owner},
    }}), encoding="utf-8")
    log = legacy / "events.jsonl"
    lines = (
        '{"runtime_id":"task","event_id":"first","session_id":"legacy","created_at":9}\n'
        'malformed\n[]\n'
        '{"runtime_id":"orphan","event_id":"middle","session_id":"legacy","created_at":9}\n'
        '{"runtime_id":"task","event_id":"last","session_id":"legacy","created_at":1}\n'
    )
    log.write_text(lines, encoding="utf-8")

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: TaskRuntimeStore.get("task", workdir=first), range(2)))
    assert results[0] == results[1]
    assert results[0]["tracker_task_id"] == task["id"]
    assert results[0]["event_count"] == 4
    assert TaskRuntimeStore.get("orphan", workdir=first) is None
    assert [e["event_id"] for e in TaskRuntimeStore.events(workdir=first)] == ["first", "middle", "last"]
    summary = TaskRuntimeStore.summary_for_session("legacy", workdir=first, event_limit=2)
    assert [e["event_id"] for e in summary["recent_events"]] == ["first", "middle"]
    assert TaskRuntimeStore.get("task", workdir=second) is None

    new_record = TaskRuntimeStore.record_event(
        runtime_id="task", runtime_kind="mcp_job", status="completed", workdir=first,
    )
    assert new_record["event_count"] == 5
    assert [seq for seq, _ in TaskRuntimeStore.event_page("task", 0, 10, workdir=first)] == [1, 2, 5]
    assert log.read_text(encoding="utf-8") == lines
    assert json.loads(index.read_text(encoding="utf-8"))["task"]["status"] == "running"

    TaskRuntimeStore.record_event(
        runtime_id="task", runtime_kind="tool", status="running", workdir=second,
        metadata={**owner, "workspace_id": "other"},
    )
    SharedTracker.delete_workspace_data(**owner, workdir=first)
    assert TaskRuntimeStore.get("task", workdir=first) is None
    assert TaskRuntimeStore.event_page("task", 0, 10, workdir=first) == []
    assert TaskRuntimeStore.get("task", workdir=second)["status"] == "running"


def test_runtime_event_tail_keeps_filtering_and_order(tmp_path):
    workdir = str(tmp_path)
    for index, session in enumerate(("selected", "other", "selected", "selected")):
        TaskRuntimeStore.record_event(
            runtime_id=f"task-{index}", runtime_kind="tool", status="running",
            session_id=session, workdir=workdir,
        )

    tail = TaskRuntimeStore.events(workdir=workdir, session_id="selected", limit=2)
    assert [event["runtime_id"] for event in tail] == ["task-2", "task-3"]
    assert TaskRuntimeStore.events(workdir=workdir, limit=0) == []
    assert len(TaskRuntimeStore.events(workdir=workdir, limit=10**30)) == 4


def test_session_summary_only_decodes_visible_records_and_legacy_event_defaults(tmp_path, monkeypatch):
    workdir = str(tmp_path.resolve())
    rows = (
        ("done", "session", "tool", "completed", 7),
        ("active", "session", "agent_tool", "running", 6),
        ("later-review", "session", "tool", "waiting_review", 5),
        ("old-tool", "session", "agent_tool", "running", 1),
        ("old-block", "session", "tool", "blocked", 2),
        ("old-async", "session", "mcp_job", "waiting_external", 1),
        ("other", "different-session", "tool", "completed", 10),
    )
    with task_runtime_db.connection(workdir, write=True) as (conn, scope_id):
        for key, session, kind, status, updated_at in rows:
            task_runtime_db.save_record(conn, scope_id, key, {
                "runtime_id": key, "session_id": session, "runtime_kind": kind,
                "status": status, "updated_at": updated_at, "title": key,
                "external_id": f"ref-{key}", "tool_name": f"tool-{key}",
            })
        for key, title_override in (("done", {"title": ""}), ("other", {})):
            task_runtime_db.append_event(conn, scope_id, key, 1, {
                "runtime_id": key, "session_id": "session", "created_at": 8, **title_override,
            })

    loads = json.loads
    decoded = []

    def track_loads(raw):
        record = loads(raw)
        decoded.append(record["runtime_id"])
        return record

    monkeypatch.setattr(json, "loads", track_loads)
    session_metadata = {"delivery_acceptance": {"state": "accepted", "decided_at": 3}}
    counts_only = TaskRuntimeStore.summary_for_session(
        "session", workdir=workdir, item_limit=0, event_limit=0, session_metadata=session_metadata,
    )
    assert not decoded
    assert counts_only["total"] == 6
    assert counts_only["counts"]["running"] == 2
    assert counts_only["active_total"] == 3
    assert counts_only["active_counts"]["running"] == 1
    assert counts_only["resolved_counts"] == {"blocked": 2}
    assert counts_only["updated_at"] == 7

    summary = TaskRuntimeStore.summary_for_session(
        "session", workdir=workdir, item_limit=1, event_limit=2, session_metadata=session_metadata,
    )
    assert [row["runtime_id"] for row in summary["items"]] == ["active"]
    assert [row["runtime_id"] for row in summary["resolved_items"]] == ["old-block"]
    assert summary["recent_events"] == [
        {"runtime_id": "done", "session_id": "session", "created_at": 8,
         "title": "", "external_id": "ref-done", "tool_name": "tool-done"},
        {"runtime_id": "other", "session_id": "session", "created_at": 8,
         "title": "", "external_id": "", "tool_name": ""},
    ]
    assert decoded == ["active", "old-block", "done", "other", "done"]


def test_runtime_event_metadata_leaves_truncated_items_unvisited(tmp_path):
    class LongList(list):
        def __iter__(self):
            for index, value in enumerate(super().__iter__()):
                assert index < 80
                yield value

    record = TaskRuntimeStore.record_event(
        runtime_id="task", runtime_kind="tool", status="running", workdir=str(tmp_path),
        metadata={"values": LongList(range(100))},
    )
    assert record["metadata"]["values"] == [*range(80), "...[20 more items]"]
