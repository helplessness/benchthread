import json
from contextlib import closing
from unittest.mock import Mock

from tcode_agent.atomic_storage import atomic_write_json
from tcode_agent.runtime import shared_tracker
from tcode_agent.runtime.shared_tracker import SharedTracker
from tcode_agent.server import _shared, job_workspace


def _issue(task_id, *, created_at, workdir="", workspace=None):
    path = str(workdir)
    return {
        "id": task_id,
        "identifier": task_id,
        "state": "In Progress",
        "created_at": created_at,
        "description": "submit_job.input: " + json.dumps({"workdir": path}),
        "workspace": workspace if workspace is not None else {},
    }


def test_tracker_upsert_reuses_parsed_description_for_tool_identity(tmp_path, monkeypatch):
    description = 'submit_job.input: {"target_server": "fixture", "target_tool": "echo"}'
    parse = Mock(wraps=shared_tracker.submit_input_from_description)
    monkeypatch.setattr(shared_tracker, "submit_input_from_description", parse)
    workdir = str(tmp_path)

    SharedTracker.upsert_issue({"id": "fixture", "description": description}, workdir)

    parse.assert_called_once_with(description)
    task = SharedTracker.get_task(task_id="fixture", workdir=workdir)
    assert (task["tool_server"], task["tool_name"]) == ("fixture", "echo")
    assert task["submit_input"] == {"target_server": "fixture", "target_tool": "echo"}


def test_issue_queries_read_only_fields_in_the_public_projection(tmp_path, monkeypatch):
    workdir = str(tmp_path)
    issue = _issue("fixture", created_at="2026-01-01T00:00:00Z", workdir=workdir, workspace={"job_id": "job"})
    issue.update({
        "fingerprint": "fixture-key", "labels": ["fixture"], "error_summary": "fixture error",
        "resume_data": {"session_id": "session"}, "metadata": {"auto_resume_status": "notified"},
    })
    SharedTracker.upsert_issue(issue, workdir)
    with closing(SharedTracker._connect(workdir)) as conn:
        row = dict(conn.execute("SELECT * FROM tracker_tasks WHERE task_id = 'fixture'").fetchone())
    expected = SharedTracker._task_row_to_issue(row)
    project = Mock(wraps=SharedTracker._task_row_to_issue)
    monkeypatch.setattr(SharedTracker, "_task_row_to_issue", project)

    assert SharedTracker.load_issue_store(workdir)["issues"] == [expected]
    assert SharedTracker.issues_by_identifiers(["fixture"], workdir) == [expected]
    assert SharedTracker.issues_with_fingerprint("fixture-key", workdir) == [expected]
    assert SharedTracker.related_job_issues(job_id="job", workdir=workdir) == [expected]
    assert SharedTracker.find_symphony_issue("fixture", workdir) == expected
    assert project.call_count == 5
    for call in project.call_args_list:
        assert {"submit_input_json", "tool_args_json", "claim_token"}.isdisjoint(call.args[0])
    assert SharedTracker.get_task(task_id="fixture", workdir=workdir)["submit_input"] == {"workdir": workdir}


