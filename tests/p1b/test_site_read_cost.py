"""Bound expensive site reads by relevant rows. No machine-dependent latency limits."""
import asyncio
import json
import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from tcode_agent import desktop_scope
from tcode_agent.runtime import async_completion
from tcode_agent.server import site_history
from tcode_agent.session import preflight
from tcode_agent.session.manager import Session, SessionManager


@pytest.fixture
def conversations(monkeypatch):
    owner = dict(tenant_id="ten", user_id="member", workspace_id="team")
    marker = dict(**owner, generation=3, instance="lab")
    reads, checks = [], []
    sessions = {}

    def create(sid, parent=None, *, user="member", **meta):
        metadata = dict(private_site="lab", workspace_generation=3, async_completion_events=[{"id": sid}])
        metadata.update(meta)
        session = Session(id=sid, parent_id=parent, workdir="/test/team", tenant_id="ten",
                          user_id=user, workspace_id="team", metadata=metadata)
        sessions[sid] = session
        return session

    def scope(path):
        reads.append((path, threading.get_ident()))
        return dict(marker)

    def visible(sid):
        checks.append(sid)
        return sid != "deleted"

    monkeypatch.setenv("TCODE_SITE_ORIGIN", "https://site.example.test")
    monkeypatch.setattr(site_history, "configured", lambda: True)
    monkeypatch.setattr(SessionManager, "_sessions", sessions)
    monkeypatch.setattr(SessionManager, "_loaded", True)
    monkeypatch.setattr(SessionManager, "_lock", None)
    monkeypatch.setattr(desktop_scope, "scope", scope)
    monkeypatch.setattr(desktop_scope, "local", lambda: False)
    monkeypatch.setattr(preflight, "visible", visible)
    for n in range(50):
        create(f"other{n}")
    create("root")
    create("child", "root")
    create("leaf", "child")
    create("side", "root", side_question=True)
    create("hidden", "root", source_grants=["gone"])
    create("hidden-child", "hidden")
    create("deleted", "root")
    create("deleted-child", "deleted")
    create("foreign", "root", user="someone")
    create("previous", "root", workspace_generation=2)
    create("imported", "root", private_site="another")
    create("mixed", "root").display_messages = [{"metadata": {"source_access": "shared_read_only"}}]
    return owner, marker, reads, checks, sessions


def test_chat_status_only_visits_reachable_children(conversations):
    _, _, reads, checks, sessions = conversations
    sessions["root"].parent_id = "leaf"
    assert SessionManager.descendant_ids_sync("root") == ["child", "leaf"]
    assert not set(checks).intersection({"root", "hidden-child", "deleted-child", "other0"})
    reads.clear()
    checks.clear()
    assert SessionManager.descendant_ids_sync("other2") == []
    assert not reads and not checks


def test_parent_filter_precedes_journal_and_scope(conversations):
    owner, marker, reads, checks, _ = conversations
    main = threading.get_ident()

    async def run():
        assert {s.id for s in await SessionManager.list(parent_id="root", **owner)} == {"side", "child"}
        assert len(reads) == 1 and reads[0][1] != main
        assert not set(checks).intersection({"other0", "leaf", "root", "foreign"})
        marker["generation"] = 4
        assert not await SessionManager.list(parent_id="root", **owner)
        assert len(reads) == 2

    asyncio.run(run())


def test_bell_checks_one_workspace_per_read_and_never_reuses_authority(conversations):
    owner, marker, reads, _, sessions = conversations
    main = threading.get_ident()

    async def read():
        return {s.id for s in await async_completion._notification_sessions(**owner)}

    async def run():
        first = await read()
        assert "child" in first and "other1" in first
        assert not first.intersection({"mixed", "hidden", "imported", "foreign", "previous", "deleted"})
        assert len(reads) == 1 and reads[0][1] != main
        sessions["child"].metadata["share_id"] = "revoked"
        assert "child" not in await read()
        marker["user_id"] = "someone"
        assert not await read()
        assert len(reads) == 3

    asyncio.run(run())


