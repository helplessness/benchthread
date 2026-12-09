import asyncio
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tcode_agent.runtime.shared_tracker import SharedTracker
from tcode_agent.server import human_review_api, job_workspace, workdirs
from tcode_agent.workflow.human_confirmation import ensure_workflow_confirmation_review


def _workspace(tmp_path, monkeypatch):
    root = str(tmp_path)
    context = workdirs.WorkspaceContext("tenant", "owner", "workspace")
    scoped = workdirs.resolve_user_workdir_path(
        root, context.workspace_id, tenant_id=context.tenant_id, user_id=context.user_id,
    )
    scoped.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("TCODE_WORKDIR", root)
    monkeypatch.delenv("TCODE_SHARED_TRACKER_DB_PATH", raising=False)
    monkeypatch.setattr(job_workspace.ServerState, "get_workdir", lambda: root)
    return context, str(scoped), root


def _review(identity, workdir, context, **fields):
    return {
        "id": identity, "identifier": f"REVIEW-{identity}", "status": "pending_review",
        "tool_server": "fixture", "tool_name": "echo", "tool_args": {"text": "fixture"},
        "review_data": {"workdir": workdir, "workspace": {**vars(context), "workdir": workdir}},
        **fields,
    }


def test_review_decisions_and_delete_do_not_overwrite_concurrent_rows(tmp_path, monkeypatch):
    context, scoped, root = _workspace(tmp_path, monkeypatch)
    monkeypatch.setattr(human_review_api, "auth_required", lambda: True)
    monkeypatch.setattr(human_review_api, "_workspace_context_from_request", lambda _: context)
    SharedTracker.upsert_review(_review("shared", scoped, context, updated_at="2030-01-01T00:00:00Z"), root)
    SharedTracker.upsert_review(_review("shared", scoped, context), scoped)
    SharedTracker.upsert_review(_review("race", scoped, context), scoped)
    storage_patch = SharedTracker.patch_review

    def insert_during_approval(*args, **kwargs):
        SharedTracker.upsert_review(_review("arrived", scoped, context), scoped)
        return storage_patch(*args, **kwargs)

    def approve_before_reject(review_id, changes, **kwargs):
        saved = storage_patch(review_id, {"status": "approved"}, **kwargs)
        assert saved is not None
        return storage_patch(review_id, changes, **kwargs)

    app = FastAPI()
    app.include_router(human_review_api.router)
    with TestClient(app) as client:
        with patch.object(SharedTracker, "patch_review", insert_during_approval):
            approved = client.post("/api/human-review/approve", json={
                "issue_id": "shared", "issue_identifier": "REVIEW-shared",
                "comments": "approved in workspace", "resume_after_approval": False,
            })
        assert approved.status_code == 200, approved.text
        assert approved.json()["resume"]["status"] == "not_requested"
        assert SharedTracker.get_review(review_id="shared", workdir=root)["status"] == "pending_review"
        assert SharedTracker.get_review(review_id="shared", workdir=scoped)["comments"] == "approved in workspace"
        queue = client.get("/api/human-review/queue?review_id=shared")
        assert [review["status"] for review in queue.json()["reviews"]] == ["approved"]

        with patch.object(SharedTracker, "patch_review", approve_before_reject):
            conflict = client.post("/api/human-review/reject", json={
                "issue_id": "race", "reason": "stale rejection", "resume_after_rejection": False,
            })
        assert conflict.status_code == 409
        assert SharedTracker.get_review(review_id="race", workdir=scoped)["status"] == "approved"
        mismatch = client.post("/api/human-review/delete", json={"issue_id": "shared", "issue_identifier": "REVIEW-race"})
        assert mismatch.status_code == 404
        deleted = client.post("/api/human-review/delete", json={"issue_id": "shared"})
        assert deleted.status_code == 200, deleted.text
    assert SharedTracker.get_review(review_id="shared", workdir=scoped) is None
    assert SharedTracker.get_review(review_id="arrived", workdir=scoped)["status"] == "pending_review"


