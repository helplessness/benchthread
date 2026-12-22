"""P0-8. A read is not permission to commit, truncate or remove a transaction."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import signal
import sqlite3
from contextlib import closing

import pytest

from tcode_agent.maintenance.guard import Control
from tcode_agent.maintenance.paths import Blocked, digest
from tcode_agent.maintenance.recovery import repair_event
from tcode_agent.maintenance.snapshot import _files, capture, inspect_snapshot, restore_copy
from tcode_agent.session import (
    SessionEventIntegrityError, SessionEventStore as Events, SessionManager as Manager,
    SessionSQLiteStore as Store, preflight,
)
from tcode_agent.session.event_archive import EventArchiveStore as Archive

OWNER = dict(tenant_id="tenant", user_id="a", workspace_id="a-work")
CRASH = -signal.SIGKILL if os.name != "nt" else 137


@pytest.fixture
def reset(station, monkeypatch):
    monkeypatch.setattr(Manager, "_sessions", {})
    monkeypatch.setattr(Manager, "_lock", None)
    monkeypatch.setattr(Manager, "_loaded", False)
    return station


def body(sid, title="first"):
    return dict(id=sid, title=title, messages=[], **OWNER)


def seed(sid):
    Events.record_snapshot(sid, snapshot=body(sid), owner=OWNER)
    return Events.path_for(sid, create=False)


def test_missing_read_and_normal_archive_are_side_effect_free(station):
    assert Events.list("unused") == []
    assert Archive.search("unused") == []
    assert Archive.read(1, session_id="unused") is None
    assert preflight.scan() == {}
    assert not station.exists()
    p = seed("old")
    p.with_suffix(".jsonl.lock").unlink()
    before = _files(station)
    assert Events.project("old")["session"] == body("old")
    assert _files(station) == before
    Events.compact("old", snapshot=body("old"), owner=OWNER)
    assert Events.project("old")["session"] == body("old")
    assert preflight.scan() == {}
    assert len(Archive.search("old", owner=OWNER)) == 1
    assert Events.list("old")[0]["event_type"] == "session.baseline"


@pytest.mark.parametrize("fault", ["missing", "changed", "index", "duplicate", "owner"])
def test_archive_or_log_conflict_never_creates_a_lock(station, fault):
    path = seed("old")
    if fault in {"duplicate", "owner"}:
        event = Events.list("old")[0]
        if fault == "duplicate":
            event["sequence"] += 1
        else:
            event["owner"]["user_id"] = "other"
        event["checksum"] = Events._checksum(event)
        line = Events._json_bytes(event) + b"\n"
        path.write_bytes((path.read_bytes() if fault == "duplicate" else b"") + line)
    else:
        Events.compact("old", snapshot=body("old"), owner=OWNER)
        assert preflight.visible("old")
        archive = next((path.parent / "archive/old").iterdir())
        if fault == "missing":
            archive.unlink()
            archive.parent.rmdir()
        elif fault == "changed":
            archive.write_bytes(b"invalid")
        else:
            (path.parent / "archive_index.sqlite3").unlink()
    path.with_suffix(".jsonl.lock").unlink()
    before = _files(station)
    assert not preflight.visible("old")
    with pytest.raises(SessionEventIntegrityError):
        Events.record_snapshot("old", snapshot=body("old"))
    assert _files(station) == before


@pytest.mark.parametrize("at", ["orphan", "intent", "first", "partial", "batch", "conflict"])
def test_kill_during_event_commit_requires_offline_proof(station, child, at):
    with Control(station).hold(create=True) as control:
        if at != "orphan":
            seed("bad")
        seed("healthy")
    child(at, code="""
import os, sys, signal
from tcode_agent.session import SessionEventStore as E

