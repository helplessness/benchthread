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


def test_usage_scan_rechecks_each_owned_transcript_but_binds_each_folder_once(conversations, monkeypatch):
    owner, marker, reads, checks, sessions = conversations
    batches = []
    inspect = preflight.visible_ids

    def visible(ids):
        batches.append(set(ids))
        return inspect(ids)

    monkeypatch.setattr(preflight, "visible_ids", visible)
    listed = SessionManager.get_all_sync(**owner)
    assert "root" in listed and "leaf" in listed
    assert not {"deleted", "mixed", "hidden", "previous", "imported", "foreign"} & listed.keys()
    assert batches == [set(checks)] == [sessions.keys() - {"foreign"}]
    assert len(reads) == 1
    marker["generation"] = 4
    assert not SessionManager.get_all_sync(**owner)
    assert len(reads) == len(batches) == 2


def test_usage_scan_does_not_return_a_replaced_or_moved_row(conversations, monkeypatch):
    owner, _, _, _, sessions = conversations
    lookup = site_history.read_bindings

    def change(directories):
        result = lookup(directories)
        sessions.pop("root")
        sessions["leaf"].workdir = "/test/another"
        sessions["child"].user_id = "someone"
        return result

    monkeypatch.setattr(site_history, "read_bindings", change)
    listed = SessionManager.get_all_sync(**owner)
    assert "other0" in listed
    assert not {"root", "leaf", "child"} & listed.keys()


def test_web_list_projects_fresh_batched_runtime_and_receipts(tmp_path, monkeypatch):
    from tcode_agent.runtime import TaskRuntimeStore, task_runtime_db
    from tcode_agent.server import sessions_api
    from tcode_agent.session import notification_reads

    reads, opened = [], []
    seen = {}
    connection = task_runtime_db.connection

    def read(ids):
        reads.append(set(ids))
        return dict(seen)

    def track(workdir, **kwargs):
        if not kwargs.get("write"):
            opened.append(workdir)
        return connection(workdir, **kwargs)

    monkeypatch.setattr(site_history, "configured", lambda: True)
    monkeypatch.setattr(sessions_api, "_workdir_name_from_path", lambda path, _: Path(path).name)
    monkeypatch.setattr(sessions_api.ServerState, "get_workdir", lambda: str(tmp_path))
    monkeypatch.setattr(notification_reads, "read_receipts", read)
    monkeypatch.setattr(task_runtime_db, "connection", track)
    dirs = [str((tmp_path / name).resolve()) for name in ("red", "blue", "empty")]
    rows = []
    for sid, path in zip(("one", "two", "three", "four"), (dirs[0], dirs[1], dirs[0], dirs[2])):
        event = dict(id="notice", session_id=sid, identifier="exec-" + sid,
                     status="completed", delivery_status="delivered")
        rows.append(Session(id=sid, workdir=path, workspace_id=Path(path).name,
                            user_id="alice", tenant_id="lab",
                            metadata=dict(private_site="lab", async_completion_events=[event])))
    TaskRuntimeStore.record_event(runtime_id="job", runtime_kind="mcp_job", session_id="one",
                                  workdir=dirs[0], status="queued", metadata={"site_execution": "exec-one"})
    TaskRuntimeStore.record_event(runtime_id="tool", runtime_kind="agent_tool", session_id="two",
                                  workdir=dirs[1], status="waiting_external")
    # An ID from another tracker must not change the empty summary of "three".
    TaskRuntimeStore.record_event(runtime_id="other", runtime_kind="agent_tool", session_id="three",
                                  workdir=dirs[1], status="running")
    expected = [sessions_api._serialize_session_summary(row) for row in rows]
    opened.clear()
    reads.clear()
    projected = sessions_api._serialize_session_page(rows)
    assert projected == expected
    assert sorted(opened) == sorted(dirs)
    assert reads == [{row.id for row in rows}]
    assert projected[0]["task_runtime"]["counts"]["completed"] == 1
    assert projected[2]["task_runtime"]["active_total"] == 0
    assert not Path(dirs[-1]).exists()
    seen[("one", "notice")] = "2026-01-02T03:04:05Z"
    TaskRuntimeStore.record_event(runtime_id="tool", runtime_kind="agent_tool", session_id="two",
                                  workdir=dirs[1], status="failed")
    second = sessions_api._serialize_session_page(rows)
    assert [r["async_completion_unread_count"] for r in second] == [0, 1, 1, 1]
    assert second[1]["task_runtime"]["counts"]["failed"] == 1
    assert len(opened) == 6 and len(reads) == 2