def test_review_queue_reads_and_resume_writes_leave_new_reviews_intact(tmp_path, monkeypatch):
    context, scoped, _ = _workspace(tmp_path, monkeypatch)
    initial = SharedTracker.upsert_review(_review("initial", scoped, context), scoped)
    hydrate = job_workspace._hydrate_review_view

    def enqueue_while_reading(review):
        SharedTracker.upsert_review(_review("read-race", scoped, context), scoped)
        return hydrate(review)

    with patch.object(job_workspace, "_hydrate_review_view", enqueue_while_reading):
        assert job_workspace._load_human_review_queue_for_workdir(scoped)["reviews"]
    assert SharedTracker.get_review(review_id="read-race", workdir=scoped)

    async def check():
        finished = asyncio.Event()

        async def resume(review, decision):
            SharedTracker.upsert_review(_review("resume-race", scoped, context), scoped)
            return {"status": "completed", "message_id": "fixture"}

        async def workflow(review, **kwargs):
            assert review["resume_status"] == "completed"
            finished.set()

        monkeypatch.setattr(human_review_api, "_resume_session_after_human_review", resume)
        monkeypatch.setattr(human_review_api, "_sync_workflow_human_review_decision", workflow)
        _, status = await human_review_api._apply_review_decision(
            initial, scoped, decision="approved", changes={}, resume_requested=True,
        )
        assert status["status"] == "queued"
        await asyncio.wait_for(finished.wait(), 3)

    asyncio.run(check())
    assert SharedTracker.get_review(review_id="resume-race", workdir=scoped)
    assert SharedTracker.get_review(review_id="initial", workdir=scoped)["resume_result"]["message_id"] == "fixture"


def test_concurrent_and_late_review_callbacks_claim_execution_once(tmp_path, monkeypatch):
    context, scoped, _ = _workspace(tmp_path, monkeypatch)
    saved = SharedTracker.upsert_review(_review(
        "once", scoped, context, status="approved", resume_status="queued",
    ), scoped)
    calls = []

    async def check():
        started = asyncio.Event()
        finish = asyncio.Event()

        async def resume(review, *, decision):
            calls.append(review["tool_args"])
            started.set()
            await finish.wait()
            return {"status": "queued", "approved_action": {"identifier": "LOCAL-fixture"}}

        async def sync(*args, **kwargs):
            return None

        monkeypatch.setattr(human_review_api, "_resume_session_after_human_review", resume)
        monkeypatch.setattr(human_review_api, "_sync_workflow_human_review_decision", sync)
        run = human_review_api._resume_review_once
        active = asyncio.create_task(run(saved, workdir=scoped, decision="approved"))
        await asyncio.wait_for(started.wait(), 3)
        await run(saved, workdir=scoped, decision="approved")
        assert SharedTracker.get_review(review_id="once", workdir=scoped)["resume_status"] == "running"
        finish.set()
        await asyncio.wait_for(active, 3)
        latest = SharedTracker.get_review(review_id="once", workdir=scoped)
        await run(saved, workdir=scoped, decision="approved")
        await run(latest, workdir=scoped, decision="approved")
        assert latest["resume_result"]["approved_action"]["identifier"] == "LOCAL-fixture"

    asyncio.run(check())
    assert calls == [{"text": "fixture"}]


