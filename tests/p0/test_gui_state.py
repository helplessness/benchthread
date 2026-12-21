"""A GUI checkpoint must survive a cold restart and must never authorize a replay."""

import asyncio
import os
from types import SimpleNamespace

import pytest

from tcode_agent.harness.engine import AgentHarnessEngine
from tcode_agent.session import (
    SessionEventIntegrityError,
    SessionEventStore as Events,
    SessionManager as Manager,
    SessionSQLiteStore as Store,
    events,
    preflight,
    store_sqlite,
)


def save(title="first"):
    return Events.record_snapshot(
        "gui", snapshot={"id": "gui", "title": title, "messages": []},
        owner={"user_id": "alice"},
    )


def test_verified_history_is_private_and_recovery_always_verifies_every_row(station, monkeypatch):
    save()
    save()["payload"]["session"]["title"] = "poison"
    Events.list("gui")[0]["payload"]["session"]["title"] = "poison"
    rows = []
    verify = Events._verify_records

    def spy(events, sid, prefix):
        rows.append((prefix, len(events)))
        verify(events, sid, prefix)

    monkeypatch.setattr(Events, "_verify_records", staticmethod(spy))
    assert save()["payload"]["session"]["title"] == "first"
    save("second")
    preflight.check("gui", creating=True)
    assert rows == [(1, 1), (1, 1), (1, 2)]
    assert Events.project("gui")["session"]["title"] == "second"
    assert rows[-1] == (0, 2)


@pytest.mark.parametrize("fault", ["same_size", "journal", "transaction", "owner", "gap"])
def test_changed_history_blocks_next_gui_write(station, fault):
    save()
    preflight.check("gui", creating=True)
    path = Events.path_for("gui")
    if fault == "same_size":
        stat = path.stat()
        path.write_bytes(path.read_bytes().replace(b"first", b"other"))
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    elif fault == "journal":
        path.with_suffix(".jsonl.txn").write_bytes(b"pending")
    else:
        event = Events.list("gui")[0]
        event["sequence"] += 2 if fault == "gap" else 1
        if fault != "transaction":
            event["transaction_id"] = "other"
        if fault == "owner":
            event["owner"]["user_id"] = "other"
        event["checksum"] = Events._checksum(event)
        with path.open("ab") as out:
            out.write(Events._json_bytes(event) + b"\n")
    before = path.read_bytes()
    with pytest.raises(SessionEventIntegrityError):
        save("after")
    assert path.read_bytes() == before


@pytest.mark.parametrize("tool", ["computer_observe", "task", "task_wait"])
def test_gui_revision_reuses_exact_search_document_only(station, monkeypatch, tool):
    connects, indexed = [], []
    connect, index = Store._connect, store_sqlite._build_message_search_document

    def writer(workdir):
        connects.append(workdir)
        return connect(workdir)

    def document(message):
        indexed.append(message["role"])
        return index(message)

    monkeypatch.setattr(Store, "_connect", staticmethod(writer))
    monkeypatch.setattr(store_sqlite, "_build_message_search_document", document)
    call = {"tool_name": tool, "output": "sheet January"}
    snapshot = {"id": "gui", "messages": [{"role": "tool", "content": "verified", "tool_calls": [call]}]}
    assert Store.upsert(snapshot) == 1
    assert Store.upsert(snapshot) == 1
    snapshot["messages"].append({"role": "user", "content": "next"})
    assert Store.upsert(snapshot) == 2
    assert indexed.count("tool") == 1
    call["output"] = "sheet October"
    assert Store.upsert(snapshot) == 3
    assert indexed.count("tool") == 2
    assert len(connects) == 4
    assert Store.get("gui")["messages"][0]["tool_calls"][0] == call


def test_model_receipts_and_multi_megabyte_history_share_one_bounded_budget(station, monkeypatch):
    from collections import OrderedDict

    heads = OrderedDict()
    monkeypatch.setattr(events, "_WRITE_HEADS", heads)
    for sid in ("first", "second"):
        snapshot = {"id": sid, "messages": [{"role": "tool", "content": "x" * 2_200_000}]}
        Events.record_snapshot(sid, snapshot=snapshot, related_events=[
            {"event_type": "model.call", "payload": {"status": state}}
            for state in ("started", "completed")
        ])
        preflight.check(sid, creating=True)
        assert list(heads) == [(Events.path_for(sid).absolute(), sid)]
        assert sum(len(raw) for raw, _ in heads.values()) <= events._HEAD_BYTES
    path = Events.path_for("second")
    path.write_bytes(path.read_bytes().replace(b"started", b"changed"))
    with pytest.raises(SessionEventIntegrityError):
        Events.record_snapshot("second", snapshot=snapshot)


def test_write_rechecks_exact_bytes_when_an_outside_writer_ignores_the_lock(station, monkeypatch):
    save()
    path = Events.path_for("gui")
    append = Events._append_batch
    changed = path.read_bytes().replace(b"first", b"other")

    def replace_then_append(**kwargs):
        path.write_bytes(changed)
        return append(**kwargs)

    monkeypatch.setattr(Events, "_append_batch", staticmethod(replace_then_append))
    with pytest.raises(SessionEventIntegrityError, match="changed_before_append"):
        save("second")
    assert path.read_bytes() == changed
    assert not path.with_suffix(".jsonl.txn").exists()


