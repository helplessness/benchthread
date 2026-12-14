import asyncio
from contextlib import closing
from unittest.mock import AsyncMock, Mock

import pytest

from tcode_agent.mcp import _symphony
from tcode_agent.mcp.agent_integration import MCPTool
from tcode_agent.runtime import shared_tracker
from tcode_agent.runtime.shared_tracker import SharedTracker
from tcode_agent.runtime.task_runtime import TaskRuntimeStore, task_runtime_id_for_external_job
from tcode_agent.task.orchestration import OrchestrationManager
from tcode_agent.tools.base import ToolContext


@pytest.mark.parametrize("custom_inbox", [False, True])
def test_mcp_enqueue_dedupes_in_the_workspace_without_rewriting_history(tmp_path, monkeypatch, custom_inbox):
    owner = {"tenant_id": "tenant", "user_id": "user", "workspace_id": "workspace"}
    root = tmp_path / "workdirs" / "tenant" / "user" / "workspace"
    root.mkdir(parents=True)
    monkeypatch.setenv("TCODE_WORKDIR", str(tmp_path))
    monkeypatch.delenv("TCODE_SHARED_TRACKER_DB_PATH", raising=False)
    monkeypatch.setenv("TCODE_ASYNC_EXECUTION_MODE", "symphony")
    inbox = tmp_path / "executor" / "tmp" / "inbox.json"
    if custom_inbox:
        monkeypatch.setenv("SYMPHONY_MEMORY_ISSUES_FILE", str(inbox))
    else:
        monkeypatch.delenv("SYMPHONY_MEMORY_ISSUES_FILE", raising=False)
    refresh = AsyncMock(return_value=True)
    monkeypatch.setattr(_symphony, "_trigger_symphony_refresh", refresh)
    context = ToolContext("fixture-session", "msg", "test", None, extra={**owner, "workdir": str(root)})
    for suffix in ("a", "b"):
        SharedTracker.upsert_issue({
            "id": suffix, "identifier": f"LOCAL-UNRELATED-{suffix}", "state": "Todo",
            "workspace": owner, "fingerprint": "different-request",
        }, str(root))

    monkeypatch.setattr(SharedTracker, "load_issue_store", Mock(side_effect=AssertionError("bulk read")))

    async def submit():
        return await _symphony.enqueue_symphony_local_issue(
            server_name="echo-mcp", tool_name="echo_text", normalized_args={"text": "fixture"}, context=context,
        )

    first = asyncio.run(submit())
    second = asyncio.run(submit())
    assert first["status"] == "queued"
    assert second["status"] == "deduped"
    assert second["identifier"] == first["identifier"]
    assert first["issue_store"] == second["issue_store"] == str(SharedTracker.db_path(str(root)))
    refresh.assert_awaited_once()
    assert not inbox.exists()
    assert not SharedTracker.db_path(str(inbox.parent.parent)).exists()
    assert {task["task_id"] for task in SharedTracker.list_tasks(str(root))} == {"a", "b", first["id"]}
    runtime_id = task_runtime_id_for_external_job(first["identifier"])
    runtime = TaskRuntimeStore.get(runtime_id, workdir=str(root))
    assert runtime["tracker_task_id"] == first["id"]
    assert [event["phase"] for event in TaskRuntimeStore.events(runtime_id=runtime_id, workdir=str(root))] == [
        "queued", "deduped",
    ]

    SharedTracker.record_result(task_id=first["id"], status="completed", workdir=str(root))
    third = asyncio.run(submit())
    assert third["status"] == "queued"
    assert third["identifier"] != first["identifier"]
    assert SharedTracker.get_task(task_id=first["id"], workdir=str(root))["status"] == "completed"

    with closing(SharedTracker._connect(str(root))) as conn:
        for column, index in (
            (shared_tracker._ISSUE_IDENTIFIER, "idx_tracker_issues_identifier"),
            (shared_tracker._ISSUE_FINGERPRINT, "idx_tracker_issues_fingerprint"),
        ):
            plan = conn.execute(
                f"EXPLAIN QUERY PLAN SELECT * FROM tracker_tasks WHERE {shared_tracker._VISIBLE_ISSUE} AND {column} = ?",
                ("fixture",),
            )
            assert any(index in row["detail"] for row in plan)


@pytest.fixture
def planned_enqueue(tmp_path, monkeypatch):
    root = tmp_path / "workdirs" / "tenant" / "user" / "workspace"
    root.mkdir(parents=True)
    monkeypatch.setenv("TCODE_WORKDIR", str(tmp_path))
    monkeypatch.setenv("TCODE_ASYNC_EXECUTION_MODE", "symphony")
    monkeypatch.delenv("TCODE_SHARED_TRACKER_DB_PATH", raising=False)
    monkeypatch.setattr(_symphony, "_trigger_symphony_refresh", AsyncMock(return_value=True))
    context = ToolContext("fixture-session", "msg", "test", None, extra={
        "tenant_id": "tenant", "user_id": "user", "workspace_id": "workspace",
        "workdir": str(root), "orchestration_plan_id": "planned",
    })

    def enqueue(value):
        return asyncio.run(_symphony.enqueue_symphony_local_issue(
            server_name="echo-mcp", tool_name="echo_text", normalized_args={"text": value}, context=context,
        ))

    return root, enqueue