@pytest.mark.parametrize("goal_enabled,cancel_at", [
    (goal_enabled, point) for goal_enabled in (False, True) for point in ("before_write", "after_write", "watcher")
] + [(True, point) for point in ("contract_callback", "contract_supervisor", "contract_paused", "contract_legacy")])
def test_cancelled_review_reconciles_receipt_without_requeue(tmp_path, monkeypatch, goal_enabled, cancel_at):
    import time
    from unittest.mock import AsyncMock, Mock

    from tcode_agent.mcp import _proxy, _symphony, artifact_boundary, route_permissions
    from tcode_agent.runtime import asset_history, async_watcher
    from tcode_agent.server import _shared, goal_computation, goal_mode
    from tcode_agent.session.manager import SessionManager

    owner, scoped, root = _workspace(tmp_path, monkeypatch)
    monkeypatch.setenv("TCODE_CONFIG_ROOT", root)
    monkeypatch.setenv("TCODE_ASYNC_EXECUTION_MODE", "bridge")
    monkeypatch.setenv("TCODE_ASYNC_WATCHER_ENABLED", "1")
    monkeypatch.delenv("TCODE_INTERNAL_JOB_PROTOCOL_URL", raising=False)
    monkeypatch.setattr(SessionManager, "_sessions", {})
    monkeypatch.setattr(SessionManager, "_loaded", False)
    monkeypatch.setattr(SessionManager, "_lock", None)
    agent = SimpleNamespace(messages=[], _resolve_permission_action=lambda _: "allow", run=AsyncMock())
    monkeypatch.setattr(_shared.ServerState, "get_or_create_agent", lambda *a, **kw: agent)
    monkeypatch.setattr(_shared.ServerState, "get_or_create_session", lambda *a, **kw: {"agent_name": "build"})
    monkeypatch.setattr(_shared.ServerState, "is_running", lambda _: False)
    monkeypatch.setattr(goal_mode.goal_service, "wake", Mock())
    monkeypatch.setattr(route_permissions, "get_agent_allowed_routed_servers", lambda _: {"simple-demo-mcp"})
    monkeypatch.setattr(_proxy, "_validate_target_args_contract", AsyncMock(return_value=None))
    monkeypatch.setattr(_symphony, "validate_routed_request", lambda **_: "")
    monkeypatch.setattr(artifact_boundary, "prepare_mcp_artifact_arguments", AsyncMock(return_value=({"text": "fixture"}, [])))
    monkeypatch.setattr(_shared.MCPManager, "call_tool", AsyncMock(side_effect=AssertionError("No external tool call")))
    monkeypatch.setattr(async_watcher, "_registry", {})
    monkeypatch.setattr(async_watcher, "_injected", set())

    async def check():
        reached = asyncio.Event()

        async def barrier(*args, **kwargs):
            reached.set()
            await asyncio.Event().wait()

        stages = {
            "before_write": (asset_history, "record_async_job"),
            "after_write": (_symphony, "_reconcile_queued_plan"),
            "watcher": (async_watcher, "start_watcher"),
        }
        monkeypatch.setattr(async_watcher, "start_watcher", AsyncMock())
        contract_interrupted = cancel_at.startswith("contract_")
        if contract_interrupted:
            async def contract(**_):
                if not reached.is_set():
                    await barrier()
            monkeypatch.setattr(_proxy, "_validate_target_args_contract", contract)
        else:
            monkeypatch.setattr(*stages[cancel_at], barrier)
        goal = dict(id="g", status="needs_input", objective="回显合成文字", criteria="收到回执",
                    deadline=time.time() + 60, max_rounds=4, rounds_used=1, steps_per_round=3,
                    updated_at=time.time(), run_ids=["origin"])
        session = await SessionManager.create(workdir=scoped, agent_name="build",
                    metadata={"goal_mode": goal} if goal_enabled else {}, **vars(owner))
        review_data = dict(session_id=session.id, workdir=scoped, workspace=vars(owner),
                           proxy_source="job_protocol_submit", origin_request_id="origin")
        if goal_enabled:
            review_data["goal_computation"] = {"goal_id": "g", "max_submissions": 1}
        review = SharedTracker.upsert_review(_review("cancel", scoped, owner, status="approved",
                    tool_server="simple-demo-mcp", tool_name="echo_text", review_data=review_data,
                    resume_status="queued"), scoped)
        resume = human_review_api._resume_review_once
        dispatch = goal_computation.dispatch_approved_computations
        if cancel_at == "contract_legacy":
            saved = SharedTracker.patch_review(review["id"], {
                "resume_status": "skipped", "resume_result": {"reason": "review_resume_outcome_unknown"},
            }, expected_updated_at=review["updated_at"], workdir=scoped)
            assert saved
            await dispatch(session)
            assert not (await goal_computation.resume_approved_computation(review))["started"]
            assert not reached.is_set()
            return
        active = asyncio.create_task(dispatch(session) if cancel_at == "contract_supervisor"
                                     else resume(review, decision="approved", workdir=scoped))
        await asyncio.wait_for(reached.wait(), 3)
        if cancel_at == "contract_paused":
            await goal_mode.change_goal(session.id, vars(owner), "g", status="paused", reason="fixture pause")
        active.cancel()
        if contract_interrupted:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(active, 3)
            if cancel_at == "contract_paused":
                assert goal_mode.public_goal(session)["status"] == "paused"
                await goal_mode.change_goal(session.id, vars(owner), "g", status="ready")
            # Exercise the actual scheduler path, then a direct replay callback.
            await dispatch(session)
            await resume(review, decision="approved", workdir=scoped)
            assert not SharedTracker.list_tasks(workdir=scoped, kind="symphony_local_issue")
            assert goal_mode.public_goal(session)["computation_reviews"]["cancel"]["status"] == "cancelled"
            agent.run.assert_not_awaited()
            return
        await asyncio.wait_for(active, 3)
        saved = SharedTracker.get_review(review_id="cancel", workdir=scoped)
        action = saved["resume_result"]["approved_action"]
        await resume(review, decision="approved", workdir=scoped)
        if goal_enabled:
            await dispatch(session)
        jobs = SharedTracker.list_tasks(workdir=scoped, kind="symphony_local_issue")
        if cancel_at == "before_write":
            assert action["status"] == "submission_unknown" and saved["resume_status"] == "skipped"
            assert not jobs
        else:
            assert action["status"] == "queued" and saved["resume_status"] == "completed"
            assert action["interrupted_after_acceptance"] is True
            assert [job["identifier"] for job in jobs] == [action["identifier"]]
            async_watcher._registry.clear()
            assert async_watcher.recover_pending_from_tracker(scoped) == 1
            assert async_watcher.recover_pending_from_tracker(scoped) == 0
        if goal_enabled:
            current = goal_mode.public_goal(session)
            assert current["computation_reviews"]["cancel"]["status"] == action["status"]
            assert not current.get("pending_preparation_job")
        agent.run.assert_not_awaited()

    asyncio.run(check())


