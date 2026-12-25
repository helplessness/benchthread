"""P2. Real local admission, private draft trigger, turn projection and tool executor."""
import asyncio
import json
import sys
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException, Response

from test_drafts import page, seed, read, change, _hash, claim
from tcode_agent.providers import site
from tcode_agent.server import desktop_inference as api, inference_turn as turns
from tcode_agent.server import desktop_permissions
from tcode_agent.server.state import ServerState
from tcode_agent.session.manager import SessionManager

RUN = asyncio.run
TARGET = dict(ref="site:" + "a" * 64, id="local/qwen", name="Qwen", origin="https://lab.test", tools=True,
              inputs=["text", "png"], version="sha256:"+"1"*64)
SCOPE = dict(workspace_id="demo", session_id="same")


@pytest.fixture
def desktop_turn(desktop, monkeypatch):
    with desktop() as (root, owner, control):
        if sys.platform == "darwin":
            from tcode_agent.runtime.sandbox.macos_native import probe
            assert probe()
            monkeypatch.setenv("TCODE_DESKTOP_NATIVE_READY", "1")
            monkeypatch.setenv("TCODE_SANDBOX_BACKEND", "macos-seatbelt")
        monkeypatch.setattr(ServerState, "_workdir", str(root))
        for name, value in [("_loaded", False), ("_sessions", {}), ("_lock", None)]:
            monkeypatch.setattr(SessionManager, name, value)
        seed(root, owner, messages=[dict(role="user", id="private", content="K06-NO"),
                                    dict(role="user", id="share", content="K06-YES")])
        request = page(owner)
        p = SimpleNamespace(owner=owner, req=request, root=root, sent=[], events=[], approvals=[], allow="once",
                            path=root/"workdirs"/owner.tenant_id/owner.user_id/"demo",
                            stale=False, tool=True, closed=False)

        async def channel(action, *, rid=None, target=None, body=None, frame=None, signature=None):
            if action == "models":
                return [{"models": [TARGET]}]
            assert target == TARGET
            if action == "check":
                if p.stale:
                    raise site.InferenceError("authorization_revoked")
                return True
            if action == "authorize":
                assert signature.startswith("sha256:") and not body
                if hasattr(p, "issued"):
                    p.issued()
                return {"prior": False}
            if action == "status":
                return {"status": "completed"}
            assert action == "send"
            p.sent.append(body)
            if hasattr(p, "during_inference"):
                p.during_inference()
            await frame(dict(type="accepted", seq=1, inference_id=rid))
            if hasattr(p, "error"):
                await frame(dict(type="error", reason_code=p.error, seq=2, inference_id=rid))
            if p.tool:
                await frame(dict(type="suggestions", seq=2, inference_id=rid, calls=[
                    dict(id="first", function=dict(name="write",
                         arguments=json.dumps(dict(content="K06-REPORT", filePath="report.md"))))]))
            else:
                await frame(dict(type="text", text="response", seq=2, inference_id=rid))
            if getattr(p, "drop", False):
                return {"prior": False}
            await frame(dict(type="end", finish_reason="tool_calls" if p.tool else "stop", seq=3, inference_id=rid))
            return {"prior": False}

        async def capture(event):
            p.events.append(event)
            if event["type"] == "permission":
                p.approvals.append(event)
                if hasattr(p, "before"):
                    p.before()
                ServerState.resolve_permission_future("same", event["request_id"], p.allow)

        p.ws = SimpleNamespace(send_json=capture)
        monkeypatch.setattr(site, "call", channel)
        monkeypatch.setattr(site, "available", lambda: True)
        p.props = api.Choice(**SCOPE, epoch="", ref=TARGET["ref"])
        p.choice = RUN(api.select(request, p.props, Response()))
        p.rid = uuid4().hex
        p.text = "请把数据整理成文字报告"
        p.preview = api.Preview(**SCOPE, ref=TARGET["ref"], epoch=p.choice["epoch"], request_id=p.rid,
                                message=p.text, selection=dict(text=p.text, files=[], history=["share"], reports=True))
        yield p


def approval(p):
    p.approved = RUN(api.preview(p.req, p.preview, Response()))["approval"]
    saved = change(p.req, read(p.req), "save", text=p.text)
    p.pending = change(p.req, saved, "prepare", text=p.text, digest=_hash(p.text), request_id=p.rid, kind="chat")
    p.payload = dict(site_turn=p.approved.model_dump(), message=p.text, desktop_draft=saved["context"])


def execute(p):
    async def operation():
        plan = await api.prepare(p.req, p.owner, "same", p.payload, p.rid, TARGET["ref"], "tcode-native")
        mid = claim(p.req, p.owner, "same", p.rid, p.payload["desktop_draft"], p.text)
        await turns.run(plan, mid, p.payload, p.ws, SimpleNamespace(adapter=None))

    RUN(operation())


