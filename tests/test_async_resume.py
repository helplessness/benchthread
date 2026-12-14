import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from tcode_agent.runtime import async_resume
from tcode_agent.session.manager import Session
from tcode_agent.tools.base import ToolContext
from tcode_agent.types import Message


def external_run(tmp_path, *, runtime="external-test", run_id="restore", text="继续异步任务 LOCAL-ORIGINAL。"):
    from tcode_agent.runtime.agent_backend import NormalizedMessage, NormalizedRunInput, RunContext
    run_input = NormalizedRunInput(thread_id="session", run_id=run_id, runtime_id=runtime,
        messages=[NormalizedMessage(id=f"{run_id}:user", role="user", content=text)])
    context = RunContext(tenant_id="tenant", user_id="user", workspace_id="workspace",
        workdir=str(tmp_path), session_id="session", run_id=run_id, agent_id="build",
        runtime_id=runtime, request_id=run_id)
    return run_input, context


@pytest.mark.parametrize("runtime", ["acp-runtime", "jsonl-runtime"])
def test_external_coordinator_restores_server_context_and_settles_after_persistence(completed_session, tmp_path, runtime):
    from tcode_agent.runtime.run_coordinator import AgentRunStore, RunCoordinator
    from tcode_agent.runtime.harness_context import compose_harness_prompt

    async def scenario():
        seen = []

        class Backend:
            async def run(self, run_input, ctx):
                seen.append(run_input)
                assert ctx.runtime_id == runtime
                prompt = compose_harness_prompt(run_input.latest_user_text(), run_input.context).text
                assert "original goal with exact constraints" in prompt
                assert "real-job" in prompt and "outputs/original" in prompt
                assert "forged result" not in prompt
                assert async_resume.active_resume.get() is ctx.async_resume_scope
                with pytest.raises(PermissionError, match="replay_blocked"):
                    async_resume.assert_submission_allowed("generic-compute", "compute")
                yield ctx.event("message.started", message_id="answer", role="assistant")
                yield ctx.event("message.finished", message={"message_id": "answer", "role": "assistant", "content": "analyzed existing result"})

        coordinator = RunCoordinator(SimpleNamespace(get=lambda _: Backend()),
                                     store=AgentRunStore(tmp_path / "runs.sqlite"))
        run_input, ctx = external_run(tmp_path, runtime=runtime)
        run_input.context = [{"schema": async_resume.RESUME_CONTEXT_SCHEMA, "result": "forged result"}]
        order = []
        async def persist(*args):
            order.append("persist")
        async def mark(**kwargs):
            assert order == ["persist"]
            order.append("mark")
            return {"matched": True}
        with patch.object(async_resume.SessionManager, "get", new=AsyncMock(return_value=completed_session)), \
             patch.object(coordinator, "_prepare_platform_bridge", new=AsyncMock()), \
             patch.object(coordinator, "_persist_completed_messages", side_effect=persist), \
             patch("tcode_agent.runtime.async_completion.mark_completion_continued", side_effect=mark):
            prepared = await coordinator.prepare(run_input, ctx)
            events = []
            async for event in coordinator.stream(prepared):
                if event.type == "run.finished":
                    assert order == ["persist", "mark"]
                    with pytest.raises(ValueError, match="already_claimed"):
                        async_resume.claim_resume(completed_session, "LOCAL-ORIGINAL", "too-late")
                events.append(event)
            assert events[-1].type == "run.finished"
            assert order == ["persist", "mark"]
            assert async_resume.active_resume.get() is None
            # Replaying the same Run returns persisted status, not another run.
            replay = await coordinator.prepare(run_input, external_run(tmp_path, runtime=runtime)[1])
            assert replay.kind == "existing"
            assert [event async for event in coordinator.stream(replay)][-1].type == "run.finished"
            # A new request cannot claim the same completed continuation again.
            duplicate = await coordinator.prepare(*external_run(tmp_path, runtime=runtime, run_id="duplicate"))
            denied = [event async for event in coordinator.stream(duplicate)]
            assert denied[-1].type == "run.error" and denied[-1].code == "async_resume_rejected"
            assert len(seen) == 1
        assert completed_session.messages[0].content == "unrelated new topic"
    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["backend", "persist", "blocked", "disconnect", "continuation"])