def test_workbench_rechecks_one_binding_per_directory_not_per_chat(conversations, monkeypatch):
    from tcode_agent.server import workbench

    owner, marker, reads, _, sessions = conversations
    actor = SimpleNamespace(user=SimpleNamespace(**owner))
    state = {"status": "active", "generation": 3}
    monkeypatch.setattr(workbench, "current", lambda: SimpleNamespace(root="/test"))
    monkeypatch.setattr(workbench, "_verify", lambda user, selected: None)
    monkeypatch.setattr(workbench.workdirs, "list_user_workdir_entries",
                        lambda *args, **kwargs: [(Path("/test/team"), state)])
    rows = [s for s in sessions.values() if not s.parent_id]
    for name in ("mixed", "previous", "imported", "foreign"):
        sessions[name].parent_id = None
        rows.append(sessions[name])

    def project():
        (item,), deleted = workbench._index(actor, rows, False)
        assert not deleted
        return {s["session_id"] for s in item["sessions"]}

    expected = {"root"} | {f"other{i}" for i in range(50)}
    assert project() == expected
    assert len(reads) == 1
    sessions["other7"].metadata["source_grants"] = ["revoked"]
    assert project() == expected - {"other7"}
    # A second path that claims the same project cannot borrow its marker.
    scope = desktop_scope.scope
    sessions["other9"].workdir = "/test/moved"
    monkeypatch.setattr(desktop_scope, "scope", lambda path: dict(
        scope(path), generation=0 if path == "/test/moved" else marker["generation"]))
    assert project() == expected - {"other7", "other9"}
    marker["generation"] += 1
    assert project() == set()
    assert len(reads) == 6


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


def test_bell_skips_journals_for_read_events_without_trusting_unread_metadata(conversations, monkeypatch):
    owner, marker, _, checks, sessions = conversations
    seen = []
    main = threading.get_ident()
    unread = {"child", "mixed", "previous", "deleted", "foreign"}

    def receipts(ids):
        assert threading.get_ident() != main and "foreign" not in ids
        seen.append(set(ids))
        return {(sid, sid): "read" for sid in ids if sid not in unread}

    monkeypatch.setattr(async_completion, "read_receipts", receipts)
    def poll():
        return {r["id"] for r in asyncio.run(async_completion.list_completion_events(unread_only=True, **owner))}

    assert poll() == {"child"}
    assert len(seen) == 1 and "other1" in seen[0]
    assert "child" in checks and "other1" not in checks
    assert "read_at" not in sessions["other1"].metadata["async_completion_events"][0]
    sessions["other1"].metadata["async_completion_events"].append({"id":"new"})
    assert poll() == {"child", "new"}
    marker["generation"] = 4
    assert not poll()
    assert len(seen) == 3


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
    db.execute("CREATE TABLE session_display_messages(session_id,message_order,message_json)")
    db.execute("INSERT INTO session_display_messages VALUES ('other3',0,?)",
               (json.dumps({"metadata": {"source_access": "shared_read_only"}}),))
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
    assert not set(links).intersection({"other1", "other2", "other3", "foreign", "hidden", "deleted", "mixed",
                                       "previous", "imported"})
    monkeypatch.setattr(SessionManager, "_loaded", False)
    monkeypatch.setattr(async_completion.SessionSQLiteStore, "db_path", lambda: path)
    bell = asyncio.run(async_completion._notification_sessions(tenant_id="ten", user_id="member", workspace_id="team"))
    assert {s.id for s in bell} == set(links)
    assert len(opens) == len(reads) == 2
    with pytest.raises(desktop_scope.Unavailable):
        desktop_scope.session_record("other3")
    marker["generation"] = 4
    assert not _page_links(actor, jobs)
    assert len(opens) == 4 and len(reads) == 3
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