@pytest.mark.parametrize("block", [
    "permission", "route", "safety", "contract", "during_validation", "before_write", "target_before_write",
    "target_alias_before_write", "route_only_policy", "watcher_failed", None,
])
def test_approved_async_review_checks_current_policy_before_preparing_inputs(tmp_path, monkeypatch, block):
    from unittest.mock import AsyncMock
    from tcode_agent.governance import biosafety
    from tcode_agent.mcp import _proxy, _symphony, artifact_boundary, route_permissions
    from tcode_agent.runtime import async_watcher
    from tcode_agent.server import _shared
    from tcode_agent.types import ToolResult

    owner, scoped, _ = _workspace(tmp_path, monkeypatch)
    args = {"text": "echo fixture"}
    server = "plugin-fixture" if block == "target_alias_before_write" else "fixture"
    review = _review("ordinary", scoped, owner, status="approved", tool_name="echo_text", tool_server=server,
                     tool_args=args, review_data={"proxy_source": "job_protocol_submit"})
    denied = block == "permission"
    rules = {"*": "deny", "mcp_job-protocol-mcp_submit_job": "allow",
             "mcp_fixture_other_tool": "deny"} if block == "route_only_policy" else {}
    monkeypatch.setattr(_shared.ConfigManager, "read_current_agent_config", lambda *_: {"permission": rules})
    monkeypatch.setattr("tcode_agent.mcp.custom_targets.configured_alias", lambda *_: "fixture")
    agent = SimpleNamespace(_resolve_permission_action=lambda _: "deny" if denied else "allow")
    monkeypatch.setattr(_shared.ServerState, "get_or_create_agent", lambda *_, **__: agent)
    monkeypatch.setattr(route_permissions, "get_agent_allowed_routed_servers", lambda _: set() if block == "route" else {"fixture"})
    monkeypatch.setattr(biosafety, "evaluate_tool_call", lambda **_: SimpleNamespace(
        allowed=block != "safety", reason="fixture policy denied",
    ))
    async def check_contract(**_):
        nonlocal denied
        denied |= block == "during_validation"
        return ToolResult(title="", output="", error="fixture schema rejected") if block == "contract" else None

    submissions = []

    async def queue_after_preparation(*, admission, **request):
        nonlocal denied
        denied |= block == "before_write"
        if block in {"target_before_write", "target_alias_before_write"}:
            rules["mcp_fixture_echo_text"] = "deny"
        async with admission():
            submissions.append(request["normalized_args"])
        return {"status": "queued", "identifier": "LOCAL-fixture"}

    validate = AsyncMock(side_effect=check_contract)
    upload = AsyncMock(return_value=(args, []))
    queue = AsyncMock(side_effect=queue_after_preparation)
    monkeypatch.setattr(_proxy, "_validate_target_args_contract", validate)
    monkeypatch.setattr(artifact_boundary, "prepare_mcp_artifact_arguments", upload)
    monkeypatch.setattr(_symphony, "enqueue_symphony_local_issue", queue)
    monkeypatch.setattr(async_watcher, "register", lambda **_: None)
    watcher = AsyncMock(side_effect=RuntimeError("fixture watcher failed") if block == "watcher_failed" else None)
    monkeypatch.setattr(async_watcher, "start_watcher", watcher)

    result = asyncio.run(_shared._enqueue_approved_proxy_review(
        review, session_id="fixture", agent_name="build", workdir=scoped, owner=vars(owner),
    ))
    if block not in (None, "watcher_failed", "route_only_policy"):
        assert result["status"] == "failed"
        assert not submissions
        if block not in {"before_write", "target_before_write", "target_alias_before_write"}:
            upload.assert_not_awaited()
            queue.assert_not_awaited()
    else:
        assert result == {"status": "queued", "identifier": "LOCAL-fixture"}
        assert submissions == [args]
        watcher.assert_awaited_once_with(workdir=scoped)
        assert validate.await_args.kwargs["tool_args"] == args
        assert queue.await_args.kwargs["normalized_args"] == args