def barrier(path, payload):
    at = sys.argv[1]
    if at == 'first':
        E_write(path, payload.splitlines(keepends=True)[0])
    if at == 'partial':
        E_write(path, payload[:len(payload)//2])
    if at == 'batch':
        E_write(path, payload)
    if at == 'conflict':
        E_write(path, b'not the committed bytes')
    os.kill(os.getpid(), signal.SIGKILL) if os.name != "nt" else os._exit(137)

E_write = E._append_transaction_bytes
E._append_transaction_bytes = staticmethod(barrier)
E.append_batch(session_id='bad', owner=dict(tenant_id="tenant", user_id="a",workspace_id="a-work"),
               events=[dict(event_type="session.patch",payload={"fields":{"title":"last"}}),
                       dict(event_type="turn.state",payload={"value":"done"})])
""", expect=CRASH)
    path = Events.path_for("bad", create=False)
    journal = path.with_suffix(".jsonl.txn")
    raw = json.loads(journal.read_bytes())
    prior = path.read_bytes()[:raw["base_size"]] if path.exists() else b""
    committed = prior + base64.b64decode(raw["batch_base64"])
    assert raw["base_size"] == len(prior)
    live = _files(station)
    assert set(preflight.scan()) == {"bad"}
    assert Events.project("healthy")["session"]["title"] == "first"
    for action in (
        lambda: Store.get("bad"), lambda: Events.list("bad", verify=False),
        lambda: Events.project("bad"), lambda: Events.append(session_id="bad", event_type="new"),
        lambda: Events.record_snapshot("bad", snapshot=body("bad")),
        lambda: Events.compact("bad", snapshot=body("bad")), lambda: Archive.search("bad"),
        lambda: Store.upsert(body("bad")), lambda: Store.delete("bad"),
    ):
        with pytest.raises(SessionEventIntegrityError):
            action()
    assert live == _files(station)
    with control.hold():
        capture(control, freeze=True)
        assert "session_recovery_required" in inspect_snapshot(control)["issues"]
        copy = restore_copy(control, station.parent / "repair")
        with pytest.raises(Blocked, match="batch_conflict" if at == "conflict" else "missing_commit_evidence"):
            repair_event(copy, "bad", committed=committed, control=control)
        assert live == _files(station)
        if at == "conflict":
            return
        # This assertion is supplied by the independent test witness, never
        # inferred by the recovery code from the mere existence of the journal.
        fact = digest([control.key, "bad", raw["transaction_id"], hashlib.sha256(committed).hexdigest()])
        control.change(action=("case", "confirmed-batch", "decision", "confirmed", fact))
    if at == "partial":
        # Simulate loss of the repair process after the atomic replacement
        # but before journal cleanup. Reopening the original must still fail.
        child(str(copy), base64.b64encode(committed).decode(), code="""
import base64, os, signal, sys
from pathlib import Path
from tcode_agent.maintenance import recovery
from tcode_agent.maintenance.guard import Control
def stop(directory):
    os.kill(os.getpid(), signal.SIGKILL) if os.name != "nt" else os._exit(137)
recovery.sync_dir = stop
with Control(Path(os.environ['TCODE_WORKDIR'])).hold() as c:
    recovery.repair_event(Path(sys.argv[1]), "bad", committed=base64.b64decode(sys.argv[2]), control=c)
""", expect=CRASH)
        repaired = Events.path_for("bad", copy / "data", create=False)
        assert repaired.read_bytes() == committed and repaired.with_suffix(".jsonl.txn").exists()
        assert _files(station) == live
    with control.hold():
        with pytest.raises(Blocked):
            control.require_normal()
        repair_event(copy, "bad", committed=committed, control=control)
        once = _files(copy)
        repair_event(copy, "bad", committed=committed, control=control)
        assert once == _files(copy)
        assert preflight.scan(copy / "data") == {}
        events = Events.list("bad", workdir=copy / "data")
        assert [e["transaction_index"] for e in events[-2:]] == [1, 2]
        assert live == _files(station)
        assert control.state["mode"] == "R0"


def test_in_memory_callers_and_background_cannot_rewrite_conflict(reset):
    async def scenario():
        for sid in ("valid", "quarantine"):
            await Manager.create(session_id=sid, workdir=str(reset), **OWNER)
        path = Events.path_for("quarantine")
        path.with_suffix(".jsonl.txn").write_bytes(b"?")
        before = _files(reset)
        for action in (
            lambda: Manager.update("quarantine", title="new"),
            lambda: Manager.set_archived("quarantine", archived=True),
            lambda: Manager.mutate("quarantine", lambda _: pytest.fail("callback ran")),
            lambda: Manager.delete("quarantine"), lambda: Manager.get("quarantine"),
            lambda: Manager.get_or_create("quarantine"),
        ):
            with pytest.raises(SessionEventIntegrityError):
                await action()
        assert [s.id for s in await Manager.list()] == ["valid"]
        assert list(Store.load_all()) == ["valid"]
        assert before == _files(reset)
        path.with_suffix(".jsonl.txn").unlink()
        assert not preflight.visible("quarantine")
        assert "quarantine" in preflight.seal(reset, {})
    asyncio.run(scenario())


def test_projection_lag_deleted_and_no_repeated_upsert(reset, monkeypatch):
    async def scenario():
        for sid in ("live", "removed"):
            await Manager.create(session_id=sid, title=sid, workdir=str(reset), **OWNER)
        fresh = Manager._serialize_session(await Manager.get("live"))
        fresh["title"] = "committed after projection"
        Events.record_snapshot("live", snapshot=fresh, owner=OWNER)
        Events.append(session_id="removed", event_type="session.deleted", owner=OWNER)
        assert Store.get("removed") is None
        original = Store.upsert
        writes = []
        def observe(data, *args, **kwargs):
            writes.append(data["id"])
            return original(data, *args, **kwargs)

        monkeypatch.setattr(Store, "upsert", staticmethod(observe))
        for _ in range(2):
            Manager._loaded = False
            Manager._sessions = {}
            assert (await Manager.get("live")).title == fresh["title"]
            assert await Manager.get("removed") is None
            assert writes == ["live"]
            with closing(sqlite3.connect(Store.db_path())) as db:
                assert db.execute("SELECT id FROM sessions").fetchall() == [("live",)]
        with pytest.raises(SessionEventIntegrityError):
            await Manager.get_or_create("removed")
    asyncio.run(scenario())


@pytest.mark.parametrize("at", ["before_projection", "after_projection"])
def test_commit_survives_process_death_either_side_of_projection(reset, child, at):
    child(at, code="""
import os, signal, sys
from tcode_agent.session import SessionEventStore, SessionSQLiteStore
data = dict(id="recover", title="confirmed", messages=[], user_id="user",
            workspace_id="ws", tenant_id="tenant", workdir=os.environ["TCODE_WORKDIR"])
SessionEventStore.record_snapshot("recover", snapshot=data)
if sys.argv[1]=="after_projection":
    SessionSQLiteStore.upsert(data)
os.kill(os.getpid(), signal.SIGKILL) if os.name != "nt" else os._exit(137)
""", expect=CRASH)
    for _ in range(2):
        Manager._loaded = False
        Manager._sessions = {}
        assert asyncio.run(Manager.get("recover")).title == "confirmed"
        assert len([e for e in Events.list("recover") if e["event_type"] == "session.snapshot"]) == 1
        assert Store.get("recover")["title"] == "confirmed"


async def _socket_frames(payload, version):
    from fastapi import WebSocket
    from tcode_agent.server import chat_socket

    frames = []
    incoming = iter([
        {"type": "websocket.connect"},
        {"type": "websocket.receive", "text": json.dumps(payload)},
        {"type": "websocket.disconnect", "code": 1000},
    ])

    async def receive():
        return next(incoming)

    async def send(frame):
        frames.append(frame)

    await chat_socket.websocket_chat(WebSocket(
        {"type": "websocket", "query_string": f"protocol_version={version}".encode()},
        receive, send,
    ))
    return frames


@pytest.mark.parametrize("state", ["cold", "live", "both"])
def test_foreign_start_never_rebinds_session_or_claims_a_turn(reset, monkeypatch, state):
    from fastapi import HTTPException
    from tcode_agent.server import chat_socket, subagents_api
    from tcode_agent.server.schemas import BootstrapSessionRequest
    from tcode_agent.server.state import ServerState
    from tcode_agent.server.workdirs import WorkspaceContext

    monkeypatch.setenv("TCODE_SITE_PROFILE", "chat")
    monkeypatch.setattr(ServerState, "_workdir", str(reset))
    monkeypatch.setattr(ServerState, "sessions", {})
    monkeypatch.setattr(ServerState, "session_locks", {})
    other = WorkspaceContext(OWNER["tenant_id"], "member-b", OWNER["workspace_id"])
    monkeypatch.setattr(subagents_api, "_workspace_context_from_request", lambda *a, **kw: other)
    monkeypatch.setattr(chat_socket, "_workspace_context_from_websocket", lambda *a, **kw: other)
    monkeypatch.setattr(ServerState, "get_or_create_session", lambda *a, **kw: pytest.fail("runtime touched"))
    monkeypatch.setattr(ServerState, "claim_chat_turn", lambda *a, **kw: pytest.fail("turn claimed"))

    async def authorized(ws):
        return True

    monkeypatch.setattr(chat_socket, "authorize_socket_command", authorized)
    sid = "occupied"

    async def scenario():
        if state != "live":
            await Manager.create(sid, title="not-public", workdir=str(reset), **OWNER)
            Manager._loaded = False
            Manager._sessions = {}
            assert await Manager.get(sid, user_id=other.user_id) is None
        if state != "cold":
            ServerState.sessions[sid] = dict(OWNER, workdir=str(reset), messages=["not-public"])
        before = json.dumps(ServerState.sessions)
        journal = Events.list(sid)
        with pytest.raises(HTTPException) as exc:
            await subagents_api.bootstrap_session(BootstrapSessionRequest(
                agent_name="build", session_id=sid), None)
        assert exc.value.status_code == 404
        for version, action in (("1", "chat"), ("2", "chat"), ("2", "cancel")):
            payload = dict(session_id=sid, message="hello", action=action)
            frames = await _socket_frames(payload, version)
            assert [f["type"] for f in frames] == ["websocket.accept", "websocket.send", "websocket.close"]
            assert json.loads(frames[1]["text"])["code"] == "session_not_found"
            assert "not-public" not in str(frames)
        assert json.dumps(ServerState.sessions) == before
        assert Events.list(sid) == journal
        if state != "live":
            assert (await Manager.get(sid, **OWNER)).title == "not-public"
        else:
            assert await Manager.get(sid) is None

    asyncio.run(scenario())


def test_concurrent_bootstrap_keeps_one_owner_and_one_initial_projection(reset, monkeypatch):
    from fastapi import HTTPException
    from tcode_agent.server.state import ServerState
    from tcode_agent.server.subagents_api import _create_bootstrap_session
    from tcode_agent.server.workdirs import WorkspaceContext

    monkeypatch.setattr(ServerState, "session_locks", {})
    monkeypatch.setattr(ServerState, "sessions", {})
    contexts = (WorkspaceContext(**OWNER), WorkspaceContext("tenant", "b", "b-work"))

    async def scenario():
        async def claim(ctx):
            await _create_bootstrap_session("race", ctx, title=ctx.user_id, workdir=str(reset))

        results = await asyncio.gather(*(claim(c) for c in contexts), return_exceptions=True)
        assert results.count(None) == 1
        winner = results.index(None)
        failure = results[1 - winner]
        assert isinstance(failure, HTTPException) and failure.status_code == 404
        before = Events.list("race")
        with pytest.raises(HTTPException) as exc:
            await claim(contexts[winner])
        assert exc.value.status_code == 409 and Events.list("race") == before
        assert Store.get("race")["user_id"] == Store.get("race")["title"] == contexts[winner].user_id

    asyncio.run(scenario())


def test_chat_catalog_and_poll_do_not_discover_backends_or_settle_old_work(reset, monkeypatch):
    import importlib
    from types import SimpleNamespace
    from tcode_agent.external_harness import registry
    from tcode_agent.external_harness.handoff_store import HarnessHandoffStore
    from tcode_agent.runtime.guidance_store import GuidanceSQLiteStore
    from tcode_agent.runtime.run_coordinator import AgentRunStore
    from tcode_agent.server import _shared, catalog_api, harness_api, workflow_dispatch
    from tcode_agent.server.state import ServerState
    from tcode_agent.server.workdirs import WorkspaceContext

    monkeypatch.setattr(ServerState, "_workdir", str(reset))
    monkeypatch.setattr(ServerState, "sessions", {})
    app = importlib.import_module("tcode_agent.server.app")
    context = WorkspaceContext(**OWNER)
    monkeypatch.setattr(app, "_workspace_context_from_request", lambda *a, **kw: context)
    monkeypatch.setattr(catalog_api, "_workspace_context_from_request", lambda *a, **kw: context)
    monkeypatch.setattr(catalog_api, "native_model_ids", lambda *_: [])
    def disabled(*a, **kw):
        pytest.fail("basic chat entered an external backend or background queue")

    monkeypatch.setattr(registry, "discover_profile_files", disabled)
    monkeypatch.setattr(registry, "discover_entry_points", disabled)
    monkeypatch.setattr(catalog_api, "runtime_registry", SimpleNamespace(probes=disabled))
    monkeypatch.setattr(catalog_api, "agent_backend_registry", SimpleNamespace(get=disabled, list=disabled))
    sid = "prior"
    legacy = {"pending_guidance_queue": [{"id": "pending", "message": "old"}]}
    gateway = reset / ".tcode/agent-gateway.sqlite3"

    async def scenario():
        session = await Manager.create(sid, workdir=str(reset), metadata=legacy, **OWNER)
        monkeypatch.setenv("TCODE_SITE_PROFILE", "chat")
        registry.HarnessRuntimeRegistry(discover_external=True)
        catalog = await catalog_api.list_chat_runtimes(None, "")
        assert [e["runtime_id"] for e in catalog["runtimes"]] == ["tcode-native"]
        assert not catalog["runtimes"][0]["capabilities"]["tools"]
        assert harness_api.harness_projection_for_session(session)["runtime_id"] == "tcode-native"
        assert not (await app.chat_status(sid, None))["chat_running"]
        assert not gateway.exists()

        # Full mode owns this particular database. A new chat-only lifespan
        # at the very same path must not reuse its writable store.
        monkeypatch.setenv("TCODE_SITE_PROFILE", "full")
        harness_api.harness_projection_for_session(session)
        runs = AgentRunStore(gateway)
        runs.reserve(owner_key="tenant:a", workspace_id="a-work",
                     run_input=SimpleNamespace(thread_id=sid, run_id="r", parent_run_id="",
                                               agent_id="build", runtime_id="external"),
                     request_digest="fixture", client_request_id="id")
        with closing(sqlite3.connect(gateway)) as db:
            db.execute("UPDATE agent_runs SET created_at=1")
            db.execute("UPDATE session_harness_state SET preparing_operation_id='old', preparing_expires_at=1")
            db.commit()
        monkeypatch.setenv("TCODE_SITE_PROFILE", "chat")
        old = gateway.read_bytes()
        for _ in range(2):
            assert not (await app.chat_status(sid, None))["chat_running"]
            harness_api.harness_projection_for_session(session)
            assert not _shared._ensure_session_guidance_drain_v2(sid)
            await _shared._drain_session_guidance_v2(sid)
            assert await _shared._migrate_session_guidance_v2(session) == 0
            await _shared._clear_session_guidance(session)
            assert _shared._bind_guidance_v2_to_agent(None, session) is None
        assert gateway.read_bytes() == old
        assert runs.get("tenant:a", sid, "r")["status"] == "queued"
        assert session.metadata["pending_guidance_queue"][0]["message"] == "old"
        assert GuidanceSQLiteStore.active_counts(workdir=str(reset)) == {}
        params = dict(session_id=sid, workdir=str(reset), message="continue")
        decision = await workflow_dispatch.discover_workflow(**params)
        assert not workflow_dispatch.resume_workflow_route(decision=decision, **params).should_start
        with pytest.raises(ValueError, match="workflow_disabled"):
            decision.should_start = True
            await workflow_dispatch.prepare_workflow(**params, decision=decision, agent=None,
                                                      owner_kwargs=OWNER, question_handler=None)
        # Positive control. A normal, approved full start really can reconcile this old row.
        monkeypatch.setenv("TCODE_SITE_PROFILE", "full")
        assert runs.recover_stale() == 1
        assert runs.get("tenant:a", sid, "r")["status"] == "failed"
        assert not HarnessHandoffStore(gateway).get_state(
            owner_key="tenant:a", workspace_id="a-work", session_id=sid,
        )["preparing_operation_id"]

    asyncio.run(scenario())


@pytest.mark.parametrize("binding", ["external", "pending", "expired", "async_id", "continuation", "scheduler"])
def test_basic_chat_rejects_residual_work_before_turn_and_replay(reset, monkeypatch, binding):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from tcode_agent.external_harness.handoff_store import HarnessHandoffStore
    from tcode_agent.server import chat_socket
    from tcode_agent.server.state import ServerState
    from tcode_agent.server.workdirs import WorkspaceContext

    sid = "prior"
    monkeypatch.setenv("TCODE_SITE_PROFILE", "chat")
    monkeypatch.setattr(ServerState, "_workdir", str(reset))
    monkeypatch.setattr(ServerState, "sessions", {})
    monkeypatch.setattr(ServerState, "cancelled_session_ids", {sid})
    monkeypatch.setattr(chat_socket, "authorize_socket_command", AsyncMock(return_value=True))
    monkeypatch.setattr(chat_socket, "_workspace_context_from_websocket", lambda *a, **kw: WorkspaceContext(**OWNER))

    def disabled(*a, **kw):
        pytest.fail("old work received an execution callback")

    monkeypatch.setattr(chat_socket, "run_coordinator", SimpleNamespace(cancel_active=disabled))
    monkeypatch.setattr(chat_socket, "RuntimeEventEmitter", disabled)
    monkeypatch.setattr(ServerState, "claim_chat_turn", disabled)

    async def scenario():
        payload = dict(session_id=sid, message="hello")
        metadata = {"harness": {"runtime_id": "external"}} if binding == "external" else {}
        await Manager.create(sid, workdir=str(reset), metadata=metadata, **OWNER)
        gateway = reset / ".tcode/agent-gateway.sqlite3"
        if binding in ("pending", "expired"):
            HarnessHandoffStore(gateway).get_state(owner_key="tenant:a", workspace_id="a-work", session_id=sid)
            with closing(sqlite3.connect(gateway)) as db:
                if binding == "pending":
                    db.execute("UPDATE session_harness_state SET pending_handoff_id='pending'")
                else:
                    db.execute("UPDATE session_harness_state SET preparing_operation_id='old', preparing_expires_at=1")
                db.commit()
        elif binding == "async_id":
            payload["async_continuation_id"] = "old"
        elif binding == "continuation":
            payload["message"] = "继续异步任务 old"
        elif binding == "scheduler":
            payload["scheduler_mode"] = "swarm"

        def state():
            return Events.list(sid), gateway.read_bytes() if gateway.exists() else None

        before = state()
        frames = await _socket_frames(payload, "2")
        errors = [json.loads(f["text"]) for f in frames if f["type"] == "websocket.send"]
        assert [error.get("code") for error in errors] == ["capability_disabled"]
        assert ServerState.session_cancelled(sid) and not ServerState.sessions
        await _socket_frames({"session_id": sid, "action": "cancel"}, "1")
        assert state() == before

    asyncio.run(scenario())
