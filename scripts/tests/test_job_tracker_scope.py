import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tcode_agent.atomic_storage import atomic_write_json
from tcode_agent.runtime.shared_tracker import SharedTracker
from tcode_agent.server import _shared, job_artifacts_api, workdirs


@pytest.mark.parametrize(
    ("action", "reuse", "race"),
    [("retry", True, False), ("resume", False, False), ("retry", True, True)],
)
def test_job_actions_use_the_original_scoped_tracker(tmp_path, monkeypatch, action, reuse, race):
    root = str(tmp_path)
    context = workdirs.WorkspaceContext("tenant", "owner", "workspace")
    scope = vars(context)
    scoped_path = workdirs.resolve_user_workdir_path(
        root, context.workspace_id, tenant_id=context.tenant_id, user_id=context.user_id,
    )
    old_output = tmp_path / "old-output"
    new_output = tmp_path / "new-output"
    old_output.mkdir()
    new_output.mkdir()
    atomic_write_json(old_output / "mcp_result.json", {"success": False, "message": "previous attempt"})
    owner = {"tenant_id": context.tenant_id, "subject": context.user_id}
    workspace = {
        "owner": owner, "workspace_id": context.workspace_id, "job_id": "old",
        "status": "failed", "workdir": str(old_output),
        "resume_supported": True, "resume_command": "recorded resume input",
        "task_id": "stale-task-reference",
    }
    new_workspace = {**workspace, "job_id": "replacement", "status": "running", "workdir": str(new_output)}
    submission = {"run_id": "old", "command": "recorded retry input", "workdir": str(old_output)}
    row = {
        "id": "original-task", "identifier": "LOCAL-ORIGINAL", "state": "Failed",
        "workspace": {**workspace, **scope, "job_ref": {"job_id": "old", "job_token": "old-handle"}},
        "description": "submit_job.input: " + json.dumps(submission),
        "claim_owner": "old-worker",
    }
    SharedTracker.upsert_issue(row, root)
    SharedTracker.upsert_issue(row, str(scoped_path))
    SharedTracker.append_event(task_id=row["id"], kind="legacy-only", source="fixture", workdir=root)
    SharedTracker.append_event(task_id=row["id"], kind="scoped-only", source="fixture", workdir=str(scoped_path))
    monkeypatch.setattr(_shared.ServerState, "get_workdir", lambda: root)
    monkeypatch.setattr(job_artifacts_api, "auth_required", lambda: True)
    monkeypatch.setattr(job_artifacts_api, "_workspace_context_from_request", lambda _: context)
    async def load_original(_job_id):
        return {}, dict(workspace)

    monkeypatch.setattr(job_artifacts_api, "_load_job_workspace", load_original)
    monkeypatch.setattr(_shared, "_load_job_workspace", AsyncMock(return_value=({}, new_workspace)))
    monkeypatch.setattr(_shared, "_append_manual_job_action_session_note", AsyncMock(return_value=[]))
    monkeypatch.setattr(_shared, "_trigger_symphony_refresh", AsyncMock(return_value=True))
    monkeypatch.setattr(_shared.MCPManager, "initialize", AsyncMock())
    monkeypatch.setattr(_shared.MCPManager, "get_status", AsyncMock(return_value={
        "job-protocol-mcp": SimpleNamespace(status="connected"),
    }))

    async def submit(*args):
        assert args[2]["input"]["command"] == f"recorded {action} input"
        if race:
            SharedTracker.patch_task(
                task_id=row["id"], status="cancelled", workdir=str(scoped_path),
            )
        return {"structuredContent": {"job_id": "replacement"}}

    submission_call = AsyncMock(side_effect=submit)
    monkeypatch.setattr(_shared.MCPManager, "call_tool", submission_call)

    app = FastAPI()
    app.include_router(job_artifacts_api.workspace_router)
    app.include_router(job_artifacts_api.router)
    with TestClient(app) as client:
        detail = client.get("/api/jobs/old/workspace")
        assert detail.status_code == 200, detail.text
        kinds = {item["kind"] for item in detail.json()["workspace"]["timeline"]}
        assert "scoped-only" in kinds
        assert "legacy-only" not in kinds
        timeline = client.get("/api/jobs/old/timeline")
        assert timeline.status_code == 200, timeline.text
        assert timeline.json()["timeline"] == detail.json()["workspace"]["timeline"]
        assert timeline.json()["lifecycle_status"] == detail.json()["workspace"]["lifecycle_status"]
        result = client.post(f"/api/jobs/old/{action}", json={"reuse_issue": reuse})
        if reuse and not race:
            previous = client.get("/api/jobs/old/workspace").json()["workspace"]
            assert not previous.get("issue_identifier")
            assert all(item["kind"] != "legacy-only" for item in previous["timeline"])
    assert result.status_code == 200, result.text
    data = result.json()
    assert data["job_id"] == "replacement"
    submission_call.assert_awaited_once()
    assert SharedTracker.get_task(task_id=row["id"], workdir=root)["workspace"]["job_id"] == "old"
    assert not any(event["kind"].endswith("_scheduled") for event in SharedTracker.list_task_events(row["id"], root))
    current = SharedTracker.get_task(task_id=row["id"], workdir=str(scoped_path))
    if race:
        assert data["issue"] is None and data["tracker_update"] == "conflict"
        assert current["status"] == "cancelled"
        return

    assert data["tracker_update"] == "recorded"
    updated_id = data["issue"]["id"]
    assert data["workspace"]["task_id"] == updated_id
    updated = SharedTracker.get_task(task_id=updated_id, workdir=str(scoped_path))
    assert updated["workspace"]["job_id"] == "replacement"
    assert updated["workspace"]["user_id"] == context.user_id
    assert updated["status"] == "running"
    assert updated["claim_owner"] == "" and updated["job_ref"] == {}
    assert any(
        event["kind"] == f"{action}_scheduled" and event["payload"]["new_task_id"] == updated_id
        for event in SharedTracker.list_task_events(row["id"], str(scoped_path))
    )
    assert (updated_id == row["id"]) is reuse
    assert SharedTracker.get_task(task_id=row["id"], workdir=str(scoped_path))["status"] == (
        "running" if reuse else "failed"
    )