def status(p):
    return RUN(api.status(p.req, api.Lookup(**SCOPE, request_id=p.rid), Response()))


def set_mode(p, mode):
    desktop_permissions.set_mode(RUN(api._session(p.owner, "same")), mode)


def test_local_session_title_uses_visible_prompt_and_respects_explicit_rename(desktop_turn):
    from tcode_agent.server import sessions_api, site_history
    from tcode_agent.types import Message

    p = desktop_turn
    p.req.scope["query_string"] = b"workspace_id=demo"
    sid = "local-title"
    seed(p.root, p.owner, sid)
    SessionManager.clear_projection_cache()

    def title():
        session = RUN(SessionManager.get(sid))
        assert session.title == "New Chat"  # A display fallback must not write back.
        listed = sessions_api._serialize_session_summary(session)["title"]
        assert listed == site_history.display_title(session)
        return listed

    assert RUN(SessionManager.update(sid, title="New Chat"))
    assert title() == "新会话"
    messages = [Message("assistant", "ignored"), Message("user", "核对附件\n保留第二行")]
    assert RUN(SessionManager.update(sid, messages=messages))
    assert title() == "核对附件"
    stale = dict(RUN(SessionManager.get(sid)).metadata)
    result = RUN(sessions_api.rename_session(sid, {"title": "New Chat"}, p.req))
    assert result["session"]["title"] == "New Chat"
    assert RUN(SessionManager.update(sid, metadata=stale, agent_snapshot=True))
    SessionManager.clear_projection_cache()
    assert title() == "New Chat"


def test_full_local_mode_writes_one_report_without_a_second_prompt(desktop_turn):
    p = desktop_turn
    set_mode(p, "full")
    p.allow = "reject"
    approval(p)
    execute(p)
    assert len(p.sent) == 1 and not p.approvals
    if sys.platform == "darwin":
        assert status(p)["status"] == "executed"
        assert (p.path / "report.md").read_text() == "K06-REPORT"
    else:
        assert status(p)["status"] == "failed"
    with pytest.raises(HTTPException):
        execute(p)
    assert len(p.sent) == 1


@pytest.mark.parametrize("before,after", [("full", "ask"), ("ask", "full")])
def test_local_permission_change_invalidates_a_pending_preview(desktop_turn, before, after):
    p = desktop_turn
    set_mode(p, before)
    approval(p)
    set_mode(p, after)
    with pytest.raises(HTTPException):
        execute(p)
    assert not p.sent and not (p.path / "report.md").exists()


def test_site_cannot_enable_full_access_in_a_preview(desktop_turn):
    p = desktop_turn
    approval(p)
    set_mode(p, "full")
    p.payload["site_turn"]["full_access"] = True
    with pytest.raises(HTTPException):
        execute(p)
    assert not p.sent and not (p.path / "report.md").exists()


def test_no_unattended_write_if_access_narrowed_while_streaming(desktop_turn):
    p = desktop_turn
    set_mode(p, "full")
    session = RUN(api._session(p.owner, "same"))
    p.during_inference = lambda: desktop_permissions.set_mode(session, "ask")
    p.allow = "reject"
    approval(p)
    execute(p)
    assert len(p.sent) == len(p.approvals) == 1
    assert status(p)["status"] == "refused" and not (p.path / "report.md").exists()


def test_full_access_never_overwrites_existing_reports(desktop_turn):
    p = desktop_turn
    set_mode(p, "full")
    (p.path / "report.md").write_text("existing report")
    approval(p)
    execute(p)
    assert not p.approvals and (p.path / "report.md").read_text() == "existing report"
    assert status(p)["status"] == "failed"


@pytest.mark.parametrize("decision,state", [("once", "executed"), ("reject", "refused")])
def test_real_local_report_and_no_replay(desktop_turn, decision, state):
    p = desktop_turn
    p.allow = decision
    approval(p)
    assert not p.sent
    execute(p)
    data = status(p)
    if sys.platform != "darwin" and decision == "once":
        assert data["status"] == "failed" and not (p.path / "report.md").exists()
        return
    assert data["status"] == state, (data, p.events[-1:])
    assert len(p.sent) == len(p.approvals) == 1
    assert "K06-NO" not in p.sent[0] and "K06-YES" in p.sent[0] and "K06-REPORT" not in p.sent[0]
    if decision == "once":
        assert (p.path / "report.md").read_text() == "K06-REPORT"
    else:
        assert not (p.path / "report.md").exists()
    SessionManager.clear_projection_cache()
    assert status(p) == data
    with pytest.raises(HTTPException):
        execute(p)
    p.payload["message"] += "different"
    with pytest.raises(HTTPException):
        execute(p)
    assert len(p.sent) == len(p.approvals) == 1


