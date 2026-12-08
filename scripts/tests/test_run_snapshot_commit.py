"""Run-owned session snapshots and async receipts, using local stores only."""
import asyncio
from contextlib import closing
import json
import subprocess
import sys
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tcode_agent.runtime.agent_backend import NormalizedMessage, NormalizedRunInput, RunContext
from tcode_agent.runtime.run_coordinator import AgentRunStore, RunCoordinator
from tcode_agent.session.manager import SessionManager
from tcode_agent.types import Message


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    for key in ("HOME", "TCODE_WORKDIR", "TCODE_CONFIG_ROOT"):
        monkeypatch.setenv(key, str(tmp_path))
    monkeypatch.setattr(SessionManager, "_sessions", {})
    monkeypatch.setattr(SessionManager, "_loaded", False)
    monkeypatch.setattr(SessionManager, "_lock", None)
    return tmp_path


def coordinator_for(backend, root, monkeypatch):
    coordinator = RunCoordinator(SimpleNamespace(get=lambda _: backend), store=AgentRunStore(root / "gateway.sqlite"))
    monkeypatch.setattr(coordinator, "_prepare_platform_bridge", AsyncMock())
    return coordinator


async def run(coordinator, runtime, root, text=""):
    ctx = RunContext("t", "u", "w", str(root), "s", "r", "build", runtime, "request")
    inputs = NormalizedRunInput(thread_id="s", run_id="r", runtime_id=runtime,
        messages=[NormalizedMessage(id="user", role="user", content=text)] if text else [])
    return [event async for event in coordinator.stream(await coordinator.prepare(inputs, ctx))]


@pytest.mark.parametrize("loss", ["swept", "waiting_for_writer"])
def test_native_snapshot_lease_and_independent_completion(isolated, monkeypatch, loss):
    from tcode_agent.adapters.native import TCodeNativeBackend
    from tcode_agent.harness.engine import AgentHarnessEngine
    from tcode_agent.runtime.interaction_store import InteractionStore
    from tcode_agent.session.store_sqlite import SessionSQLiteStore

    clock = [1000.]
    monkeypatch.setattr("time.time", lambda: clock[0])
    class Agent:
        async def run_stream(self, _):
            def deliver(session):
                session.metadata["async_completion_events"] = [{"identifier": "other-job", "read_at": ""}]
                session.messages.append(Message(id="result", role="assistant", content="background", presentation="async_completion"))
            await SessionManager.mutate("s", deliver)
            engine = object.__new__(AgentHarnessEngine)
            engine.agent = self
            self.messages.append(Message(id="timely", role="assistant", content="first"))
            await engine._persist_turn_state(turn_id="r", state="running")
            self.messages.append(Message(id="late", role="assistant", content="stale"))
            late = engine._persist_turn_state(turn_id="r", state="completed", final_message_id="late")
            if loss == "swept":
                clock[0] += coordinator.lease_seconds + 1
                assert AgentRunStore(coordinator.store.path).recover_stale() == 1
                await late
            else:
                connect, waiting = coordinator.store._connect, Event()
                def trace():
                    db = connect()
                    db.set_trace_callback(lambda sql: waiting.set() if sql == "BEGIN IMMEDIATE" else None)
                    return db
                with closing(connect()) as writer:
                    writer.execute("BEGIN IMMEDIATE")
                    monkeypatch.setattr(coordinator.store, "_connect", trace)
                    task = asyncio.create_task(late)
                    try:
                        assert await asyncio.to_thread(waiting.wait, 3)
                        clock[0] += coordinator.lease_seconds + 1
                    finally:
                        writer.rollback()
                        await task
            yield self.messages[-1]

    async def factory(_, ctx):
        agent = Agent()
        agent._existing_session = await SessionManager.get("s", agent_snapshot=True)
        agent.messages = list(agent._existing_session.messages)
        agent.session_id, agent.workdir = ctx.session_id, ctx.workdir
        agent.agent_info = SimpleNamespace(name="build")
        agent._current_time = lambda: clock[0]
        return agent, None

    backend = TCodeNativeBackend(interaction_store=InteractionStore(isolated / "cards.sqlite"), agent_factory=factory)
    coordinator = coordinator_for(backend, isolated, monkeypatch)
    async def scenario():
        await SessionManager.create("s", workdir=str(isolated), tenant_id="t", user_id="u", workspace_id="w")
        events = await run(coordinator, "tcode-native", isolated)
        assert events[-1].type == "run.error" and events[-1].code == "worker_lost"
        live = await SessionManager.get("s")
        assert {m.id for m in live.messages} == {"timely", "result"}
        persisted = SessionSQLiteStore.get("s")
        assert {m["id"] for m in persisted["messages"]} == {"timely", "result"}
        assert live.metadata["async_completion_events"] == persisted["metadata"]["async_completion_events"] == [{"identifier": "other-job", "read_at": ""}]
        # A new process replays the canonical event log before reading the projection.
        reloaded = subprocess.check_output([sys.executable, "-c",
            "import asyncio, json; from tcode_agent.session.manager import SessionManager;"
            "s=asyncio.run(SessionManager.get('s')); print(json.dumps([m.id for m in s.messages]))"], text=True)
        assert set(json.loads(reloaded)) == {"timely", "result"}
    asyncio.run(scenario())


