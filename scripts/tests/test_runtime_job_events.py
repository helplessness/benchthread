import json
from contextlib import closing
from threading import get_ident
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from tcode_agent.runtime.jobs import JobCursorConflict, JobOwner, TaskRuntimeJobProvider
from tcode_agent.runtime.shared_tracker import SharedTracker
from tcode_agent.runtime.task_runtime import TaskRuntimeStore
from tcode_agent.runtime.task_runtime_db import EVENT_PAGE_SQL
from tcode_agent.server import job_runtime_api
from tcode_agent.workspace import artifact_recovery


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_event_page_keeps_order_and_stops_after_authorized_page(tmp_path, monkeypatch):
    workdir = str(tmp_path)
    runtime_owner = {"tenant_id": "tenant", "user_id": "owner", "workspace_id": "workspace"}
    old_dir = tmp_path / ".tcode/runtime/task_runtime"
    old_dir.mkdir(parents=True)
    records = {
        key: {
            "runtime_id": key, "external_id": reference, "metadata": owner,
            "status": "running", "runtime_kind": "mcp_job", "event_count": 3, "session_id": "session",
        }
        for key, reference, owner in (
            ("task", "external", runtime_owner),
            ("other-task", "ambiguous", {**runtime_owner, "user_id": "other"}),
            ("another-task", "ambiguous", runtime_owner),
        )
    }
    (old_dir / "runtimes.json").write_text(json.dumps(records), encoding="utf-8")

    def row(event_id, runtime_id, **fields):
        return json.dumps({"event_id": event_id, "runtime_id": runtime_id, **fields})

    (old_dir / "events.jsonl").write_text(
        "\n".join((
            row("first", "task"),
            "interrupted json",
            row("unrelated", "other-task"),
            row("second", "task", metadata={"authorization": "fixture-secret"}),
            row("third", "task"),
            "",
        )),
        encoding="utf-8",
    )

    app = FastAPI()
    app.include_router(job_runtime_api.router)
    monkeypatch.setattr(job_runtime_api, "require_current_user", lambda request: SimpleNamespace(
        tenant_id="tenant", user_id=request.headers.get("x-fixture-user", "owner"),
    ))
    monkeypatch.setattr(job_runtime_api.SessionManager, "get", AsyncMock(return_value=SimpleNamespace(workdir=workdir)))

    loop_thread = get_ident()
    event_page = TaskRuntimeStore.event_page
    visited = []

    def track_page(*args, **kwargs):
        assert get_ident() != loop_thread
        page = event_page(*args, **kwargs)
        visited.extend(event["event_id"] for _, event in page)
        return page

    monkeypatch.setattr(TaskRuntimeStore, "event_page", track_page)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://app") as client:
        prefix = "/api/runtime/jobs"
        params = {"session_id": "session", "workspace_id": "workspace", "after_cursor": 1, "limit": 1}
        denied = await client.get(f"{prefix}/task/events", params=params, headers={"x-fixture-user": "other"})
        ambiguous = await client.get(f"{prefix}/ambiguous/events", params=params)
        assert denied.status_code == ambiguous.status_code == 404

        # A valid session owned by the same user cannot authorize another session's task.
        other_session = {**params, "session_id": "other-session"}
        wrong_session_events = await client.get(f"{prefix}/task/events", params=other_session)
        wrong_session_job = await client.get(f"{prefix}/external", params=other_session)
        wrong_session_cancel = await client.post(f"{prefix}/task/cancel", json={
            "session_id": "other-session", "workspace_id": "workspace", "expected_cursor": 3,
        })
        assert wrong_session_events.status_code == 404
        assert wrong_session_job.status_code == 404
        assert wrong_session_cancel.status_code == 404
        assert visited == []

        page = await client.get(f"{prefix}/external/events", params=params)
        assert page.status_code == 200, page.text
        assert [(event["cursor"], event["event_id"]) for event in page.json()["events"]] == [(2, "second")]
        assert page.json()["next_cursor"] == 2
        assert "fixture-secret" not in page.text
        assert visited == ["second"]

        resume = await client.get(f"{prefix}/task/events", params={**params, "after_cursor": 2})
        assert [(event["cursor"], event["event_id"]) for event in resume.json()["events"]] == [(3, "third")]
        large_cursor = 10**30
        empty = await client.get(f"{prefix}/task/events", params={**params, "after_cursor": large_cursor})
        assert empty.json() == {"success": True, "events": [], "next_cursor": large_cursor}

    with closing(SharedTracker._connect(workdir)) as conn:
        scope_id = conn.execute(
            "SELECT scope_id FROM task_runtime_imports WHERE workdir = ?", (workdir,),
        ).fetchone()[0]
        plan = conn.execute("EXPLAIN QUERY PLAN " + EVENT_PAGE_SQL, (scope_id, "task", 2, 1)).fetchall()
    assert any("idx_task_runtime_event_seq" in row["detail"] and "seq>?" in row["detail"] for row in plan)
    assert not any("TEMP B-TREE" in row["detail"] for row in plan)

    provider = TaskRuntimeJobProvider(workdir=workdir, cancellers={"mcp_job": AsyncMock()})
    owner = JobOwner(**runtime_owner)
    with pytest.raises(JobCursorConflict):
        await provider.cancel("task", owner, expected_cursor=2)
    cancelled = await provider.cancel("task", owner, expected_cursor=3)
    assert cancelled.cursor == 4
    assert [event.cursor for event in await provider.events("task", owner, after_cursor=3)] == [4]