def test_enqueue_failure_creates_no_plan_and_preserves_existing_steps(planned_enqueue, monkeypatch):
    root, enqueue = planned_enqueue
    path = root / ".tcode/orchestration/plans/planned.json"

    def reject(value):
        with monkeypatch.context() as patch:
            patch.setattr(SharedTracker, "upsert_issue", Mock(side_effect=OSError("fixture rejected")))
            with pytest.raises(OSError, match="fixture rejected"):
                enqueue(value)

    reject("first failure")
    assert not path.parent.exists()
    assert SharedTracker.list_tasks(str(root)) == []
    assert enqueue("accepted")["status"] == "queued"
    before = path.read_bytes()
    reject("second failure")
    assert path.read_bytes() == before
    assert len(SharedTracker.list_tasks(str(root))) == 1


def test_enqueue_error_after_tracker_commit_reports_the_accepted_task(planned_enqueue, monkeypatch):
    root, enqueue = planned_enqueue
    upsert = SharedTracker.upsert_issue

    def accept_then_raise(*args, **kwargs):
        upsert(*args, **kwargs)
        raise OSError("fixture response lost after commit")

    monkeypatch.setattr(SharedTracker, "upsert_issue", accept_then_raise)
    result = enqueue("accepted")
    task = SharedTracker.get_task(task_id=result["id"], workdir=str(root))
    assert result["status"] == "queued"
    assert task["identifier"] == result["identifier"]
    plan = OrchestrationManager.load_plan("planned", root)
    assert [step.step_id for step in plan.steps] == [result["orchestration"]["step_id"]]
    assert plan.session_id == "fixture-session"


@pytest.mark.parametrize("recover_with", ["retry", "result"])
def test_accepted_task_rebuilds_plan_after_interruption(planned_enqueue, monkeypatch, recover_with):
    root, enqueue = planned_enqueue
    upsert = SharedTracker.upsert_issue

    def accept_then_interrupt(*args, **kwargs):
        upsert(*args, **kwargs)
        raise asyncio.CancelledError()

    with monkeypatch.context() as patch:
        patch.setattr(SharedTracker, "upsert_issue", accept_then_interrupt)
        with pytest.raises(asyncio.CancelledError):
            enqueue("interrupted")
    assert OrchestrationManager.load_plan("planned", root) is None
    task, = SharedTracker.list_tasks(str(root))

    if recover_with == "retry":
        assert enqueue("interrupted")["status"] == "deduped"
    else:
        SharedTracker.record_result(
            task_id=task["task_id"], status="completed", result_summary="fixture result", workdir=str(root),
        )
    plan = OrchestrationManager.load_plan("planned", root)
    assert len(plan.steps) == 1
    assert plan.steps[0].metadata["task_spec"]["task_id"] == task["task_id"]
    assert plan.steps[0].status.value == ("pending" if recover_with == "retry" else "completed")
    assert len(SharedTracker.list_tasks(str(root))) == 1


def test_mcp_status_and_collection_prefer_the_control_workspace_and_keep_legacy_lookup(tmp_path, monkeypatch):
    owner = {"tenant_id": "tenant", "user_id": "user", "workspace_id": "workspace"}
    control = tmp_path / "workdirs" / "tenant" / "user" / "workspace"
    execution = tmp_path / "isolated-execution"
    monkeypatch.setenv("TCODE_WORKDIR", str(tmp_path))
    monkeypatch.delenv("TCODE_SHARED_TRACKER_DB_PATH", raising=False)
    monkeypatch.setenv("SYMPHONY_MEMORY_ISSUES_FILE", str(tmp_path / "external" / "inbox.json"))
    context = ToolContext("fixture-session", "msg", "test", None, extra={
        **owner, "agent_workspace": {"control_workdir": str(control)},
        "control_workdir": str(execution), "workdir": str(execution),
    })
    SharedTracker.upsert_issue({
        "id": "own", "identifier": " LOCAL-SCOPED\t", "state": "Done", "workspace": owner,
        "result_summary": "workspace result",
    }, str(control))
    SharedTracker.upsert_issue({
        "id": "legacy", "identifier": "LOCAL-LEGACY", "state": "In Progress", "workspace": owner,
    }, str(tmp_path))
    monkeypatch.setattr(SharedTracker, "load_issue_store", Mock(side_effect=AssertionError("bulk read")))

    collect = MCPTool("job-protocol-mcp", "collect_job_result", "Fixture collect", {})
    scoped = asyncio.run(collect.execute({"job_id": "LOCAL-SCOPED"}, context))
    assert scoped.error is None
    assert scoped.output == "workspace result"
    get_status = MCPTool("job-protocol-mcp", "get_job_status", "Fixture status", {})
    status = asyncio.run(get_status.execute({"job_id": "LOCAL-LEGACY"}, context))
    assert status.error is None and status.metadata["status"] == "running"
    assert not SharedTracker.db_path(str(execution)).exists()
