from types import SimpleNamespace

import pytest


def test_stop_frame_uses_the_owned_session_workspace(monkeypatch):
    from unittest.mock import AsyncMock, Mock
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from tcode_agent.server import chat_socket as ws
    from tcode_agent.session.manager import Session, SessionManager

    session = Session(id="cancel-owned", title="cancel", workdir="/tmp", workspace_id="kept")
    def lookup(session_id, **owner):
        return session if session_id == session.id else None

    app = FastAPI()
    app.include_router(ws.router)
    active, mark, cancel = Mock(), Mock(), AsyncMock()
    monkeypatch.setenv("TCODE_AUTH_REQUIRED", "0")
    monkeypatch.setattr(SessionManager, "get", AsyncMock(side_effect=lookup))
    monkeypatch.setattr(ws.workdir_utils, "assert_workspace_active", active)
    monkeypatch.setattr(ws.ServerState, "mark_session_cancelled", mark)
    monkeypatch.setattr(ws.ServerState, "is_running", Mock(return_value=True))
    monkeypatch.setattr(ws.ServerState, "cancel_session", AsyncMock())
    monkeypatch.setattr(ws.run_coordinator, "cancel_active", cancel)
    with TestClient(app) as client, client.websocket_connect("/ws/chat") as socket:
        for req in [{"session_id": "outside"}, {"session_id": session.id, "workspace_id": "other"}]:
            socket.send_json({"action": "cancel", **req})
            assert socket.receive_json()["type"] == "error"
        mark.assert_not_called()
        cancel.assert_not_called()
        socket.send_json({"action": "cancel", "session_id": session.id})
        assert socket.receive_json()["status"] == "cancelled"
        assert active.call_args.args[1].workspace_id == "kept"
        mark.assert_called_once_with(session.id)
        cancel.assert_awaited_once()


@pytest.mark.parametrize("loss_at", ["plain", "backend", "buffered", "session_lock", "before_ack", "ack_lock", "final_write"])
def test_worker_lost_cannot_publish_late_results(tmp_path, monkeypatch, loss_at):
    import asyncio
    from unittest.mock import AsyncMock, Mock
    from tcode_agent.runtime import async_completion, async_resume
    from tcode_agent.runtime.agent_backend import NormalizedRunInput, RunContext
    from tcode_agent.runtime.run_coordinator import AgentRunStore, RunCoordinator
    from tcode_agent.session.manager import Session, SessionManager

    clock = [1000.]
    monkeypatch.setattr("time.time", lambda: clock[0])
    store = AgentRunStore(tmp_path / "gateway.sqlite")
    session = Session(id="s", tenant_id="t", user_id="u", workspace_id="w",
                      metadata={"async_completion_events": [{"identifier": "job"}]})
    peer = AgentRunStore(store.path)
    def lose():
        clock[0] += coordinator.lease_seconds + 1
        assert peer.recover_stale() == 1
    class Backend:
        async def run(self, _, ctx):
            if loss_at == "plain":
                clock[0] += coordinator.lease_seconds + 1  # No peer sweeper has run yet.
            if loss_at == "backend":
                lose()
            yield ctx.event("message.started", message_id="answer", role="assistant")
            yield ctx.event("message.finished", message={"message_id":"answer", "role":"assistant", "content":"fixture"})
            if loss_at == "buffered":
                lose()
    coordinator = RunCoordinator(SimpleNamespace(get=lambda _: Backend()), store=store)
    monkeypatch.setattr(coordinator, "_prepare_platform_bridge", AsyncMock())
    monkeypatch.setattr(SessionManager, "get", AsyncMock(return_value=session))
    async def mutate(_, callback, **owner):
        if loss_at == "session_lock" or (loss_at == "ack_lock" and session.messages):
            lose()
        result = callback(session)
        if loss_at == "before_ack":
            lose()
        return result
    monkeypatch.setattr(SessionManager, "mutate", mutate)
    mark = AsyncMock(wraps=async_completion.mark_completion_continued)
    undo = AsyncMock(wraps=async_completion.rollback_completion_continued)
    finish = Mock()
    monkeypatch.setattr(async_completion, "mark_completion_continued", mark)
    monkeypatch.setattr(async_completion, "rollback_completion_continued", undo)
    monkeypatch.setattr(async_resume, "finish_resume", finish)
    update = store.update
    def write(*args, **kwargs):
        if loss_at == "final_write" and kwargs["status"] == "succeeded":
            lose()
        return update(*args, **kwargs)
    monkeypatch.setattr(store, "update", write)
    async def verify():
        ctx = RunContext("t", "u", "w", str(tmp_path), "s", "r", "a", "fixture", "req")
        prepared = await coordinator.prepare(NormalizedRunInput(thread_id="s", run_id="r", runtime_id="fixture"), ctx)
        if loss_at != "plain":
            ctx.async_resume_scope = {"identifier":"job", "claim_id":"attempt", "task_context":{}, "result":{}}
        events = [e async for e in coordinator.stream(prepared)]
        assert events[-1].type == "run.error" and events[-1].code == "worker_lost" and events[-1].retryable
        assert not any(e.type == "run.finished" for e in events)
        assert [e.sequence for e in events] == list(range(1, len(events) + 1))
        if loss_at in {"backend", "plain"}:
            assert [e.type for e in events] == ["run.started", "run.error"]
        if loss_at in {"backend", "buffered", "plain", "session_lock"}:
            assert not session.messages
        row = store.get(*ctx.run_key)
        assert (row["status"], row["error_code"]) == ("failed", "worker_lost")
        assert mark.await_count == int(loss_at in {"ack_lock", "final_write"})
        assert undo.await_count == int(loss_at == "final_write")
        assert not session.metadata["async_completion_events"][0].get("continuation_status")
        if loss_at != "plain":
            assert finish.call_args.kwargs == {"completed": False}
        replay = await coordinator.prepare(NormalizedRunInput(thread_id="s", run_id="r", runtime_id="fixture"), ctx)
        assert replay.kind == "existing"
        last = [e async for e in coordinator.stream(replay)][-1]
        assert last.type == "run.error" and last.code == "worker_lost" and last.retryable
    asyncio.run(verify())


