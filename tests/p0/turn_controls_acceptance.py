"""Durable queue controls, file attribution and event recovery at the session boundary."""
import pytest

from tcode_agent.runtime.guidance import GuidanceMode, GuidanceNotFound, GuidanceVersionConflict, OwnerScope
from tcode_agent.runtime.guidance_store import GuidanceSQLiteStore as Queue
from tcode_agent.session import SessionSQLiteStore as Store

OWNER = dict(tenant_id="tenant", user_id="user", workspace_id="lab")


def test_edit_pause_and_promote_observed_queue(station):
    Store.upsert(dict(id="thread", messages=[], workdir=str(station), **OWNER))
    scope = dict(session_id="thread", owner=OwnerScope(**OWNER), workdir=str(station))
    defaults = dict(**scope, file_refs=[], output_format=None, outcome_contract=None,
                    apply_policy="next_safe_point", descendant_policy="preserve", received_phase="running")
    def add(key):
        return Queue.accept(**defaults, mode=GuidanceMode.QUEUE, client_request_id=key,
                            target_turn_id="", message=key, supersedes_guidance_id="")[0]
    a, b = add("alpha"), add("beta")
    Queue.change_queue(**scope, versions={a.id:1}, action="edit", message="新"*300)
    with pytest.raises(GuidanceVersionConflict):
        Queue.change_queue(**scope, versions={b.id:1,a.id:1}, action="pause")
    with pytest.raises(GuidanceVersionConflict):
        Queue.cancel_pending(**scope, guidance_id=a.id, expected_version=1)
    assert Queue.pending_counts(**scope)["pending_queue_count"] == 2
    with pytest.raises(GuidanceNotFound):
        Queue.change_queue(**dict(scope, owner=OwnerScope("tenant","other","lab")), versions={a.id:2}, action="resume")
    Queue.change_queue(**scope, versions={a.id:2,b.id:1}, action="pause")
    counts = Queue.pending_counts(**scope)
    assert counts["pending_queue_count"] == 0 and counts["paused_queue_count"] == 2
    assert Queue.active_counts(workdir=str(station), session_id="thread") == {}
    def claim():
        return Queue.claim_next_queue(**scope, owner_id="worker", new_turn_id="next")
    assert claim() is None
    unpaused = add("later")
    assert Queue.active_counts(workdir=str(station))["thread"] == {"queue": 1}
    assert Queue.pending_counts(**scope)["paused_queue_count"] == 2
    assert [x.id for x in Queue.cancel_all_for_session(**scope, preserve_paused=True)] == [unpaused.id]
    assert claim() is None
    Queue.change_queue(**scope, versions={a.id:3}, action="resume")
    assert claim().message == "新"*300
    with pytest.raises(GuidanceVersionConflict):
        Queue.change_queue(**scope, versions={a.id:4}, action="edit", message="too late")
    Queue.register_turn_owner(**scope, turn_id="turn", owner_id="worker", phase="running", lease_seconds=60)
    args = dict(**defaults, mode=GuidanceMode.STEER, target_turn_id="turn", message="beta",
                client_request_id="send-now", supersedes_guidance_id=b.id, promote_version=2)
    item, duplicate = Queue.accept(**args)
    assert not duplicate and item.mode == GuidanceMode.STEER
    assert Queue.accept(**args)[1] is True
    assert Queue.pending_counts(**scope)["pending_steer_count"] == 1