def test_job_lookup_filters_in_sql_and_reconciles_only_the_matching_issue(tmp_path, monkeypatch):
    root = str(tmp_path)
    matched = tmp_path / "matched"
    unrelated = tmp_path / "unrelated"
    for job_dir in (matched, unrelated):
        job_dir.mkdir()
        atomic_write_json(job_dir / "mcp_result.json", {"summary": "fixture finished"})
    good_scope = {"tenant_id": "tenant", "user_id": "owner", "workspace_id": "workspace"}
    other_scope = {**good_scope, "user_id": "other"}
    issues = (
        [
            _issue(
                f"fixture-{index:03d}", created_at="2026-01-01T00:00:00Z",
                workspace={"job_id": f"other-{index}"},
            )
            for index in range(400)
        ] + [
            _issue(
                "matched", created_at="2026-02-01T00:00:00Z", workdir=matched,
                workspace={**good_scope, "job_ref": {"job_id": "target-job"}},
            ),
            _issue(
                "same-job-other-owner", created_at="2026-03-01T00:00:00Z", workdir=matched,
                workspace={**other_scope, "job_id": "target-job"},
            ),
            _issue(
                "same-dir-new-job", created_at="2026-04-01T00:00:00Z", workdir=matched,
                workspace={**good_scope, "job_id": "different-job"},
            ),
            _issue("unrelated", created_at="2026-01-01T00:00:00Z", workdir=unrelated),
        ]
    )
    SharedTracker.ensure_initialized(root)
    with closing(SharedTracker._connect(root)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        for issue in issues:
            SharedTracker._upsert_task(conn, issue, source="fixture", append_event=False)
        conn.commit()
    monkeypatch.setattr(job_workspace.ServerState, "get_workdir", lambda: root)
    monkeypatch.setattr(SharedTracker, "load_issue_store", Mock(side_effect=AssertionError("full-store read")))
    extract = Mock(wraps=_shared._extract_result_summary_from_job_artifacts)
    monkeypatch.setattr(_shared, "_extract_result_summary_from_job_artifacts", extract)

    related = job_workspace._find_related_symphony_issue({
        **good_scope, "job_id": "target-job", "workdir": str(matched),
    })
    assert related.workdir == root
    issue = related.issue
    assert issue["id"] == "matched"
    assert issue["state"] == "Done"
    extract.assert_called_once_with(matched)
    assert SharedTracker.get_issue(task_id="matched", workdir=root)["state"] == "Done"
    assert SharedTracker.get_issue(task_id="unrelated", workdir=root)["state"] == "In Progress"

    with closing(SharedTracker._connect(root)) as conn:
        for expression, index in (
            (shared_tracker._ISSUE_JOB_ID, "idx_tracker_issues_job"),
            (shared_tracker._ISSUE_WORKDIR, "idx_tracker_issues_workdir"),
        ):
            rows = conn.execute(
                f"EXPLAIN QUERY PLAN SELECT * FROM tracker_tasks "
                f"WHERE {shared_tracker._VISIBLE_ISSUE} AND ({expression}) = ?",
                ("target-job",),
            )
            assert any(index in row["detail"] for row in rows)


def test_legacy_description_and_control_file_lookup_survive_the_index_migration(tmp_path, monkeypatch):
    root = str(tmp_path)
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    manifest = legacy / "job_manifest.json"
    context = legacy / "job_context.json"
    atomic_write_json(manifest, {"workspace": {"job_id": "manifest-job"}})
    atomic_write_json(context, {"workspace": {"job_id": "file-only-job"}})
    SharedTracker.upsert_issue(
        _issue("legacy", created_at="2026-01-01T00:00:00Z", workdir=legacy), root,
    )
    SharedTracker.upsert_review({
        "id": "legacy-review", "identifier": "REVIEW-LEGACY", "task_id": "legacy",
        "status": "pending_review", "reason": "existing review",
    }, root)
    with closing(SharedTracker._connect(root)) as conn:
        conn.execute("PRAGMA user_version = 0")
        conn.execute("ALTER TABLE tracker_reviews DROP COLUMN resume_instruction")
        conn.execute("ALTER TABLE tracker_reviews DROP COLUMN execution_disposition")
        conn.execute("DROP INDEX idx_tracker_issues_job")
        conn.execute("DROP INDEX idx_tracker_issues_workdir")
        conn.execute("CREATE INDEX idx_tracker_tasks_jobref ON tracker_tasks(task_id)")
        conn.execute(
            "UPDATE tracker_tasks SET submit_input_json = '{}', workspace_json = 'old-invalid-json' "
            "WHERE task_id = 'legacy'"
        )
    monkeypatch.setattr(job_workspace.ServerState, "get_workdir", lambda: root)
    monkeypatch.setattr(SharedTracker, "load_issue_store", Mock(side_effect=AssertionError("full-store read")))
    read = Mock(wraps=job_workspace._read_json_file)
    monkeypatch.setattr(job_workspace, "_read_json_file", read)

    assert job_workspace._find_related_symphony_issue({"job_id": "file-only-job"}).issue["id"] == "legacy"
    assert [call.args[0] for call in read.call_args_list] == [manifest, context]
    assert job_workspace._find_related_symphony_issue({"workdir": str(legacy)}).issue["id"] == "legacy"
    atomic_write_json(context, {"workspace": {"job_id": "new-file-only-job"}})
    assert job_workspace._find_related_symphony_issue({"job_id": "file-only-job"}) is None
    assert job_workspace._find_related_symphony_issue({"job_id": "new-file-only-job"}).issue["id"] == "legacy"
    review = SharedTracker.get_review(review_id="legacy-review", workdir=root)
    assert review["reason"] == "existing review"
    assert review["resume_instruction"] == review["execution_disposition"] == ""
    with closing(SharedTracker._connect(root)) as conn:
        names = {row["name"] for row in conn.execute("PRAGMA index_list(tracker_tasks)")}
    assert "idx_tracker_tasks_jobref" not in names
    assert {"idx_tracker_issues_job", "idx_tracker_issues_workdir"} <= names


def test_result_reconciliation_does_not_overwrite_a_newer_tracker_cancellation(tmp_path, monkeypatch):
    root = str(tmp_path)
    atomic_write_json(tmp_path / "mcp_result.json", {"summary": "fixture finished"})
    SharedTracker.upsert_issue(_issue(
        "target", created_at="2026-01-01T00:00:00Z", workdir=tmp_path,
        workspace={"job_id": "target-job"},
    ), root)
    monkeypatch.setattr(job_workspace.ServerState, "get_workdir", lambda: root)
    reconcile = SharedTracker.reconcile_issue_result

    def cancel_first(**kwargs):
        SharedTracker.patch_task(task_id="target", status="cancelled", workdir=root)
        return reconcile(**kwargs)

    monkeypatch.setattr(SharedTracker, "reconcile_issue_result", cancel_first)
    issue = job_workspace._find_related_symphony_issue({"job_id": "target-job"}).issue
    assert issue["state"] == "Cancelled"
    assert not issue["result_summary"]
    assert SharedTracker.get_issue(task_id="target", workdir=root)["state"] == "Cancelled"