def test_site_get_rechecks_the_row_after_storage_wait(monkeypatch, conversations):
    owner, _, reads, _, sessions = conversations
    original = desktop_scope.scope
    main = threading.get_ident()
    entered, release = threading.Event(), threading.Event()

    def slow(directory):
        assert threading.get_ident() != main
        entered.set()
        assert release.wait(timeout=2)
        return original(directory)

    monkeypatch.setattr(desktop_scope, "scope", slow)

    async def exercise():
        read = asyncio.create_task(SessionManager.get("child", **owner))
        try:
            assert await asyncio.to_thread(entered.wait, 1)
            sessions["child"].metadata["share_id"] = "revoked"
        finally:
            release.set()
        assert await read is None
        assert reads

    asyncio.run(exercise())


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_http_reads_do_not_block_the_loop_or_send_revoked_content(monkeypatch, method):
    from tcode_agent.server import site_boundary as boundary, site_identity as identity
    from tcode_agent.maintenance import runtime

    main = threading.get_ident()
    calls, sent = [], []

    def admit(scope):
        calls.append(("admit", threading.get_ident()))
        return actor

    def check():
        assert identity.principal.get() is actor
        calls.append(("start", threading.get_ident()))

    def valid():
        assert identity.principal.get() is actor
        calls.append(("body", threading.get_ident()))
        return False

    actor = SimpleNamespace(user=object(), valid=valid, check=check)
    monkeypatch.setattr(boundary, "configured", lambda: True)
    monkeypatch.setattr(boundary, "_admit", admit)
    control = SimpleNamespace(lease=True)
    monkeypatch.setattr(runtime, "current", lambda: control)

    async def receive():
        return {"type": "http.request", "body": b"{}"}

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"private"})

    async def send(message):
        sent.append(message["type"])

    async def exercise():
        scope = dict(type="http", method=method, path="/api/sessions", headers=[], state={})
        before = identity.principal.get()
        with pytest.raises(ConnectionAbortedError):
            await boundary.SiteGate(app)(scope, receive, send)
        assert identity.principal.get() is before
        if method == "POST":
            assert not control.site_mutations.locked()

    asyncio.run(exercise())
    assert sent == ["http.response.start"]
    assert [phase for phase, _ in calls] == ["admit"] * (2 if method == "POST" else 1) + ["start", "body"]
    assert all(thread != main for _, thread in calls)


def test_optional_app_budget_wait_is_off_loop_and_still_enforced(monkeypatch):
    from fastapi import HTTPException
    from tcode_agent.server import mcp_apps_api as apps, server_discovery

    main = threading.get_ident()
    calls = []

    async def owned(request, sid):
        return object()

    def budget(request):
        calls.append(threading.get_ident())
        raise HTTPException(429)

    monkeypatch.setattr(server_discovery, "configured", lambda: True)
    monkeypatch.setattr(apps, "_owned_session", owned)
    monkeypatch.setattr(apps, "_station_viewer", budget)
    with pytest.raises(HTTPException) as error:
        asyncio.run(apps.access_job_app(apps.JobAppBody(session_id="sid", identifier="task", probe=True), object()))
    assert error.value.status_code == 429
    assert len(calls) == 1 and calls[0] != main