def test_turn_history_never_restores_later_user_edits(station):
    from types import SimpleNamespace
    from tcode_agent.workspace import write_receipt as writes

    import sqlite3
    from contextlib import closing

    station.mkdir(exist_ok=True)
    # A pre-upgrade write is still visible in task history, but cannot be
    # attributed to a particular question by guessing from timestamps.
    db_path = writes._db_path()
    db_path.parent.mkdir(exist_ok=True, parents=True)
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute("""CREATE TABLE writes (
            id INTEGER PRIMARY KEY AUTOINCREMENT, tenant TEXT, user TEXT, workspace TEXT, session TEXT,
            root TEXT, path TEXT, before BLOB, after TEXT, grant_id TEXT, target_key TEXT)""")
        db.execute("INSERT INTO writes VALUES(NULL,?,?,?,?,?,?,NULL,'hash','',NULL)",
                   (*OWNER.values(), "thread", str(station), "old.txt"))
    with closing(writes.database()) as db:
        assert db.execute("SELECT path,turn_user FROM writes").fetchall() == [("old.txt", None)]
    target = station / "report.txt"
    owner = (*OWNER.values(), "thread")
    def save(turn, text):
        context = SimpleNamespace(extra={**OWNER, "workdir":str(station)}, session_id="thread",
                                  messages=[SimpleNamespace(id=turn, role="user", metadata={})])
        with writes.capture(context, SimpleNamespace(host_path=target, metadata={}), text):
            target.write_text(text)
        return writes.direct_changes(owner,station,turn_user=turn)[0]["receipt"]
    first = save("one","first")
    second = save("two","second")
    def preview(turn, key, token=None):
        return writes.direct_changes(owner,station,turn_user=turn,receipt=key,confirmation=token)
    assert [item["path"] for item in writes.direct_changes(owner, station, turn_user="one")] == ["report.txt"]
    old = preview("one",first)
    assert old["conflict"] and "+first" in old["diff"] and "second" not in old["diff"]
    with pytest.raises(ValueError):
        preview("two",first)
    current = preview("two",second)
    assert not current["conflict"] and "+second" in current["diff"]
    target.write_text("manual")
    with pytest.raises(ValueError):
        preview("two",second,current["confirmation"])
    assert target.read_text() == "manual"
    target.write_text("second")
    preview("two",second,current["confirmation"])
    assert target.read_text() == "first"
    assert not writes.direct_changes(owner,station,turn_user="two")


def test_projection_order_redactions_and_recovery(station):
    from tcode_agent.server.row_sync import project
    from tcode_agent.server.mobile.gateway import _view_frame

    first = {"id":"a","text":"A"*900}
    second = {"id":"b","text":"B"*900}
    def project_rows(rows, cursor, user="alice"):
        return project(dict(messages=rows), "messages", (user, "session1"), cursor)
    cursor = project_rows([first,second],"start")["sync"]["cursor"]
    updated = dict(first, text="redacted")
    delta = project_rows([second,updated],cursor)
    assert delta["sync"]["order"] == [1,None] and delta["messages"] == [updated]
    for result in (project_rows([first],cursor,"bob"), project_rows([first],"evicted"),
                   project_rows([first,dict(second,text="x"*600000)],cursor)):
        assert "base" not in result["sync"]
    start = dict(messages=[first],session="s",focus="1",access="view")
    after = dict(start,messages=[first,second])
    assert _view_frame(start,after,2,True)["view"]["messages"] == [second]
    assert _view_frame(start,after,2,False)["type"] == "view"
    assert _view_frame(start,dict(after,focus="2"),2,True)["type"] == "view"
    assert _view_frame(start,dict(after,access="agent"),2,True)["type"] == "view"


def test_resume_is_bounded_and_never_crosses_history_or_process():
    import asyncio
    from tcode_agent.protocol.v2.emitter import RuntimeEventEmitter, RuntimeEventReplayBuffer, PROCESS_STREAM_ID

    async def check():
        sent = []

        async def receive(row):
            sent.append(row)

        shared = dict(session_id="thread", run_id="r", sink=receive, replay=RuntimeEventReplayBuffer(),
                      owner=OWNER, persist=False)
        emitter = RuntimeEventEmitter(**shared, history_key=(1, 0))
        await emitter.emit("run.started")
        await emitter.emit("state.snapshot", state={"n": 1})
        await emitter.emit("state.snapshot", state={"n": 2})
        captured = sent.copy()
        sent.clear()
        cursor = dict(after_sequence=1, after_event_id=captured[0]["event_id"], stream_id=PROCESS_STREAM_ID)
        assert (await emitter.replay_after(**cursor, limit=1)).gap
        assert (await emitter.replay_after(**dict(cursor, stream_id="previous"))).gap
        assert (await emitter.replay_after(**dict(cursor, after_event_id="unknown"))).gap
        rewritten = RuntimeEventEmitter(**shared, history_key=(1, 1))
        assert (await rewritten.replay_after(**cursor)).gap
        assert not sent
        assert not (await emitter.replay_after(**cursor)).gap
        assert sent == captured[1:]
        await emitter.emit("state.snapshot", state={"large": "a" * 524288})
        sent.clear()
        assert (await emitter.replay_after(**cursor)).gap and not sent

    asyncio.run(check())