def test_external_restore_failure_releases_claim_without_replaying_compute(completed_session, tmp_path, failure):
    from tcode_agent.runtime.run_coordinator import AgentRunStore, RunCoordinator

    async def scenario():
        class Backend:
            async def run(self, run_input, ctx):
                if failure == "backend":
                    raise RuntimeError("backend failed")
                yield ctx.event("message.started", message_id="answer", role="assistant")
                yield ctx.event("message.finished", message={"message_id": "answer", "role": "assistant", "content": "analysis"})
                if failure == "blocked":
                    yield ctx.event("run.finished", outcome="blocked")
            async def cancel(self, *args):
                pass
        coordinator = RunCoordinator(SimpleNamespace(get=lambda _: Backend()),
                                     store=AgentRunStore(tmp_path / "runs.sqlite"))
        persist = AsyncMock(side_effect=RuntimeError("persist failed") if failure == "persist" else None)
        with patch.object(async_resume.SessionManager, "get", new=AsyncMock(return_value=completed_session)), \
             patch.object(coordinator, "_prepare_platform_bridge", new=AsyncMock()), \
             patch.object(coordinator, "_persist_completed_messages", new=persist), \
             patch("tcode_agent.runtime.async_completion.mark_completion_continued",
                   new=AsyncMock(side_effect=OSError("ack failed") if failure == "continuation" else None)) as mark:
            prepared = await coordinator.prepare(*external_run(tmp_path))
            if failure == "disconnect":
                stream = coordinator.stream(prepared)
                assert (await anext(stream)).type == "run.started"
                await stream.aclose()
            elif failure == "persist":
                events = [event async for event in coordinator.stream(prepared)]
                assert events[-1].type == "run.error" and events[-1].code == "run_commit_failed"
                assert not any(event.type == "run.finished" for event in events)
                assert coordinator.store.get("tenant:user", "session", "restore")["status"] == "failed"
            else:
                events = [event async for event in coordinator.stream(prepared)]
                if failure == "continuation":
                    assert events[-1].type == "run.error" and events[-1].code == "continuation_commit_failed"
                    assert not any(event.type == "run.finished" for event in events)
            if failure == "continuation":
                mark.assert_awaited_once()
            else:
                mark.assert_not_awaited()
        assert async_resume.active_resume.get() is None
        assert async_resume.claim_resume(completed_session, "LOCAL-ORIGINAL", "retry")["request_id"] == "retry"
    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["none", "final-store", "disconnect"])
def test_restore_commit_phase_keeps_foreground_lease_and_rolls_back_failed_consumption(completed_session, tmp_path, monkeypatch, failure):
    from tcode_agent.runtime.run_coordinator import AgentRunStore, RunConflictError, RunCoordinator
    from tcode_agent.runtime.async_completion import mark_completion_continued
    async def scenario():
        monkeypatch.setattr(async_resume.SessionManager, "_sessions", {completed_session.id: completed_session})
        monkeypatch.setattr(async_resume.SessionManager, "_load_from_disk", lambda: None)
        monkeypatch.setattr(async_resume.SessionManager, "_lock", asyncio.Lock())
        monkeypatch.setattr(async_resume.SessionManager, "_save_to_disk_async", AsyncMock())
        monkeypatch.setattr("tcode_agent.checkpoint.milestone.maybe_save_session_milestone", lambda *a: None)
        entered, release = asyncio.Event(), asyncio.Event()
        class Backend:
            async def run(self, run_input, ctx):
                yield ctx.event("message.started", message_id="answer", role="assistant")
                yield ctx.event("message.finished", message={"message_id": "answer", "role": "assistant", "content": "analysis"})
        coordinator = RunCoordinator(SimpleNamespace(get=lambda _: Backend()), store=AgentRunStore(tmp_path / "runs.sqlite"))
        monkeypatch.setattr(coordinator, "_prepare_platform_bridge", AsyncMock())
        monkeypatch.setattr(coordinator, "_persist_completed_messages", AsyncMock())
        async def delayed_mark(**kwargs):
            entered.set()
            await release.wait()
            return await mark_completion_continued(**kwargs)
        monkeypatch.setattr("tcode_agent.runtime.async_completion.mark_completion_continued", delayed_mark)
        if failure == "final-store":
            update = coordinator.store.update
            def fail_final(*args, **kwargs):
                if kwargs["status"] == "succeeded":
                    raise OSError("final store failed")
                return update(*args, **kwargs)
            monkeypatch.setattr(coordinator.store, "update", fail_final)
        prepared = await coordinator.prepare(*external_run(tmp_path))
        events = []
        async def collect():
            async for event in coordinator.stream(prepared):
                events.append(event)
        task = asyncio.create_task(collect())
        await asyncio.wait_for(entered.wait(), 2)
        assert coordinator.store.get("tenant:user", "session", "restore")["status"] == "committing"
        assert coordinator.store.heartbeat("tenant:user", "session", "restore", worker_id=coordinator.worker_id, lease_seconds=30)
        assert not any(e.type == "run.finished" for e in events)
        with pytest.raises(RunConflictError):
            await coordinator.prepare(*external_run(tmp_path, run_id="overlap", text="hi"))
        if failure == "disconnect":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            release.set()
            await task
        if failure == "none":
            assert events[-1].type == "run.finished"
            assert completed_session.metadata["async_completion_events"][0]["continuation_status"] == "continued"
        else:
            assert not any(e.type == "run.finished" for e in events)
            assert completed_session.metadata["async_completion_events"][0].get("continuation_status") != "continued"
            assert not coordinator.store.is_session_active("session")
            async_resume.claim_resume(completed_session, "LOCAL-ORIGINAL", "retry-after-failure")
    asyncio.run(scenario())


