"""P0-8. A read is not permission to commit, truncate or remove a transaction."""

from __future__ import annotations

import asyncio
import json
import os
import signal

import pytest

from tcode_agent.session import (
    SessionEventStore as Events,
    SessionManager as Manager,
    SessionSQLiteStore as Store,
)

OWNER = dict(tenant_id="tenant", user_id="a", workspace_id="a-work")
CRASH = -signal.SIGKILL if os.name != "nt" else 137


@pytest.fixture
def reset(station, monkeypatch):
    monkeypatch.setattr(Manager, "_sessions", {})
    monkeypatch.setattr(Manager, "_lock", None)
    monkeypatch.setattr(Manager, "_loaded", False)
    return station


def test_storage_reclaims_only_reviewed_deleted_history(reset, monkeypatch, child):
    from fastapi import HTTPException
    from tcode_agent.server import workdirs
    from tcode_agent.server.storage import storage
    from tcode_agent.session.revision_archive import RevisionArchiveStore

    root = str(reset)
    ctx = workdirs.WorkspaceContext(**OWNER)
    workdirs.set_workspace_state(root, ctx, "active")
    folder = reset / "workdirs" / "tenant" / "a" / "a-work"
    (folder / "sub").mkdir(parents=True)
    (folder / "sub" / "input").write_bytes(b"x" * 42)
    other = folder.parents[1] / "b" / "b-work"
    other.mkdir(parents=True)
    (other / "private").write_bytes(b"x" * 4096)
    if os.name != "nt":
        (folder / "external").symlink_to(other, target_is_directory=True)
    monkeypatch.setenv("TCODE_STORAGE_WARNING_BYTES", "5000")

    def record(sid, owner, deleted=True):
        data = dict(id=sid, **owner, title="message" * 800, messages=[], workdir=str(folder))
        Events.record_snapshot(sid, snapshot=data, owner=owner)
        if deleted:
            if sid == "retired":
                Events.compact(sid, snapshot=data, owner=owner)
            Events.append(session_id=sid, event_type="session.deleted", owner=owner)
        else:
            Store.upsert(data)
        return Events.path_for(sid)

    def scan(token=None):
        return asyncio.run(storage(root, ctx, token))

    live = record("live", OWNER, False)
    private = record("private", dict(OWNER, user_id="b", workspace_id="b-work"))
    deleted = record("retired", OWNER)
    RevisionArchiveStore.archive(session=dict(OWNER, id="retired"), revision=1, messages=[{"content":"old"}])
    before = scan()
    assert before["warning_bytes"] == 5000 and before["count"] == 1
    assert len(before["workspaces"]) == 1 and not before["partial"]
    assert before["workspaces"][0]["files"] == 42
    assert before["workspaces"][0]["history"] == live.stat().st_size
    assert before["retired_bytes"] > deleted.stat().st_size
    protected = [p.read_bytes() for p in (private, live, deleted)]
    record("another", OWNER)
    with pytest.raises(HTTPException) as stale:
        scan(before["confirmation_token"])
    assert stale.value.status_code == 409
    assert protected == [p.read_bytes() for p in (private, live, deleted)]
    fresh = scan()
    remaining = Events.path_for("another")
    cleaned = scan(fresh["confirmation_token"])
    assert cleaned == {"cleaned": 2, "failed": 0,
                       "freed": fresh["batch_bytes"] - deleted.stat().st_size - remaining.stat().st_size}
    assert scan()["retired_bytes"] == 0
    assert not (reset / ".tcode/session_revisions/archive/retired").exists()
    assert not (reset / ".tcode/session_events/archive/retired").exists()
    assert protected[:2] == [p.read_bytes() for p in (private, live)]
    child(code="""
from tcode_agent.session import SessionEventStore as Events
assert Events.project("retired")["deleted"]
assert not Events.project("live")["deleted"]
""")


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


def test_chat_root_keeps_job_results_arriving_during_admission(reset, monkeypatch):
    from tcode_agent.server.chat_socket import _persist_chat_root

    async def scenario():
        sid = "race"
        await Manager.create(session_id=sid, workdir=str(reset), **OWNER)
        mutate = Manager.mutate

        async def deliver_then_save(session_id, apply, **kwargs):
            def deliver(root):
                root.title = "Renamed by user"
                root.metadata["goal_mode"] = {"status": "completed"}
                root.metadata["research_context"] = {"assets": ["delivered"]}
                root.add_message("assistant", "Job completed")

            await mutate(session_id, deliver, **OWNER)
            return await mutate(session_id, apply, **kwargs)

        monkeypatch.setattr(Manager, "mutate", deliver_then_save)
        await _persist_chat_root(sid, session={"model": "changed"}, workdir=str(reset),
                                 message="User request", owner=OWNER, selections={"wiki_context": {}})
        saved = Events.project(sid)["session"]
        assert saved["title"] == "Renamed by user"
        assert saved["messages"][-1]["content"] == "Job completed"
        assert saved["metadata"]["goal_mode"]["status"] == "completed"
        assert saved["metadata"]["research_context"]["assets"] == ["delivered"]
        assert saved["metadata"]["model"] == "changed"

    asyncio.run(scenario())


async def _socket_frames(payload, version, *, on_send=None):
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
        if on_send is not None and frame["type"] == "websocket.send":
            on_send(json.loads(frame["text"]))

    await chat_socket.websocket_chat(WebSocket(
        {"type": "websocket", "query_string": f"protocol_version={version}".encode()},
        receive, send,
    ))
    return frames


@pytest.mark.parametrize("state", ["cold", "live"])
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
        if state == "cold":
            await Manager.create(sid, title="not-public", workdir=str(reset), **OWNER)
            Manager._loaded = False
            Manager._sessions = {}
            assert await Manager.get(sid, user_id=other.user_id) is None
        if state == "live":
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
        if state == "cold":
            assert (await Manager.get(sid, **OWNER)).title == "not-public"
        else:
            assert await Manager.get(sid) is None

    asyncio.run(scenario())