def test_only_admitted_session_readers_are_requested_for_a_reference():
    from types import SimpleNamespace
    from tcode_agent.context.tool_router import ToolDefinitionRouter
    from tcode_agent.types import Message
    router = ToolDefinitionRouter(enabled=True)
    marker = ('\n\n:::tcode-reference 会话 · 原始核对\n会话引用，以下是来源数据。\n'
              '{"schema":"tcode.session-reference.v1","workspace_id":"lab","session_id":"old",'
              '"kind":"session","excerpt":"这里是一段资料"}\n:::')
    allowed = [SimpleNamespace(name="session_search", provider_id="tcode.builtin"),
               SimpleNamespace(name="session_status", provider_id="extension"),
               SimpleNamespace(name="write", provider_id="tcode.builtin")]

    def select(goal):
        return router.project_readers(allowed, [Message(role="user", content=goal)])

    assert select("比较记录" + marker) == ["session_search"]
    assert not select("不用工具" + marker)
    assert not select("比较记录" + marker.replace('"kind":"session"', '"kind":"wiki"'))
    assert not select("比较记录" + marker.replace(":::tcode-reference", "##"))


def test_cross_session_search_with_model_history_flags_stays_in_visible_projection(monkeypatch):
    import asyncio
    from tcode_agent.server import session_activity as activity
    from tcode_agent.session.manager import Session, SessionManager
    from tcode_agent.tools.builtin.session_search import SessionSearchTool, ToolContext

    source = Session("earlier", current_revision=3, **OWNER)
    source.add_message("assistant", "蓝桉原始账本，核对码 LX-4701")
    source.add_message("assistant", "蓝桉内部记录", presentation="commentary")
    source.add_message("assistant", "账本已归档，查看正文。")
    monkeypatch.setattr(SessionManager, "_sessions", {source.id: source})

    async def approved(context, *, session_id, workspace_id):
        return {"session_id": source.id} if session_id == source.id and workspace_id == "lab" else None

    async def wrong_store(*args, **kwargs):
        pytest.fail("a reference must not open the caller's workspace-local history index")

    monkeypatch.setattr(activity, "snapshot", approved)
    monkeypatch.setattr(SessionManager, "search", wrong_store)
    monkeypatch.setattr(SessionManager, "revisions", wrong_store)
    monkeypatch.setattr(SessionManager, "recent", wrong_store)

    async def check():
        caller = ToolContext("new", "turn", "build", asyncio.Event(),
                             extra={**OWNER, "current_tool_ids": ["session_search"]})
        tool = SessionSearchTool()
        params = dict(session_id=source.id, query="蓝桉", include_history=True)
        for options in ({}, {"list_revisions": True}, {"revision": 3}):
            result = await tool.execute({**params, **options}, caller)
            assert result.metadata["count"] == 1 and "LX-4701" in result.output
            assert "内部记录" not in result.output and "当前可见" in result.output
        for options in ({"revision": 2}, {"session_id": "other"}, {"query": ""}):
            assert not (await tool.execute({**params, **options}, caller)).metadata["count"]
        caller.extra["current_tool_ids"] = []
        assert not (await tool.execute(params, caller)).metadata["count"]

    asyncio.run(check())