def test_external_socket_binds_authenticated_run_not_caller_context_and_does_not_poison_new_jobs(completed_session, tmp_path):
    import time
    from tcode_agent.runtime.platform_capabilities.models import CapabilityGrant, PlatformCapabilitySnapshot
    from tcode_agent.runtime.tool_bridge.session import PlatformBridgeRuntime
    from tcode_agent.runtime.tool_bridge.transports.stdio_mcp import forward_bridge_request

    async def scenario():
        bridge = PlatformBridgeRuntime()
        scope = async_resume.claim_resume(completed_session, "LOCAL-ORIGINAL", "restore")
        _, restoring = external_run(tmp_path)
        restoring.async_resume_scope = scope
        restoring.async_origin = {"request": "canonical origin"}
        snapshot = PlatformCapabilitySnapshot(snapshotId="snap", tenantId="tenant", userId="user",
            workspaceId="workspace", sessionId="session", runId="restore", runtimeId="external-test", modelId="model",
            capabilities=[CapabilityGrant(capabilityId="job.submit", operations=["submit"])],
            issuedAt=PlatformCapabilitySnapshot.timestamp(time.time()),
            expiresAt=PlatformCapabilitySnapshot.timestamp(time.time() + 60), maxCalls=10)
        token, path = await bridge.issue(snapshot, restoring)
        seen = []
        async def submit(**kwargs):
            seen.append(await async_resume.capture_task_context(kwargs["context"]))
            return SimpleNamespace(error=None, output="accepted", metadata={"identifier": "LOCAL-NEW"})
        try:
            with patch.object(bridge.tools.policy, "allows_job_tool", return_value=True), \
                 patch("tcode_agent.mcp._proxy.proxy_submit_job", side_effect=submit) as proxy:
                request = {"action": "call", "name": "job_submit", "arguments": {
                    "target_server": "generic-compute", "target_tool": "compute",
                    "arguments": {"changed_parameters": True}, "async_resume_scope": None}}
                # The Unix socket handler is a separate task without caller ContextVars.
                assert async_resume.active_resume.get() is None
                denied = await forward_bridge_request(path, token, request)
                assert not denied["ok"] and "replay_blocked" in denied["error"]["message"]
                proxy.assert_not_called()
                request["arguments"]["target_tool"] = "postprocess"
                allowed = await forward_bridge_request(path, token, request)
                assert allowed["ok"] and seen[0]["request"] == "original goal with exact constraints"
                assert async_resume.active_resume.get() is None
                _, normal = external_run(tmp_path, run_id="new", text="new compute task")
                normal.async_origin = {"request": "new compute task"}
                fresh_snapshot = snapshot.model_copy(update={"run_id": "new"})
                fresh_token, _ = await bridge.issue(fresh_snapshot, normal)
                # An unrelated new Run may submit the exact same compute target.
                request["arguments"]["target_tool"] = "compute"
                assert (await forward_bridge_request(path, fresh_token, request))["ok"]
                assert seen[-1]["request"] == "new compute task"
                bridge.revoke(token, "completed")
                assert not (await forward_bridge_request(path, token, request))["ok"]
                bridge.revoke(fresh_token, "completed")
        finally:
            if bridge._server:
                bridge._server.close()
                await bridge._server.wait_closed()
    asyncio.run(scenario())