def test_loaded_notifications_do_not_return_sessions_removed_during_read(conversations, monkeypatch):
    owner, _, _, _, sessions = conversations
    entered, resume = threading.Event(), threading.Event()
    original = desktop_scope.scope

    def waiting(path):
        entered.set()
        assert resume.wait(timeout=2)
        return original(path)

    monkeypatch.setattr(desktop_scope, "scope", waiting)

    async def run():
        task = asyncio.create_task(async_completion._notification_sessions("child", **owner))
        assert await asyncio.to_thread(entered.wait, 2)
        sessions.pop("child")
        resume.set()
        assert not await task

    asyncio.run(run())


def test_page_reads_one_snapshot_and_rechecks_ownership(tmp_path, monkeypatch, conversations):
    from tcode_agent.server.compute.sessions import _page_links
    _, marker, reads, _, sessions = conversations
    actor = SimpleNamespace(device=None, check=lambda: SimpleNamespace(tenant_id="ten", user_id="member"))
    monkeypatch.setattr(desktop_scope, "identity", lambda: (tmp_path, "lab"))
    monkeypatch.setattr(desktop_scope, "_subject", lambda instance: ("ten", "member"))
    monkeypatch.setattr(preflight, "visible", lambda sid, root: sid != "deleted")
    path = tmp_path / ".tcode" / "sessions.sqlite"
    path.parent.mkdir()
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE sessions(id PRIMARY KEY,workdir,workspace_id,metadata_json,parent_id,"
               "display_messages_json,current_revision,tenant_id,user_id)")
    db.execute("CREATE TABLE messages(session_id,session_revision,message_json)")
    for sid, row in sessions.items():
        db.execute("INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?,?)", (
            sid, row.workdir, row.workspace_id, json.dumps(row.metadata), row.parent_id,
            json.dumps(row.display_messages), 2, row.tenant_id, row.user_id))
    for sid, revision in [("other0", 1), ("other1", 2)]:
        db.execute("INSERT INTO messages VALUES (?,?,?)", (
            sid, revision, json.dumps({"metadata": {"source_access": "shared_read_only"}})))
    db.execute("UPDATE sessions SET metadata_json='?' WHERE id='other2'")
    db.commit()
    db.close()
    opens = []
    connect = desktop_scope.sqlite_connect

    def counted(*args, **kw):
        opens.append(args)
        return connect(*args, **kw)

    monkeypatch.setattr(desktop_scope, "sqlite_connect", counted)
    jobs = [dict(session=dict(session_id=sid, workspace_id="team", generation=3)) for sid in sessions]
    links = _page_links(actor, jobs + jobs[:3] + [{"session": None}])
    assert len(opens) == len(reads) == 1
    assert links["other0"] == jobs[0]["session"]
    assert not set(links).intersection({"other1", "other2", "foreign", "hidden", "deleted", "mixed",
                                       "previous", "imported"})
    marker["generation"] = 4
    assert not _page_links(actor, jobs)
    assert len(opens) == len(reads) == 2
    with pytest.raises(desktop_scope.Unavailable):
        desktop_scope.session_record("other0")


def test_repeat_validation_never_reuses_policy_token_or_mutable_schemas(monkeypatch):
    from uuid import uuid4
    from tcode_agent.server.compute import catalog

    path = Path(__file__).resolve().parents[2] / "examples/third_party_mcp/json-async/plugin/async-targets.json"
    raw = json.loads(path.read_text(encoding="utf8"))
    tool = raw["targets"][0]["tools"][0]
    tool["summary"] = str(uuid4())
    entry = dict(id="numbers", revision="r1", instance="local-1", plugin_target="sum",
                 tool="sum_numbers", members={"ten": ["member"]}, url="http://127.0.0.1:10101/mcp")
    validations = []
    validate = catalog._schema

    def counted(schema):
        validations.append(schema)
        return validate(schema)

    monkeypatch.setattr(catalog, "_schema", counted)
    one = catalog._entry(entry, declaration=json.loads(json.dumps(raw)), bearer="first")
    assert one.permits(("lab", "ten", "member"), "")
    one.info["input_schema"].clear()
    two = catalog._entry(dict(entry, members={}, paused=True), declaration=raw, bearer="next")
    assert not two.permits(("lab", "ten", "member"), "") and not two.accepting
    assert two.credential() == "next" and two.info["input_schema"]["type"] == "object"
    assert len(validations) == 1
    tool["inputSchema"]["properties"]["numbers"]["$ref"] = "#"
    for _ in range(2):
        with pytest.raises(ValueError, match="内联"):
            catalog._entry(entry, declaration=raw)
    assert len(validations) == 3
