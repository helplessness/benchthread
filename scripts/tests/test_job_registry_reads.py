from threading import get_ident
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from fastapi import FastAPI

from tcode_agent.server import _shared, job_artifacts_api, job_workspace, workflow_runtime
from tcode_agent.workflow import executor
from tcode_agent.workflow.manager import WorkflowRunManager


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_job_routes_reuse_the_authorized_broker_record(tmp_path, monkeypatch):
    old_job = {
        "owner": {"tenant_id": "tenant", "subject": "owner"},
        "workspace": {"workspace_id": "workspace"},
        "status": "failed",
        "submission": {"run_id": "fixture", "command": "recorded input"},
    }
    broker_reads = []
    submission = AsyncMock(return_value={"structuredContent": {"job_id": "replacement"}})

    async def registry(request):
        assert request.headers["X-TMCP-Service-Token"] == "local-fixture"
        broker_reads.append(request.path)
        return web.json_response({
            "original": old_job,
            "replacement": {**old_job, "status": "queued"},
        })

    broker = web.Application()
    broker.router.add_get("/api/v1/jobs", registry)
    app = FastAPI()
    app.include_router(job_artifacts_api.workspace_router)
    app.include_router(job_artifacts_api.router)
    monkeypatch.setattr(job_artifacts_api, "auth_required", lambda: True)
    monkeypatch.setattr(
        job_artifacts_api,
        "_workspace_context_from_request",
        lambda request: SimpleNamespace(
            tenant_id="tenant",
            user_id=request.headers.get("x-test-owner", "owner"),
            workspace_id="workspace",
        ),
    )
    event_loop_thread = get_ident()

    def review_lineage(_workspace):
        assert get_ident() != event_loop_thread
        return {}

    def find_related(_workspace):
        assert get_ident() != event_loop_thread
        return None

    monkeypatch.setattr(job_workspace, "_latest_review_lineage_for_workspace", review_lineage)
    monkeypatch.setattr(job_artifacts_api, "_find_related_symphony_issue", find_related)
    monkeypatch.setattr(_shared, "_find_related_symphony_issue", lambda _: None)
    monkeypatch.setattr(_shared, "_append_manual_job_action_session_note", AsyncMock(return_value=[]))
    monkeypatch.setattr(_shared.ServerState, "get_workdir", lambda: str(tmp_path))
    monkeypatch.setattr(_shared.MCPManager, "initialize", AsyncMock())
    monkeypatch.setattr(_shared.MCPManager, "get_status", AsyncMock(return_value={
        "job-protocol-mcp": SimpleNamespace(status="connected"),
    }))
    monkeypatch.setattr(_shared.MCPManager, "call_tool", submission)
    monkeypatch.setenv("TMCP_JOB_PROTOCOL_API_TOKEN", "local-fixture")

    async with TestServer(broker) as server:
        monkeypatch.setenv("TMCP_JOB_PROTOCOL_API_BASE", str(server.make_url("/")))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://app") as client:
            prefix = "/api/jobs/original"
            workspace = await client.get(f"{prefix}/workspace")
            assert workspace.status_code == 200, workspace.text
            assert workspace.json()["workspace"]["retry_available"] is True
            assert len(broker_reads) == 1

            inputs = await client.get(f"{prefix}/submission")
            assert inputs.status_code == 200, inputs.text
            assert inputs.json()["submit_input"] == old_job["submission"]
            assert len(broker_reads) == 2

            denied = await client.post(f"{prefix}/retry", headers={"x-test-owner": "other"}, json={})
            assert denied.status_code == 404
            assert len(broker_reads) == 3
            submission.assert_not_called()

            retried = await client.post(f"{prefix}/retry", json={})
            assert retried.status_code == 200, retried.text
            assert retried.json()["job_id"] == "replacement"
            assert len(broker_reads) == 5
            submission.assert_awaited_once()
            payload = submission.await_args.args[2]["input"]
            assert payload["command"] == old_job["submission"]["command"]