@pytest.mark.parametrize("outcome", ["missing", "cancel_at_ack", "success"])
def test_continuation_requires_matching_durable_receipt(isolated, monkeypatch, outcome):
    from tcode_agent.runtime import async_completion, async_resume
    event = {"kind": "async_completion", "id": "receipt", "identifier": "LOCAL-ORIGINAL",
             "status": "completed", "can_continue": True, "job_id": "job",
             "target_server": "local", "target_tool": "fixture", "task_context": {"request": "original"},
             "result_summary": "fixture", "result_receipt": {"status": "completed", "validated": True, "rejected_artifact_count": 0},
             "output_path": "outputs/original"}
    class Backend:
        async def run(self, _, ctx):
            if outcome == "missing":
                await SessionManager.mutate("s", lambda s: s.metadata.pop("async_completion_events"))
            yield ctx.event("message.started", message_id="answer", role="assistant")
            yield ctx.event("message.finished", message={"message_id": "answer", "role": "assistant", "content": "done"})

    async def scenario():
        session = await SessionManager.create("s", workdir=str(isolated), tenant_id="t", user_id="u",
                                             workspace_id="w", metadata={"async_completion_events": [event]})
        coordinator = coordinator_for(Backend(), isolated, monkeypatch)
        request = run(coordinator, "fixture", isolated, "继续异步任务 LOCAL-ORIGINAL。")
        if outcome == "cancel_at_ack":
            mark = async_completion.mark_completion_continued
            async def cancel_after_persistence(**kwargs):
                assert (await mark(**kwargs))["matched"]
                raise asyncio.CancelledError()
            monkeypatch.setattr(async_completion, "mark_completion_continued", cancel_after_persistence)
            with pytest.raises(asyncio.CancelledError):
                await request
            assert not session.metadata["async_completion_events"][0].get("continuation_status")
        else:
            events = await request
            if outcome == "missing":
                assert not any(e.type == "run.finished" for e in events)
                assert events[-1].code == "continuation_commit_failed" and events[-1].retryable
            else:
                assert events[-1].type == "run.finished"
        with closing(async_resume._connect()) as db:
            assert db.execute("SELECT state FROM claims").fetchone()[0] == ("completed" if outcome == "success" else "failed")
        assert coordinator.store.get("t:u", "s", "r")["status"] == {
            "missing": "failed", "success": "succeeded", "cancel_at_ack": "cancelled"}[outcome]
    asyncio.run(scenario())


def test_rollback_pending_id_does_not_undo_another_attempt(isolated):
    from tcode_agent.runtime.async_completion import mark_completion_continued, rollback_completion_continued
    async def scenario():
        session = await SessionManager.create("s", workdir=str(isolated), metadata={
            "pending_continuations": [{"id": "job"}, {"identifier": "job"}, {"id": "other"}],
            "async_completion_events": [{"id": "job", "identifier": "not-job"}]})
        args = dict(session_id="s", identifier="job")
        assert (await mark_completion_continued(**args, attempt_id="first"))["matched"]
        assert (await mark_completion_continued(**args, attempt_id="second"))["matched"]
        await rollback_completion_continued(**args, attempt_id="first")
        assert [e.get("continuation_attempt_id") for e in session.metadata["pending_continuations"]] == ["second", "second", None]
        await rollback_completion_continued(**args, attempt_id="second")
        assert session.metadata["pending_continuations"] == [{"id":"job"}, {"identifier":"job"}, {"id":"other"}]
        assert session.metadata["async_completion_events"] == [{"id":"job", "identifier":"not-job"}]
    asyncio.run(scenario())