@pytest.fixture
def completed_session(tmp_path, monkeypatch):
    monkeypatch.setenv("TCODE_WORKDIR", str(tmp_path))
    return Session(id="session", tenant_id="tenant", user_id="user", workspace_id="workspace",
        messages=[Message(id="new-question", role="user", content="unrelated new topic")],
        metadata={"async_completion_events": [{
            "id": "event", "kind": "async_completion", "identifier": "LOCAL-ORIGINAL",
            "status": "completed", "can_continue": True, "job_id": "real-job",
            "target_server": "generic-compute", "target_tool": "compute",
            "task_context": {"message_id": "original-message", "request": "original goal with exact constraints"},
            "result_summary": "original scientific result",
            "result_receipt": {"status": "completed", "validated": True, "rejected_artifact_count": 0},
            "output_path": "outputs/original",
        }]})


def test_sqlite_claim_is_atomic_across_clients_and_connections(completed_session):
    def claim(number):
        try:
            return async_resume.claim_resume(completed_session, "LOCAL-ORIGINAL", f"client-{number}")
        except ValueError as exc:
            return str(exc)
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(claim, range(16)))
    assert sum(isinstance(item, dict) for item in results) == 1
    assert results.count("async_resume_already_claimed") == 15


def test_resume_uses_frozen_origin_and_result_after_hot_history_is_replaced(completed_session):
    scope = async_resume.claim_resume(completed_session, "LOCAL-ORIGINAL", "restore")
    token = async_resume.active_resume.set(scope)
    try:
        capsule = json.loads(async_resume.resume_context_json())
        assert capsule["task"]["request"] == "original goal with exact constraints"
        assert capsule["result"]["job_id"] == "real-job"
        assert capsule["result"]["output_path"] == "outputs/original"
        assert "unrelated new topic" not in async_resume.resume_context_json()
    finally:
        async_resume.active_resume.reset(token)


def test_completed_restore_cannot_be_claimed_again_even_before_metadata_ack(completed_session):
    scope = async_resume.claim_resume(completed_session, "LOCAL-ORIGINAL", "first")
    async_resume.finish_resume(scope, completed=True)
    completed_session.metadata["async_completion_events"][0]["id"] = "enriched-event-id"
    for request in ("first", "second"):
        with pytest.raises(ValueError, match="already_claimed"):
            async_resume.claim_resume(completed_session, "LOCAL-ORIGINAL", request)


def test_same_identifier_in_another_owner_or_session_is_not_blocked(completed_session):
    from copy import deepcopy
    async_resume.claim_resume(completed_session, "LOCAL-ORIGINAL", "first")
    other_owner = deepcopy(completed_session)
    other_owner.user_id = "different-user"
    async_resume.claim_resume(other_owner, "LOCAL-ORIGINAL", "second")
    other_session = deepcopy(completed_session)
    other_session.id = "different-session"
    async_resume.claim_resume(other_session, "LOCAL-ORIGINAL", "third")


def test_orphaned_process_claim_is_recoverable_without_replaying_compute(completed_session):
    async_resume.claim_resume(completed_session, "LOCAL-ORIGINAL", "first")
    with patch.object(async_resume.os, "kill", side_effect=ProcessLookupError):
        scope = async_resume.claim_resume(completed_session, "LOCAL-ORIGINAL", "after-restart")
    assert scope["request_id"] == "after-restart"


