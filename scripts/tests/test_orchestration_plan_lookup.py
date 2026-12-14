import asyncio
import json
import multiprocessing
import os
from contextlib import closing
from unittest.mock import Mock

import pytest

from tcode_agent.atomic_storage import file_transaction
from tcode_agent.runtime.shared_tracker import SharedTracker
from tcode_agent.task.orchestration import OrchestrationManager
from tcode_agent.task.plan_schema import Plan, PlanStatus, PlanStep, StepCategory, StepStatus


def _plan(workdir, plan_id, *steps):
    OrchestrationManager.save_plan(Plan(
        plan_id=plan_id, goal="Recover linked steps", acceptance_criteria=["Read committed results"],
        steps=[PlanStep(name, name, StepCategory.IMPLEMENT) for name in steps],
    ), workdir)


def _seed(workdir, rows):
    with closing(SharedTracker._connect(workdir)) as conn, conn:
        conn.execute("BEGIN")
        conn.executemany(
            """
            INSERT INTO tracker_tasks (task_id, identifier, status, kind, workspace_json,
                metadata_json, job_ref_json, result_summary, created_at, updated_at, deleted_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?)
            """,
            [
                (task_id, f"LOCAL-{task_id}", fields.get("status", "completed"),
                 fields.get("kind", "symphony_local_issue"), json.dumps(fields.get("workspace", {})),
                 fields.get("raw_metadata") or json.dumps(fields.get("metadata", {})),
                 json.dumps(fields.get("receipt", {})), fields.get("summary", ""),
                 fields.get("created", "2025"), fields.get("deleted", ""))
                for task_id, fields in rows
            ],
        )