def test_page_directory_check_sees_new_transactions_and_quarantine(monkeypatch, tmp_path):
    from tcode_agent.session.events import SessionEventStore

    path = SessionEventStore.path_for("row", str(tmp_path))
    directory = path.parent
    scans = []
    scan = preflight.os.scandir

    def count(location):
        if Path(location) == directory:
            scans.append(location)
        return scan(location)

    monkeypatch.setattr(preflight.os, "scandir", count)
    ids = [f"item{i}" for i in range(50)]
    assert preflight.visible_ids(ids, str(tmp_path)) == ids
    assert len(scans) == 1

    def during_read():
        yield "first"
        (directory / "interrupted.jsonl.txn.tmp-1").touch()
        yield "interrupted"
        (directory / "editing.jsonl.abcd.tmp").touch()
        yield "editing"
        (directory / "pending.jsonl.txn").touch()
        yield "pending"
        yield "last"

    assert preflight.visible_ids(during_read(), str(tmp_path)) == ["first", "last"]
    for p in directory.iterdir():
        p.unlink()
    assert preflight.visible_ids(["interrupted", "editing", "pending", "last"], str(tmp_path)) == ["last"]
    assert preflight.visible_ids(["empty"], str(tmp_path / "missing")) == ["empty"]
    assert not (tmp_path / "missing").exists()


def test_site_wal_idle_handle_preserves_updates_and_releases_at_shutdown(tmp_path, monkeypatch):
    from contextlib import closing
    from tcode_agent import sqlite_runtime

    path = tmp_path / "sessions #1.sqlite"
    with sqlite_runtime.keep_wal_open(path):
        assert not path.exists()
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("CREATE TABLE events (n INTEGER)")
    with sqlite_runtime.keep_wal_open(path):
        with closing(sqlite3.connect(path, timeout=0)) as writer:
            assert writer.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
            assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    connections = []
    connect = sqlite_runtime.connect

    def track(*args, **kwargs):
        db = connect(*args, **kwargs)
        connections.append(db)
        return db

    monkeypatch.setattr(sqlite_runtime, "connect", track)
    sidecar = path.with_name(path.name + "-wal")
    with pytest.raises(RuntimeError, match="exit"):
        with sqlite_runtime.keep_wal_open(path):
            [held] = connections
            assert not held.in_transaction
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                held.execute("INSERT INTO events VALUES (0)")
            for n in (1, 2):
                with closing(sqlite3.connect(path, timeout=0)) as writer:
                    writer.execute("INSERT INTO events VALUES (?)", (n,))
                    writer.commit()
                assert sidecar.is_file()
                with closing(sqlite3.connect(path, timeout=0)) as other:
                    assert other.execute("SELECT count(*) FROM events").fetchone()[0] == n
                    assert other.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
            with closing(sqlite3.connect(path, timeout=0)) as writer:
                writer.execute("INSERT INTO events VALUES (3)")
                writer.commit()
            raise RuntimeError("exit")
    with pytest.raises(sqlite3.ProgrammingError):
        held.execute("SELECT 1")
    assert not sidecar.exists()
    with closing(sqlite3.connect(path)) as reader:
        assert reader.execute("SELECT sum(n) FROM events").fetchone()[0] == 6


def test_workspace_wal_lifetime_keeps_no_authorization_or_read_transaction(tmp_path, monkeypatch):
    from contextlib import closing
    from tcode_agent import sqlite_runtime
    from tcode_agent.server import server_discovery, workdirs

    root = str(tmp_path)
    monkeypatch.delenv("TCODE_WORKSPACE_STATE_DB", raising=False)
    monkeypatch.setattr(server_discovery, "configured", lambda: True)
    path = workdirs.workspace_state_db_path(root)
    with workdirs.keep_workspace_wal_open(root):
        assert not path.parent.exists()
    who = workdirs.WorkspaceContext("team", "member", "lab")
    workdirs.set_workspace_state(root, who, "active")
    connections = []
    connect = sqlite_runtime.connect

    def track(*args, **kwargs):
        db = connect(*args, **kwargs)
        connections.append(db)
        return db

    monkeypatch.setattr(sqlite_runtime, "connect", track)
    with workdirs.keep_workspace_wal_open(root):
        [held] = connections
        assert not held.in_transaction
        assert workdirs.workspace_state(root, who)["status"] == "active"
        workdirs.set_workspace_state(root, who, "deleted")
        assert workdirs.workspace_state(root, who)["status"] == "deleted"
        with closing(sqlite3.connect(path, timeout=0)) as writer:
            assert writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            held.execute("UPDATE workspace_states SET status='active'")
    with pytest.raises(sqlite3.ProgrammingError):
        held.execute("SELECT 1")
    assert workdirs.workspace_state(root, who)["status"] == "deleted"