def test_stale_choice_and_substitution_before_send(desktop_turn):
    p = desktop_turn
    with pytest.raises(HTTPException):
        RUN(api.select(p.req, p.props, Response()))
    approval(p)
    p.payload["site_turn"]["selection"]["text"] = "bypass"
    with pytest.raises(HTTPException):
        execute(p)
    p.payload["site_turn"] = p.approved.model_dump()
    p.stale = True
    with pytest.raises(site.InferenceError):
        execute(p)
    assert not p.sent and not p.approvals


def test_denied_after_suggestion_or_racing_file(desktop_turn):
    p = desktop_turn
    p.before = lambda: (p.path / "report.md").write_text("ORIGINAL")
    approval(p)
    execute(p)
    assert (p.path / "report.md").read_text() == "ORIGINAL"
    assert status(p)["status"] == "failed"


def test_real_attachment_bound_to_confirmed_bytes(desktop_turn):
    from tcode_agent.server.inference_sources import Source
    p = desktop_turn
    p.tool = False
    path = p.path / "input.txt"
    path.write_text("K06-approved")
    p.preview.selection.files = [Source(path=path.name)]
    approval(p)
    path.write_text("K06-not-approved")
    with pytest.raises(HTTPException):
        execute(p)
    assert not p.sent


def test_no_approval_cannot_execute_claims_or_change_name():
    for args in [{"filePath": "/tmp/bad.md", "content": "no"}, {"filePath": "../bad.md", "content": "no"},
                 {"filePath": "ok.md", "content": "no", "approved": True}]:
        with pytest.raises(site.InferenceError):
            turns.report([dict(id="one", function=dict(name="write", arguments=json.dumps(args)))])


def test_changed_during_device_authorization_sends_no_bytes(desktop_turn):
    from tcode_agent.server.inference_sources import Source
    p = desktop_turn
    path = p.path / "input.txt"
    path.write_text("first")
    p.preview.selection.files = [Source(path=path.name)]
    approval(p)
    p.issued = lambda: path.write_text("other")
    execute(p)
    assert not p.sent and not p.approvals
    assert status(p)["status"] == "failed" and status(p)["reason_code"] == "context_stale"


def test_binding_is_private_and_revoked_history_unavailable(desktop_turn):
    from tcode_agent.server.inference_sources import available_history
    from tcode_agent.types import Message
    p = desktop_turn
    session = RUN(SessionManager.get("same"))
    session.messages.extend([
        Message("user", "chosen", id="one", metadata={"source_runtime_id": "tcode-native"}),
        Message("user", "prior", id="two", metadata={"inference_id": p.rid}),
        Message("user", "### File: hidden.md", id="ref"),
        Message("user", "secret", id="data", metadata={"private": True}),
        Message("assistant", "not-eligible", id="other"),
    ])
    assert set(available_history(session)) == {"share", "private", "one", "two"}
    assert "two" not in available_history(session, exclude=p.rid)
    approval(p)
    session.metadata["side_chat_imports"] = [{"revocable_sources": ["other"]}]
    assert not available_history(session)
    with pytest.raises(site.InferenceError):
        execute(p)
    assert p.sent == []


def test_cold_restore_and_local_switch_revision_fence(desktop_turn):
    p = desktop_turn
    p.tool = False
    approval(p)
    execute(p)
    before = RUN(SessionManager.get("same")).current_revision
    assert before > 1
    for _ in range(2):
        SessionManager.clear_projection_cache()
        cold = RUN(SessionManager.get("same"))
        assert cold.current_revision == before and cold.messages[-1].content == "response"
        assert api.auxiliary_context(cold) is None
        with pytest.raises(HTTPException):
            api.require_local_model(cold)
    selected = RUN(api.select(p.req, api.Choice(**SCOPE, ref="", epoch=p.choice["epoch"]), Response()))
    assert selected["selected"] is None and api.auxiliary_context(cold) == selected["epoch"]
    with pytest.raises(HTTPException):
        execute(p)
    assert len(p.sent) == 1


def test_wrong_window_cannot_preview_approve_or_lookup(desktop_turn):
    p = desktop_turn
    from starlette.requests import Request
    p.req = Request({**p.req.scope, "headers": [(b"origin", p.req.state.desktop_gate.origin.encode()),
                                                (b"x-tcode-desktop-window", b"different")]})
    for endpoint, args in [(api.choices, api.Scope(**SCOPE)), (api.select, p.props), (api.preview, p.preview),
                           (api.status, api.Lookup(**SCOPE))]:
        with pytest.raises(HTTPException) as info:
            RUN(endpoint(p.req, args, Response()))
        assert info.value.status_code == 403
    assert not p.sent and not p.approvals