@pytest.mark.anyio
async def test_workspace_action_policy_uses_the_linked_timeline_review(monkeypatch):
    app = FastAPI()
    app.include_router(job_artifacts_api.workspace_router)
    job = {"submission": {"command": "fixture"}}
    workspace = {"job_id": "job", "status": "failed"}
    issue = job_workspace.TrackerIssue({"id": "task", "state": "Failed"}, "/fixture")
    monkeypatch.setattr(job_artifacts_api, "auth_required", lambda: False)
    monkeypatch.setattr(job_artifacts_api, "_load_job_workspace", AsyncMock(return_value=(job, workspace)))
    monkeypatch.setattr(job_artifacts_api, "_find_related_symphony_issue", lambda _: issue)
    monkeypatch.setattr(job_artifacts_api, "_load_tracker_events", lambda _: {})
    review = {"identifier": "REVIEW-1", "status": "pending_review", "created_at": "2026-01-01"}
    matches = Mock(side_effect=lambda ws, **_: [review] if ws.get("task_id") == "task" else [])
    monkeypatch.setattr(job_workspace, "_find_matching_reviews_for_workspace", matches)
    initialize = AsyncMock()
    monkeypatch.setattr(_shared.MCPManager, "initialize", initialize)
    monkeypatch.setattr(_shared.MCPManager, "get_status", AsyncMock(return_value={
        "job-protocol-mcp": SimpleNamespace(status="connected"),
    }))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://app") as client:
        response = await client.get("/api/jobs/job/workspace")
    assert response.status_code == 200
    view = response.json()["workspace"]
    assert view["lifecycle_status"] == "review_pending"
    assert view["retry_available"] is False
    assert view["action_policy"]["retry"]["available"] is False
    matches.assert_called_once()
    initialize.assert_not_awaited()


def test_workflow_reads_one_fresh_registry_per_reconciliation(monkeypatch):
    jobs = {"first": {"status": "done"}, "second": {"status": "done"}}
    fetch = Mock(return_value=jobs)
    project = Mock(side_effect=lambda job_id, _record: {"output_root": f"/outputs/{job_id}"})
    deps = workflow_runtime.WorkflowAsyncDeps(
        load_job_registry=fetch,
        map_job_runtime_status=lambda job: job["status"],
        build_job_workspace_summary=project,
        hydrate_workspace_from_job_files=dict,
        utc_now_iso=lambda: "fixture",
    )
    stage = SimpleNamespace(
        stage_id="collect",
        status="waiting_external_job",
        result_summary="",
        metadata={"async_tool_refs": [{"job_id": "first"}, {"job_id": "second"}]},
    )
    run = SimpleNamespace(run_id="run", stage_states=[stage])
    commit = Mock(return_value=SimpleNamespace(run=run))
    monkeypatch.setattr(workflow_runtime, "ensure_workflow_confirmation_review", Mock())
    monkeypatch.setattr(workflow_runtime, "workflow_async_ref_task", Mock(return_value=None))
    monkeypatch.setattr(workflow_runtime, "workflow_stage_template", Mock(return_value=(None, stage)))
    monkeypatch.setattr(executor, "validate_and_commit_stage", commit)

    assert workflow_runtime.sync_workflow_async_waiting_run(run, ".", deps=deps) is run
    fetch.assert_called_once_with()
    assert [call.args for call in project.call_args_list] == [
        ("first", jobs["first"]),
        ("second", jobs["second"]),
    ]
    commit.assert_called_once()

    jobs["second"] = {"status": "running"}
    workflow_runtime.sync_workflow_async_waiting_run(run, ".", deps=deps)
    assert fetch.call_count == 2
    commit.assert_called_once()


def test_workflow_reads_do_not_create_a_missing_workdir(tmp_path):
    missing = tmp_path / "missing"
    assert WorkflowRunManager.get("absent-run", workdir=missing) is None
    assert WorkflowRunManager.list_runs(workdir=missing) == []
    assert not missing.exists()