def test_site_version_receipt_draft_and_attachment_use_live_wal_not_a_writer(tmp_path, monkeypatch, conversations):
    from tcode_agent.server import site_turns

    _, _, _, _, sessions = conversations
    session = sessions["root"]
    path = tmp_path / "history.sqlite"
    monkeypatch.setattr(site_turns.Store, "db_path", lambda: path)
    monkeypatch.setattr(site_turns.Store, "_connect", lambda: pytest.fail("read opened a writer"))
    writer = sqlite3.connect(path)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE site_text_draft(scope PRIMARY KEY, sid, revision, text)")
        version = site_turns.version(session)
        assert site_turns.draft(session)["text"] == ""
        assert site_turns.receipt(session, "unknown") == {"status": "not_found"}
        assert not site_turns.attachments(session, "missing")
        writer.execute("INSERT INTO site_text_draft(scope,sid,revision,text) VALUES (?, ?, 1, ?)",
                       (site_turns._scope(session), session.id, "draft"))
        writer.commit()
        assert Path(str(path) + "-wal").stat().st_size
        assert site_turns.draft(session)["text"] == "draft"
        assert site_turns.version(session) == version
    finally:
        writer.close()


def test_publication_page_rechecks_file_epoch_and_checks_every_grant(monkeypatch, tmp_path):
    from fastapi import HTTPException
    from tcode_agent.server import site_files as files
    files.sdk()
    from tcode_artifacts import space_http
    from tcode_artifacts.space import fingerprint

    epochs, reads = [], []
    epoch = "a"
    principal = SimpleNamespace(user=SimpleNamespace(tenant_id="ten", user_id="member"))

    def authority(service, tenant, user, actor, *, observe):
        assert observe and actor is principal and (tenant, user) == ("ten", "member")
        epochs.append(epoch)
        return "owner", epoch

    monkeypatch.setattr(files, "_service", lambda: "store")
    monkeypatch.setattr(files, "current", lambda: SimpleNamespace(root=tmp_path))
    monkeypatch.setattr(files, "site", lambda: SimpleNamespace(origin="url", instance="lab"))
    monkeypatch.setattr(files, "_authority", authority)
    monkeypatch.setattr(space_http, "observed_publication", lambda *args: reads.append(args[-3:]))
    grant = dict(service="store", scope=fingerprint("url", "lab", "ten", "member", "store"), authority=epoch)

    with files.publication_page(principal) as inspect:
        for n in range(25):
            inspect(dict(grant, id=n), n)
        for key in ("service", "scope", "authority"):
            with pytest.raises(HTTPException) as stale:
                inspect(dict(grant, id="bad", **{key: "wrong"}), 0)
            assert stale.value.status_code == 403
    assert epochs == ["a", "a"]
    assert reads == [(i, "a", i) for i in range(25)]
    with pytest.raises(HTTPException) as revoked:
        with files.publication_page(principal) as inspect:
            inspect(dict(grant, id="first"), 1)
            epoch = "b"
    assert revoked.value.status_code == 403
    with pytest.raises(HTTPException):
        files.inspect_output(principal, dict(grant, id="stale"), 2)
    assert len(reads) == 26
