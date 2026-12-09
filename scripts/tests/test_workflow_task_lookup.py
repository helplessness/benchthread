import json
from contextlib import closing
from unittest.mock import Mock

from tcode_agent.runtime.shared_tracker import SharedTracker
from tcode_agent.server.workflow_runtime import workflow_async_ref_status, workflow_async_ref_task


def _seed(workdir, records):
    with closing(SharedTracker._connect(workdir)) as conn, conn:
        conn.execute("BEGIN")
        conn.executemany(
            """
            INSERT INTO tracker_tasks (task_id, identifier, workspace_json, job_ref_json,
                created_at, updated_at, status, kind, deleted_at)
            VALUES (?, ?, ?, ?, ?, '', ?, ?, ?)
            """,
            [
                (task_id, f"LOCAL-{task_id}",
                 json.dumps(fields.get("workspace", {})), json.dumps(fields.get("receipt", {})),
                 sort_key, fields.get("status", "completed"),
                 fields.get("kind", "symphony_local_issue"), fields.get("deleted", ""))
                for task_id, sort_key, fields in records
            ],
        )


def test_remote_reference_finds_recent_task_after_v3_upgrade(tmp_path, monkeypatch):
    workdir = str(tmp_path)
    _seed(workdir, [
        *((f"history-{i}", "2025", {}) for i in range(250)),
        ("old", "2025", {"workspace": {"job_id": "wanted"}}),
        ("recent", "2026", {
            "workspace": {"job_id": "different"},
            "receipt": {"job_id": "\u3000wanted\t"},
        }),
        ("deleted", "2027", {"receipt": {"job_id": "wanted"}, "deleted": "yes"}),
        ("other", "2027", {"workspace": {"job_ref": {"job_id": "wanted"}}}),
    ])
    with closing(SharedTracker._connect(workdir)) as conn:
        conn.executescript("""
            DROP INDEX idx_tracker_task_workspace_job;
            DROP INDEX idx_tracker_task_receipt_job;
            PRAGMA user_version = 3;
        """)
    project = Mock(wraps=SharedTracker._task_row_to_task)
    monkeypatch.setattr(SharedTracker, "_task_row_to_task", project)

    status, details = workflow_async_ref_status({"job_id": "wanted"}, workdir=workdir, deps=None)
    assert status == "collecting"
    assert details["task"]["task_id"] == "recent"
    assert [call.args[0]["task_id"] for call in project.call_args_list] == ["recent"]
    with closing(SharedTracker._connect(workdir)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] >= 4


def test_job_id_checks_scoped_hint_and_root_in_order_after_tracker_identity(tmp_path, monkeypatch):
    root = str(tmp_path)
    scoped = str(tmp_path / "scoped")
    hinted = str(tmp_path / "hinted")
    monkeypatch.setenv("TCODE_WORKDIR", root)
    monkeypatch.delenv("TCODE_SHARED_TRACKER_DB_PATH", raising=False)
    _seed(root, [
        ("root", "2026", {"receipt": {"job_id": "shared"}}),
        ("root-only", "2026", {"receipt": {"job_id": "other"}}),
        ("identity", "2026", {}),
    ])
    _seed(scoped, [("scoped", "2025", {"workspace": {"job_id": "shared"}, "kind": "legacy"})])
    _seed(hinted, [
        ("hinted", "2026", {"receipt": {"job_id": "shared"}}),
        ("hinted-only", "2026", {"receipt": {"job_id": "hint-only"}}),
    ])
    ref = {"metadata": {"issue_store": str(SharedTracker.db_path(hinted))}}
    cases = [
        ({"job_id": "shared"}, "scoped"),
        ({"job_id": "hint-only"}, "hinted-only"),
        ({"job_id": "other"}, "root-only"),
        ({"job_id": "shared", "issue_identifier": "LOCAL-identity"}, "identity"),
    ]
    for fields, expected in cases:
        assert workflow_async_ref_task({**ref, **fields}, scoped)["task_id"] == expected


def test_legacy_scalar_job_ids_and_latest_matching_tie(tmp_path):
    workdir = str(tmp_path)
    _seed(workdir, [
        ("integer", "2026", {"workspace": {"job_id": 123}}),
        ("large", "2026", {"receipt": {"job_id": 9876543212345678987654321}}),
        ("float", "2026", {"receipt": {"job_id": 1e18}}),
        ("yes", "2026", {"receipt": {"job_id": True}}),
        ("false", "2026", {"workspace": {"job_id": False}}),
        ("tie-a", "2026", {"receipt": {"job_id": "tied"}}),
        ("tie-b", "2026", {"workspace": {"job_id": "tied"}}),
    ])
    for job_id, expected in [
        ("123", "integer"), ("9876543212345678987654321", "large"),
        ("1e+18", "float"), ("True", "yes"), ("tied", "tie-b"),
    ]:
        assert SharedTracker.find_task_by_job_id(job_id, workdir)["task_id"] == expected
    assert SharedTracker.find_task_by_job_id("False", workdir) is None