@pytest.mark.parametrize("stage", ["unknown-code", "missing-end"])
def test_unsupported_or_unfinished_stream_never_retries_or_executes(desktop_turn, stage):
    p = desktop_turn
    if stage == "unknown-code":
        p.error = "untrusted-new-state"
    else:
        p.drop = True
    approval(p)
    execute(p)
    assert status(p)["status"] == "unknown"
    assert status(p)["reason_code"] == "outcome_unknown"
    assert not p.approvals and len(p.sent) == 1 and not (p.path / "report.md").exists()
    assert "untrusted-new-state" not in str(p.events)


def test_empty_context_shells_after_restart_do_not_hide_safe_choices(desktop_turn):
    from tcode_agent.server.inference_sources import available_history
    session = RUN(SessionManager.get("same"))
    session.metadata.update(research_context={"assets": [], "mode": "sticky"},
                            wiki_context={"page": None, "mode": "sticky"})
    assert set(available_history(session)) == {"share", "private"}
    for key, attached in [("research_context", {"assets": ["asset"]}), ("wiki_context", {"page": "p"}),
                          ("research_context", {"other": "unknown"}), ("wiki_context", "unknown")]:
        with pytest.MonkeyPatch.context() as mp:
            mp.setitem(session.metadata, key, attached)
            assert not available_history(session)


def test_return_to_own_model_keeps_private_only_reply_out_of_chat():
    from unittest.mock import AsyncMock
    from tcode_agent.harness.prompt_builder import AgentPromptBuilder
    from tcode_agent.providers.base import ChatResponse

    response = ChatResponse(content=" ", reasoning_content="PRIVATE-ONLY", finish_reason="stop",
                            usage={"total_tokens": 11})
    provider = SimpleNamespace(chat=AsyncMock(return_value=response))
    agent = SimpleNamespace(provider=provider, _frontend_stream=True)
    builder = AgentPromptBuilder(agent)
    builder._record_model_call = AsyncMock()
    with pytest.raises(ValueError, match="未返回可显示的回答") as err:
        RUN(builder._provider_chat(messages=[]))
    assert "PRIVATE-ONLY" not in str(err.value)
    provider.chat.assert_awaited_once()
    record = builder._record_model_call.await_args.args[0]
    assert record["status"] == "failed" and "PRIVATE-ONLY" not in str(record)
    assert record["usage"]["total_tokens"] == 11
    response.content = "answer"
    assert RUN(builder._provider_chat(messages=[])).content == "answer"
    response.content = ""
    response.tool_calls = [{"id": "valid"}]
    assert RUN(builder._provider_chat(messages=[])).tool_calls == response.tool_calls


@pytest.mark.parametrize("stop", [False, True])
def test_concurrent_session_reader_before_dispatch(desktop_turn, monkeypatch, stop):
    """Hold the real event lock after the grant, then release it on the loop."""
    import threading
    from tcode_agent.session import events

    p = desktop_turn
    p.tool = False
    approval(p)
    ready, release = threading.Event(), threading.Event()
    def reader():
        with events._LOCK:
            ready.set()
            release.wait(3)

    worker = threading.Thread(target=reader)
    opened = api.drafts._open
    grants = []
    def interrupt(*args, **kwargs):
        if not ready.is_set():
            worker.start()
            assert ready.wait(2)
            loop = asyncio.get_running_loop()
            if stop:
                loop.call_soon(ServerState.mark_session_cancelled, "same")
            loop.call_later(0.02, release.set)
        return opened(*args, **kwargs)

    def issued():
        grants.append(p.rid)
        monkeypatch.setattr(api.drafts, "_open", interrupt)

    p.issued = issued
    try:
        execute(p)
        assert ready.is_set() and release.is_set()
        assert grants == [p.rid] and len(p.sent) == (0 if stop else 1)
        assert status(p)["status"] == ("cancelled" if stop else "completed")
    finally:
        release.set()
        if worker.ident is not None:
            worker.join(3)
        ServerState.clear_session_cancelled("same")


def test_state_contention_does_not_replay_transaction_or_leave_writer(desktop_turn, monkeypatch):
    from tcode_agent.file_lock import StateLockBusy

    p = desktop_turn
    entered = []
    async def attempt():
        async with api._state(p.owner, "same") as (db, scope, _):
            entered.append(scope)
            db.execute("DELETE FROM desktop_model_choices WHERE scope=?", (scope,))
            raise StateLockBusy()

    with pytest.raises(StateLockBusy):
        RUN(attempt())
    assert len(entered) == 1 and RUN(api.current_choice(p.owner, "same"))[1] == TARGET

    def busy(*_):
        raise StateLockBusy()

    with monkeypatch.context() as patch:
        patch.setattr(api.drafts, "_open", busy)
        with pytest.raises(HTTPException) as error:
            RUN(attempt())
        assert error.value.detail == "state_lock_busy"
    assert len(entered) == 1 and RUN(api.current_choice(p.owner, "same"))[1] == TARGET