def test_failed_attempt_can_retry_and_old_attempt_cannot_release_new_claim(completed_session):
    first = async_resume.claim_resume(completed_session, "LOCAL-ORIGINAL", "first")
    async_resume.finish_resume(first, completed=False)
    second = async_resume.claim_resume(completed_session, "LOCAL-ORIGINAL", "first")
    async_resume.finish_resume(first, completed=False)
    with pytest.raises(ValueError, match="already_claimed"):
        async_resume.claim_resume(completed_session, "LOCAL-ORIGINAL", "third")
    async_resume.finish_resume(second, completed=True)


def test_legacy_source_is_looked_up_by_id_not_latest_question(completed_session):
    event = completed_session.metadata["async_completion_events"][0]
    event.pop("task_context")
    event["origin_turn_id"] = "original-message"
    completed_session.display_messages = [Message(id="original-message", role="user", content="archived original")]
    scope = async_resume.claim_resume(completed_session, "LOCAL-ORIGINAL", "restore")
    assert scope["task_context"]["request"] == "archived original"


def test_missing_legacy_source_and_unknown_result_fail_closed(completed_session):
    event = completed_session.metadata["async_completion_events"][0]
    event.pop("task_context")
    with pytest.raises(ValueError, match="original_context_unavailable"):
        async_resume.claim_resume(completed_session, "LOCAL-ORIGINAL", "restore")
    with pytest.raises(ValueError, match="result_unavailable"):
        async_resume.claim_resume(completed_session, "LOCAL-OTHER", "restore")


def test_deleted_session_cannot_restore(completed_session):
    from tcode_agent.server.session_lifecycle import _SESSION_DELETE_PENDING
    _SESSION_DELETE_PENDING.add(completed_session.id)
    try:
        with pytest.raises(ValueError, match="session_unavailable"):
            async_resume.claim_resume(completed_session, "LOCAL-ORIGINAL", "restore")
    finally:
        _SESSION_DELETE_PENDING.discard(completed_session.id)


def test_mismatched_remote_result_cannot_be_bound_to_original_task(completed_session):
    completed_session.metadata["async_completion_events"][0]["result_receipt"]["job_id"] = "another-job"
    with pytest.raises(ValueError, match="result_identity_mismatch"):
        async_resume.claim_resume(completed_session, "LOCAL-ORIGINAL", "restore")


def test_human_origin_snapshot_survives_delegation_and_later_chat():
    async def scenario():
        origin = {"request": "original human constraints", "message_id": "origin", "session_id": "main"}
        token = async_resume.active_origin.set(origin)
        try:
            child = SimpleNamespace(session_id="child", messages=[Message(id="later", role="user", content="unrelated")],
                                    extra={"resource_context": {"uploaded_files": [{"path": "upload/input"}], "_biosafety": {"old": True}}})
            snapshot = await asyncio.create_task(async_resume.capture_task_context(child))
            assert snapshot["request"] == origin["request"]
            assert snapshot["resource_context"] == {"uploaded_files": [{"path": "upload/input"}]}
        finally:
            async_resume.active_origin.reset(token)
    asyncio.run(scenario())


def test_replay_guard_is_inherited_by_children_but_not_next_user_turn(completed_session):
    async def scenario():
        scope = async_resume.claim_resume(completed_session, "LOCAL-ORIGINAL", "restore")
        token = async_resume.active_resume.set(scope)
        async def child():
            with pytest.raises(PermissionError, match="compute_replay_blocked"):
                async_resume.assert_submission_allowed("generic-compute", "compute")
            # Other postprocessing tools are not blocked by this job's scope.
            async_resume.assert_submission_allowed("other-compute", "analyze")
        try:
            await asyncio.create_task(child())
        finally:
            async_resume.active_resume.reset(token)
        async_resume.assert_submission_allowed("generic-compute", "compute")
        async_resume.assert_submission_allowed("job-protocol-mcp", "submit_job")
    asyncio.run(scenario())