def test_cold_history_archive_and_oversized_log_do_not_reuse_live_writer_data(station, monkeypatch):
    from collections import OrderedDict

    heads = OrderedDict()
    monkeypatch.setattr(events, "_WRITE_HEADS", heads)
    monkeypatch.setattr(events, "_HEAD_LIMIT", 1)
    save()
    preflight.check("gui")
    assert not heads
    save()
    assert len(heads) == 1
    other = str(station / "another")
    other_data = {"id": "gui", "title": "other", "messages": []}
    Events.record_snapshot("gui", snapshot=other_data, workdir=other)
    preflight.check("gui", other, creating=True)
    assert list(heads) == [(Events.path_for("gui", workdir=other).absolute(), "gui")]
    assert Events.project("gui", workdir=other)["session"] == other_data
    Events.compact("gui", snapshot=other_data, workdir=other)
    preflight.check("gui", other, creating=True)
    assert not heads
    save()
    monkeypatch.setattr(events, "_HEAD_BYTES", 1)
    save("next")
    assert not heads
    assert Events.project("gui")["session"]["title"] == "next"


@pytest.mark.parametrize("state", ["executing_tool", "tool_result_recorded"])
@pytest.mark.parametrize("fault", ["missing", "io"])
def test_no_next_gui_action_without_checkpoint(station, monkeypatch, state, fault):
    session = SimpleNamespace(id="gui", metadata={})
    agent = SimpleNamespace(session_id=session.id, messages=[], _existing_session=session,
                            _current_time=lambda: 1, agent_info=SimpleNamespace(name="build"))
    engine = AgentHarnessEngine(agent)
    engine._gui_plan = SimpleNamespace(pending={"receipt": object()})

    async def broken(*args, **kwargs):
        if fault == "io":
            raise OSError("disk full")
        return False

    monkeypatch.setattr(Manager, "update", staticmethod(broken))
    with pytest.raises(RuntimeError, match="恢复点"):
        asyncio.run(engine._persist_turn_state(turn_id="turn", state=state))


_BOOT = """
import asyncio, os, time, uuid
from types import SimpleNamespace as NS
from tcode_agent.config.manager import ConfigManager
from tcode_agent.harness.engine import AgentHarnessEngine
from tcode_agent.session import SessionManager as Manager, SessionEventStore as Events
from tcode_agent.types import Message, ToolCall, ToolState

wd = os.environ['TCODE_WORKDIR']
ConfigManager.load(wd)
def engine(s):
    return AgentHarnessEngine(NS(
        session_id=s.id, agent_info=NS(name='build'), _existing_session=s,
        messages=list(s.messages), workdir=wd, _guidance_port=None,
        _current_time=lambda: round(time.time()*1000), _generate_id=lambda: str(uuid.uuid4()),
    ))
"""


def test_cold_restart_keeps_receipt_and_interrupts_only_unconfirmed_lane(child):
    child(code=_BOOT + """
async def run():
    e = engine(await Manager.create(session_id='gui', workdir=wd, agent_name='build'))
    calls = [ToolCall(name, str(i), {}, state=ToolState.RUNNING)
             for i, name in enumerate(['browser', 'computer_element_action'])]
    e._gui_plan = NS(pending={c.call_id: c for c in calls})
    e.agent.messages = [Message(role='user', id='u', content='核对两处数据'),
                        Message(role='assistant', id='a', content='', tool_calls=calls)]
    stamp = dict(turn_id="wave", user_message_id='u', assistant_message_id='a', pending_tool_calls=calls)
    await e._persist_turn_state(**stamp, state='executing_tool')
    calls[0].state, calls[0].output = ToolState.COMPLETED, 'verified title'
    e.agent.messages.append(Message(role='tool', id='r', parent_id='a', content=calls[0].output,
                                    tool_calls=[calls[0]]))
    await e._persist_turn_state(**stamp, state='tool_result_recorded')
    os._exit(37)
asyncio.run(run())
""", expect=37)
    child(code=_BOOT + """
async def run():
    assert Events.project('gui')['active_turn']['state'] == 'tool_result_recorded'
    e = engine(await Manager.get('gui', agent_snapshot=True))
    await e._recover_incomplete_turn_if_needed()
    await e._recover_incomplete_turn_if_needed()
    result = Events.project('gui')
    assert not result['active_turn'] and result['last_turn']['state'] == 'interrupted'
    receipts = [m['tool_calls'][0] for m in result['session']['messages'] if m['role'] == 'tool']
    assert [(c['call_id'], c['state']) for c in receipts] == [('0', 'completed'), ('1', 'interrupted')]
    assert receipts[0]['output'] == 'verified title'
    assert receipts[1]['metadata']['side_effect_state'] == 'possible'
asyncio.run(run())
""")