def test_plan_reconciliation_reads_recent_linked_tasks_after_v4_upgrade(tmp_path, monkeypatch):
    root = str(tmp_path)
    _plan(root, "plan-fixture", "first", "second")
    first = {"orchestration": {"plan_id": "plan-fixture", "step_id": "first"}}
    second = {"orchestration": {"plan_id": "\u3000plan-fixture\t", "step_id": "second"}}
    _seed(root, [
        *((f"history-{index}", {}) for index in range(5000)),
        ("recent-one", {"created": "2026", "metadata": first, "summary": "First result"}),
        ("recent-two", {
            "created": "2026", "kind": "legacy", "workspace": {**second, "artifacts": ["result.json"]},
            "raw_metadata": "damaged json",
        }),
        ("deleted", {"created": "2027", "metadata": first, "status": "failed", "deleted": "yes"}),
    ])
    with closing(SharedTracker._connect(root)) as conn:
        conn.executescript("DROP INDEX idx_tracker_task_plan; PRAGMA user_version = 4;")
    project = Mock(wraps=SharedTracker._task_row_to_task)
    monkeypatch.setattr(SharedTracker, "_task_row_to_task", project)

    saved = OrchestrationManager.reconcile_plan("plan-fixture", root)

    assert saved["plan"]["status"] == "completed"
    assert saved["plan"]["metadata"]["related_task_count"] == 2
    assert saved["plan"]["steps"][0]["notes"] == "First result"
    assert saved["plan"]["steps"][1]["artifact_refs"] == ["result.json"]
    assert [call.args[0]["task_id"] for call in project.call_args_list] == ["recent-one", "recent-two"]
    with closing(SharedTracker._connect(root)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 5


def test_result_reconciles_workspace_plan_when_metadata_link_is_empty(tmp_path):
    root = str(tmp_path)
    assert OrchestrationManager.load_plan("missing", root) is None
    assert not (tmp_path / ".tcode" / "orchestration").exists()
    _plan(root, "plan-fixture", "step")
    link = {"orchestration": {"plan_id": "plan-fixture", "step_id": "step"}}
    _seed(root, [
        ("fallback", {"status": "running", "workspace": link, "metadata": {"orchestration": {}}}),
        ("other-plan", {"workspace": link, "metadata": {"orchestration": {"plan_id": "another"}}}),
        ("metadata-wins", {"workspace": link, "metadata": {"orchestration": {"step_id": "other"}}}),
    ])
    assert [row["task_id"] for row in SharedTracker.tasks_for_plan("plan-fixture", root)] == ["fallback"]
    SharedTracker.record_result(
        task_id="fallback", status="completed", job_ref={"job_id": "remote"},
        workspace_patch={"transfer_state": "retry_wait"}, workdir=root,
    )
    running = OrchestrationManager.load_plan("plan-fixture", root)
    assert running.steps[0].status == StepStatus.IN_PROGRESS

    SharedTracker.record_result(
        task_id="fallback", status="completed", workspace_patch={"transfer_state": "ready"},
        workdir=root,
    )
    finished = OrchestrationManager.load_plan("plan-fixture", root)
    assert finished.steps[0].status == StepStatus.COMPLETED
    assert finished.status == PlanStatus.COMPLETED


def test_unchanged_callbacks_preserve_plan_file_and_audit_events(tmp_path):
    root = str(tmp_path)
    _plan(root, "plan-fixture", "step")
    link = {"orchestration": {"plan_id": "plan-fixture", "step_id": "step"}}
    _seed(root, [("task", {"metadata": link, "status": "running", "summary": "Initial"})])
    first = OrchestrationManager.reconcile_plan("plan-fixture", root)
    path = tmp_path / ".tcode" / "orchestration" / "plans" / "plan-fixture.json"
    before = path.stat()
    snapshot = path.read_bytes()

    for _ in range(3):
        SharedTracker.record_result(task_id="task", status="running", result_summary="Initial", workdir=root)
    assert len(SharedTracker.list_task_events("task", root)) == 3
    assert OrchestrationManager.reconcile_plan("plan-fixture", root) == first
    assert path.read_bytes() == snapshot
    assert (path.stat().st_ino, path.stat().st_mtime_ns) == (before.st_ino, before.st_mtime_ns)

    SharedTracker.record_result(task_id="task", status="running", result_summary="Updated notes", workdir=root)
    noted = json.loads(path.read_bytes())
    assert noted["plan"]["steps"][0]["notes"] == "Updated notes"
    assert noted["dag"] == first["dag"]
    assert len(noted["plan"]["audit_events"]) == len(first["plan"]["audit_events"]) + 1

    SharedTracker.record_result(
        task_id="task", status="running", workspace_patch={"artifacts": ["output.json"]}, workdir=root,
    )
    with_artifact = json.loads(path.read_bytes())
    assert with_artifact["plan"]["steps"][0]["artifact_refs"] == ["output.json"]
    assert with_artifact["progress"] == noted["progress"]
    assert len(with_artifact["plan"]["audit_events"]) == len(noted["plan"]["audit_events"]) + 1


def test_legacy_plan_prepares_derived_metadata_once(tmp_path):
    root = str(tmp_path)
    path = tmp_path / ".tcode" / "orchestration" / "plans" / "legacy.json"
    path.parent.mkdir(parents=True)
    plan = Plan(
        plan_id="legacy", goal="Read persisted task", status=PlanStatus.EXECUTING,
        acceptance_criteria=["Task result is visible"],
        steps=[PlanStep("step", "Read task result", status=StepStatus.IN_PROGRESS)],
    )
    path.write_text(json.dumps(plan.to_dict()), encoding="utf-8")

    prepared = OrchestrationManager.reconcile_plan("legacy", root)
    assert prepared["plan"]["metadata"]["related_task_count"] == 0
    assert prepared["plan"]["metadata"]["dag"] == prepared["dag"]
    assert prepared["plan"]["validation_errors"]
    assert [event["kind"] for event in prepared["plan"]["audit_events"]] == ["dag_reconciled"]
    inode = path.stat().st_ino

    assert OrchestrationManager.reconcile_plan("legacy", root) == prepared
    assert path.stat().st_ino == inode


def _register_parallel_step(workdir, suffix, ready):
    ready.wait(timeout=10)
    prepared = OrchestrationManager.prepare_mcp_task_plan(
        identifier=f"LOCAL-{suffix}", issue_id=suffix, title=f"Step {suffix}",
        server_name="fixture", tool_name="fixture", tool_args={},
        execution_channel="bridge", submit_input={}, workdir=workdir, plan_id="shared",
    )
    SharedTracker.upsert_issue({
        "id": suffix, "identifier": f"LOCAL-{suffix}", "metadata": prepared,
    }, workdir)
    OrchestrationManager.reconcile_plan("shared", workdir)


def test_concurrent_processes_keep_both_plan_steps(tmp_path):
    root = str(tmp_path)
    _plan(root, "shared", "baseline")
    SharedTracker.ensure_initialized(root)
    context = multiprocessing.get_context("spawn")
    ready = context.Barrier(3)
    processes = [
        context.Process(target=_register_parallel_step, args=(root, suffix, ready))
        for suffix in ("one", "two")
    ]
    try:
        for process in processes:
            process.start()
        ready.wait(timeout=10)
        for process in processes:
            process.join(timeout=10)
            assert process.exitcode == 0
    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join(timeout=5)

    plan = OrchestrationManager.load_plan("shared", root)
    assert {step.step_id for step in plan.steps} == {"baseline", "step-one", "step-two"}
    assert {
        event["payload"]["step_id"] for event in plan.audit_events
        if event["kind"] == "task_spec_registered"
    } == {"step-one", "step-two"}


def test_contended_result_callback_reconciles_after_releasing_plan_lock(tmp_path):
    root = str(tmp_path)
    _plan(root, "plan-fixture", "step")
    _seed(root, [("task", {
        "status": "running",
        "metadata": {"orchestration": {"plan_id": "plan-fixture", "step_id": "step"}},
    })])
    path = tmp_path / ".tcode" / "orchestration" / "plans" / "plan-fixture.json"

    async def report():
        with file_transaction(path):
            SharedTracker.record_result(
                task_id="task", status="running", result_summary="Earlier result", workdir=root,
            )
            result = SharedTracker.record_result(
                task_id="task", status="completed", result_summary="Committed result", workdir=root,
            )
            assert result["status"] == "completed"
            assert OrchestrationManager.load_plan("plan-fixture", root).steps[0].status == StepStatus.PENDING

    asyncio.run(report())
    plan = OrchestrationManager.load_plan("plan-fixture", root)
    assert plan.status == PlanStatus.COMPLETED
    assert plan.steps[0].notes == "Committed result"
    assert [event["kind"] for event in plan.audit_events] == ["dag_reconciled"]


def test_failed_plan_publication_preserves_previous_file(tmp_path, monkeypatch):
    root = str(tmp_path)
    _plan(root, "shared", "baseline")
    path = tmp_path / ".tcode" / "orchestration" / "plans" / "shared.json"
    before = path.read_bytes()
    plan = OrchestrationManager.load_plan("shared", root)
    plan.steps.append(PlanStep("new", "New step"))

    monkeypatch.setattr(os, "replace", Mock(side_effect=OSError("fixture publication failure")))
    with pytest.raises(OSError, match="fixture publication failure"):
        OrchestrationManager.save_plan(plan, root)
    assert path.read_bytes() == before
    assert not list(path.parent.glob(".*.tmp"))