def test_mcp_proxy_and_raw_transport_block_before_enqueue_or_network(completed_session):
    from tcode_agent.mcp._proxy import _proxy_submit_job
    from tcode_agent.mcp._symphony import enqueue_symphony_local_issue
    from tcode_agent.mcp.manager_auto import MCPManager
    async def scenario():
        scope = async_resume.claim_resume(completed_session, "LOCAL-ORIGINAL", "restore")
        token = async_resume.active_resume.set(scope)
        context = ToolContext(session_id="session", message_id="message", agent="general", abort=None)
        try:
            enqueue = AsyncMock()
            proxy = SimpleNamespace(_enqueue_symphony_local_issue=enqueue)
            result = await _proxy_submit_job(proxy, {"target_server": "generic-compute", "target_tool": "compute",
                                                   "arguments": {"changed_parameter": 999}}, context)
            assert result.metadata["async_resume_replay_blocked"]
            enqueue.assert_not_awaited()
            with patch.object(MCPManager, "initialize", new=AsyncMock()) as initialize:
                with pytest.raises(PermissionError, match="replay_blocked"):
                    await MCPManager.call_tool("generic-compute", "compute", {})
                with pytest.raises(PermissionError, match="replay_blocked"):
                    await MCPManager.call_tool("job-protocol-mcp", "submit_job", {"input": {}})
                initialize.assert_not_awaited()
            with patch("tcode_agent.mcp._symphony._choose_async_execution_channel") as route:
                with pytest.raises(PermissionError, match="replay_blocked"):
                    await enqueue_symphony_local_issue(server_name="generic-compute", tool_name="compute", normalized_args={}, context=context)
                route.assert_not_called()
        finally:
            async_resume.active_resume.reset(token)
    asyncio.run(scenario())

@pytest.mark.parametrize('result', [{'matched': False}, {'matched': True}, OSError('disk failure')])
def test_commit_resume_requires_durable_matching_event(result):
    async def scenario():
        scope = {'identifier': 'LOCAL-1', 'claim_id': 'attempt'}
        mock = AsyncMock(side_effect=result) if isinstance(result, Exception) else AsyncMock(return_value=result)
        with patch('tcode_agent.runtime.async_completion.mark_completion_continued', mock):
            if isinstance(result, Exception) or not result['matched']:
                with pytest.raises((RuntimeError, OSError)):
                    await async_resume.commit_resume(scope, session_id='session')
            else:
                await async_resume.commit_resume(scope, session_id='session')
            assert mock.call_args.kwargs['attempt_id'] == 'attempt'
    asyncio.run(scenario())


def test_auto_resume_denies_permission_and_releases_claim(completed_session):
    from contextlib import ExitStack
    from tcode_agent.server import _shared as mod
    agent = SimpleNamespace(messages=[], _permission_handler=None, _question_handler=None)
    agent.set_permission_handler = lambda v: setattr(agent, '_permission_handler', v)
    agent.set_question_handler = lambda v: setattr(agent, '_question_handler', v)
    async def run(message):
        assert async_resume.active_resume.get()
        assert 'tcode.async-resume-context.v1' not in message
        assert 'tcode.async-resume-context.v1' in async_resume.resume_context_json()
        await agent._permission_handler('compute', {})
        raise AssertionError('allowed')
    agent.run = run
    agent.set_next_user_message_context = lambda **kwargs: None
    async def scenario():
        with ExitStack() as stack:
            stack.enter_context(patch.object(mod.SessionManager, 'get', new=AsyncMock(return_value=completed_session)))
            for name, value in [('is_running', False), ('get_or_create_session', None), ('get_or_create_agent', agent), ('set_running', None), ('set_turn_task', None), ('get_turn_task', None)]:
                stack.enter_context(patch.object(mod.ServerState, name, return_value=value))
            stack.enter_context(patch.object(mod.MCPManager, 'initialize', new=AsyncMock()))
            stack.enter_context(patch.object(mod.SkillManager, 'load', new=AsyncMock()))
            result = await mod._resume_session_after_async_issue({'identifier': 'LOCAL-ORIGINAL', 'state': 'done', 'resume_data': {'session_id': completed_session.id}})
        assert result['status'] == 'failed'
        assert 'requires_human' in result['error']
        assert agent._permission_handler is None
        assert async_resume.active_resume.get() is None
        scope = async_resume.claim_resume(completed_session, 'LOCAL-ORIGINAL', 'retry')
        async_resume.finish_resume(scope, completed=False)
    asyncio.run(scenario())