def test_timeline_prefers_review_identity_and_then_same_workspace(tmp_path, monkeypatch):
    context, scoped, root = _workspace(tmp_path, monkeypatch)
    SharedTracker.upsert_review(_review("root", scoped, context), root)
    SharedTracker.upsert_review(_review("scoped", scoped, context, status="approved"), scoped)
    SharedTracker.upsert_review(_review("linked", scoped, context, status="approved", task_id="task",
                                       tool_args={"text": "older parameters"}), scoped)
    workspace = {**vars(context), "tool": "fixture", "task_type": "echo",
                 "input_snapshot": {"text": "fixture"}, "status": "running"}
    assert [r["id"] for r in job_workspace._find_matching_reviews_for_workspace(workspace)] == ["scoped"]
    assert [r["id"] for r in job_workspace._find_matching_reviews_for_workspace(
        {**workspace, "task_id": "task"},
    )] == ["linked"]
    issue = {"id": "task", "workspace": {"review_lineage": {"identifier": "REVIEW-linked"}}}
    status, events = job_workspace._build_job_timeline("job", workspace, issue, tracker_workdir=scoped)
    assert status == "running"
    assert {event["metadata"].get("review_identifier") for event in events} == {"REVIEW-linked"}
    assert job_workspace._find_matching_reviews_for_workspace({
        **workspace, "review_lineage": {"identifier": "REVIEW-missing"},
    }) == []


def test_workflow_confirmation_creation_keeps_the_existing_decision(tmp_path, monkeypatch):
    context, scoped, _ = _workspace(tmp_path, monkeypatch)
    stage = SimpleNamespace(
        stage_id="confirm", status="review_pending", artifact_refs={}, result_summary="", attempt=1, label="Confirm",
        metadata={"human_confirmation_state": {
            "kind": "workflow_stage_confirmation", "status": "pending_review",
            "review_id": "confirmation", "review_identifier": "REVIEW-confirmation",
        }},
    )
    run = SimpleNamespace(status="review_pending", stage_states=[stage], current_stage_id=stage.stage_id,
                          metadata=vars(context), run_id="workflow", template_key="template", session_id="session")
    initial = ensure_workflow_confirmation_review(run, workdir=scoped)
    assert initial is not None
    SharedTracker.patch_review(
        initial["id"], {"status": "approved"}, expected_updated_at=initial["updated_at"], workdir=scoped,
    )
    SharedTracker.upsert_review(_review("unrelated", scoped, context), scoped)
    saved = ensure_workflow_confirmation_review(run, workdir=scoped)
    assert saved is not None and saved["status"] == "approved"
    assert SharedTracker.get_review(review_id="unrelated", workdir=scoped)["status"] == "pending_review"