@pytest.mark.parametrize("other_user,other_session", [("u", "s2"), ("another", "s1")])
def test_cancel_one_native_run_leaves_peer_answerable(tmp_path, other_user, other_session):
    import asyncio
    from contextlib import AsyncExitStack, aclosing
    from unittest.mock import AsyncMock, Mock
    from tcode_agent.adapters.native import TCodeNativeBackend
    from tcode_agent.runtime.agent_backend import NormalizedRunInput, RunContext
    from tcode_agent.runtime.interaction_store import InteractionStore
    from tcode_agent.types import Message

    class Agent:
        def __init__(self):
            self.stop = Mock()
        def set_question_handler(self, ask):
            self.ask = ask
        async def run_stream(self, _):
            answer = await self.ask({"question": "怎么交付？"})
            yield Message(id="reply", role="assistant", content=answer)

    async def verify():
        cards = InteractionStore(tmp_path / "gateway.sqlite")
        agents = [Agent(), Agent()]
        backend = TCodeNativeBackend(interaction_store=cards, agent_factory=AsyncMock(side_effect=[(a, None) for a in agents]))
        async with AsyncExitStack() as stack:
            active = []
            for user, session in [("u", "s1"), (other_user, other_session)]:
                ctx = RunContext("t", user, "w", str(tmp_path), session, "same", "a", "native", "req")
                stream = backend.run(NormalizedRunInput(thread_id=session, run_id="same"), ctx)
                await stack.enter_async_context(aclosing(stream))
                active.append((ctx, stream, (await anext(stream)).interaction_id))
            (ctx, first, card), (_, second, peer) = active
            await backend.cancel("same", ctx)
            await first.aclose()
            agents[0].stop.assert_called_once()
            agents[1].stop.assert_not_called()
            assert cards.get(card, owner_key="t:u")["status"] == "cancelled"
            assert cards.resolve(peer, owner_key=f"t:{other_user}", resolution={"answer": "文字"})[0] == "resolved"
            events = [e async for e in second]
            assert any(e.type == "message.finished" and e.message.content == "文字" for e in events)
    asyncio.run(asyncio.wait_for(verify(), 5))