@pytest.mark.anyio
async def test_tracker_projection_and_artifact_recovery_share_owner_and_job_reference(tmp_path, monkeypatch):
    workdir = str(tmp_path)
    owner = {"tenant_id": "tenant", "user_id": "owner", "workspace_id": "workspace"}
    workspace = json.dumps({**owner, "job_id": "job"})
    with closing(SharedTracker._connect(workdir)) as conn:
        conn.executemany(
            """
            INSERT INTO tracker_tasks (
                task_id, identifier, execution_channel, status, session_id,
                workspace_json, job_ref_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, '', '')
            """,
            [
                (key, key, channel, status, "session", workspace, json.dumps(job_ref))
                for key, channel, status, job_ref in (
                    ("bridge", "bridge", "completed", {"job_id": "job", "id": "job"}),
                    ("ambiguous", "bridge", "completed", {"job_id": "job", "id": "other"}),
                    ("running", "bridge", "running", {"job_id": "job"}),
                    ("symphony", "symphony", "completed", {"job_id": "job"}),
                )
            ],
        )
    app = FastAPI()
    app.include_router(job_runtime_api.router)
    monkeypatch.setattr(job_runtime_api, "require_current_user", lambda request: SimpleNamespace(
        tenant_id="tenant", user_id=request.headers.get("x-fixture-user", "owner"),
    ))
    monkeypatch.setattr(job_runtime_api.SessionManager, "get", AsyncMock(return_value=SimpleNamespace(workdir=workdir)))
    loop_thread = get_ident()
    load_task = SharedTracker.get_task

    def get_task(**kwargs):
        assert get_ident() != loop_thread
        return load_task(**kwargs)

    def recover(*, control, task, bundle_id):
        assert get_ident() != loop_thread
        assert control == workdir
        return {"identifier": task["identifier"], "bundle_id": bundle_id}

    monkeypatch.setattr(SharedTracker, "get_task", get_task)
    monkeypatch.setattr(artifact_recovery, "recover_task_artifacts", recover)
    url = "/api/runtime/jobs/job"
    context = {"session_id": "session", "workspace_id": "workspace", "tracker_identifier": "bridge"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://app") as client:
        projection = await client.get(url, params=context)
        assert projection.json() == {"success": True, "job": None, "projection_state": "tracker_only"}
        wrong_session = {**context, "session_id": "other"}
        ambiguous = {**context, "tracker_identifier": "ambiguous"}
        wrong_workspace = {**context, "workspace_id": "other"}
        for invalid in (wrong_session, wrong_workspace, ambiguous):
            assert (await client.get(url, params=invalid)).status_code == 404
            assert (await client.post(f"{url}/recover-artifacts", json={**invalid, "bundle_id": "bundle_fixture"})).status_code == 404
        wrong_owner = {"x-fixture-user": "other"}
        assert (await client.get(url, params=context, headers=wrong_owner)).status_code == 404
        assert (await client.get(url, params={**context, "workspace_id": " "})).status_code == 404
        assert (await client.get(url, params={**context, "tracker_identifier": "symphony"})).status_code == 404
        recover_request = {**context, "bundle_id": "bundle_fixture"}
        assert (await client.post(f"{url}/recover-artifacts", json=recover_request, headers=wrong_owner)).status_code == 404
        running = await client.post(f"{url}/recover-artifacts", json={**recover_request, "tracker_identifier": "running"})
        assert running.status_code == 409
        recovered = await client.post(f"{url}/recover-artifacts", json=recover_request)
        assert recovered.json() == {"identifier": "bridge", "bundle_id": "bundle_fixture"}