@pytest.mark.parametrize("adapter", ["opencode", "codex_cli"])
def test_cancel_one_external_run_leaves_peer_process_alive(tmp_path, monkeypatch, adapter):
    import asyncio
    from tcode_agent.external_harness.conformance.runner import _transport_fixture_backend
    from tcode_agent.external_harness.runtimes.opencode.definition import runtime_definition as acp
    from tcode_agent.external_harness.runtimes.codex_cli.definition import runtime_definition as jsonl
    from tcode_agent.runtime.agent_backend import NormalizedRunInput, RunContext

    monkeypatch.delenv("TCODE_DESKTOP_MANAGED", raising=False)
    backend = _transport_fixture_backend((acp if adapter == "opencode" else jsonl)(), tmp_path, hang=True)
    async def verify():
        processes = asyncio.Queue()
        register = backend.process_manager.register
        async def observe(key, proc):
            await register(key, proc)
            processes.put_nowait(proc)
        monkeypatch.setattr(backend.process_manager, "register", observe)
        async def consume(ctx):
            return [event async for event in backend.run(NormalizedRunInput(
                thread_id=ctx.session_id, run_id="r", runtime_id=backend.backend_id), ctx)]
        tasks = []
        try:
            contexts = [RunContext("t", "u", "w", str(tmp_path), session, "r", "a", backend.backend_id, "req")
                        for session in ("first", "second")]
            handles = []
            for ctx in contexts:
                tasks.append(asyncio.create_task(consume(ctx)))
                handles.append(await asyncio.wait_for(processes.get(), 4))
            await backend.cancel("r", contexts[0])
            await asyncio.wait_for(asyncio.gather(tasks[0], return_exceptions=True), 4)
            assert handles[0].returncode is not None
            assert handles[1].returncode is None and not tasks[1].done()
            await backend.cancel("r", contexts[1])
            await asyncio.wait_for(asyncio.gather(tasks[1], return_exceptions=True), 4)
            assert handles[1].returncode is not None
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    asyncio.run(verify())


@pytest.mark.parametrize("adapter", ["native", "opencode", "codex_cli"])
def test_stop_while_backend_is_starting(tmp_path, monkeypatch, adapter):
    import asyncio
    from unittest.mock import Mock
    from tcode_agent.adapters.native import TCodeNativeBackend
    from tcode_agent.external_harness.conformance.runner import _transport_fixture_backend
    from tcode_agent.external_harness.runtimes.opencode.definition import runtime_definition as acp
    from tcode_agent.external_harness.runtimes.codex_cli.definition import runtime_definition as jsonl
    from tcode_agent.runtime.agent_backend import NormalizedRunInput, RunContext
    from tcode_agent.runtime.interaction_store import InteractionStore

    monkeypatch.delenv("TCODE_DESKTOP_MANAGED", raising=False)
    async def verify():
        entered, release = asyncio.Event(), asyncio.Event()
        agent = SimpleNamespace(run_stream=Mock(side_effect=AssertionError("started after stop")))
        if adapter == "native":
            async def factory(*_):
                entered.set()
                await release.wait()
                return agent, None
            backend = TCodeNativeBackend(interaction_store=InteractionStore(tmp_path / "gateway.sqlite"), agent_factory=factory)
        else:
            backend = _transport_fixture_backend((acp if adapter == "opencode" else jsonl)(), tmp_path, hang=True)
            register = backend.process_manager.register
            async def delayed_register(key, process):
                entered.set()
                await release.wait()
                await register(key, process)
            monkeypatch.setattr(backend.process_manager, "register", delayed_register)
        ctx = RunContext("t", "u", "w", str(tmp_path), "s", "r", "a", backend.backend_id, "req")
        async def consume():
            return [event async for event in backend.run(NormalizedRunInput(thread_id="s", run_id="r"), ctx)]
        task = asyncio.create_task(consume())
        try:
            await asyncio.wait_for(entered.wait(), 4)
            await backend.cancel("r", ctx)
        finally:
            release.set()
        assert await asyncio.wait_for(task, 4) == []
        agent.run_stream.assert_not_called()
    asyncio.run(verify())


def test_heartbeat_cannot_cross_lease_deadline_waiting_for_writer(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import closing
    from threading import Event
    from tcode_agent.runtime.agent_backend import NormalizedRunInput
    from tcode_agent.runtime.run_coordinator import AgentRunStore

    clock = [1000.]
    monkeypatch.setattr("time.time", lambda: clock[0])
    runs = AgentRunStore(tmp_path / "gateway.sqlite")
    runs.reserve(owner_key="t:u", workspace_id="w", run_input=NormalizedRunInput(thread_id="s", run_id="r"),
                 request_digest="digest", client_request_id="")
    assert runs.try_claim("t:u", "s", "r", worker_id="worker", lease_seconds=30, max_active=1) == "claimed"
    connect, started = runs._connect, Event()
    def traced():
        conn = connect()
        conn.set_trace_callback(lambda sql: started.set() if sql.startswith("BEGIN") else None)
        return conn
    with closing(connect()) as writer, ThreadPoolExecutor(1) as pool:
        writer.execute("BEGIN IMMEDIATE")
        monkeypatch.setattr(runs, "_connect", traced)
        pending = pool.submit(runs.heartbeat, "t:u", "s", "r", worker_id="worker", lease_seconds=30)
        try:
            assert started.wait(3)
            clock[0] += 31
        finally:
            writer.commit()
        assert not pending.result(timeout=3)
    assert runs.recover_stale() == 1
