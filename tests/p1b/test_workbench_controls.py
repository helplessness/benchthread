"""Remote controls are a projection of Web. No local hooks or unrestricted device API."""
import asyncio
from types import SimpleNamespace

from test_surface import start
from test_workbench import desktop, do
from test_site_workflows import signed
from tcode_agent.server import site_policy
from tcode_agent.server.state import ServerState
from tcode_agent.runtime.guidance_store import GuidanceSQLiteStore


def linked(lab):
    a = lab.owner()
    _, sid = start(lab, a)
    return a, desktop(lab, a), dict(workspace_id="demo", generation=1, session_id=sid)


def test_scoped_panel_session_and_conditional_reads(lab):
    a, d, sel = linked(lab)
    result = do(d, **sel, action="read")
    assert result["controls"] == {"turn": "", "guidance": False}
    same = do(d, **sel, action="read", known=result["page"])
    assert same["unchanged"] and not same["messages"]
    assert not do(d, **sel, action="read", known="other")["unchanged"]
    assert do(d, **sel, action="calls", message_id="missing") == {"calls": []}
    assert do(d, **sel, action="sides") == {"sides": []}
    do(d, 404, **sel, action="side", side_id=sel["session_id"])
    do(d, 409, **sel, action="stop", turn="old")
    do(d, 422, **sel, action="guide", request_id="r", mode="queue", message="text", turn="old", workdir="/tmp")
    a.create("other-panel@example.test")
    user = lab.web("other-panel@example.test")
    other = desktop(lab, user)
    start(lab, user)
    for part in [dict(action="sides"), dict(action="calls", message_id="other"),
                 dict(action="guide_status", request_id="r"), dict(action="stop", turn="old")]:
        do(other, 404, **sel, **part)
        do(d, 409, **{**sel, **part, "generation": 2})


def test_workbench_live_control_never_stops_later_or_foreign_turn(lab, monkeypatch):
    a, d, sel = linked(lab)
    sid = sel["session_id"]
    stopped = []
    owner = dict(tenant_id=a.tid, user_id=a.uid, workspace_id="demo")
    task = SimpleNamespace(done=lambda: False, cancel=lambda: stopped.append(sid))
    with monkeypatch.context() as patch:
        patch.setitem(ServerState.sessions, sid, dict(owner, user_id="someone-else"))
        patch.setitem(ServerState.agents, sid, SimpleNamespace(_engine=SimpleNamespace(_active_guidance_turn_id="live")))
        patch.setitem(ServerState.turn_tasks, sid, task)
        patch.setattr(ServerState, "cancelled_session_ids", set())
        do(d, 404, action="read", **sel)
        do(d, 404, action="stop", turn="live", **sel)
        patch.setitem(ServerState.sessions, sid, owner)
        assert do(d, action="read", **sel)["controls"]["turn"] == "live"
        do(d, 409, action="stop", turn="old", **sel)
        assert not stopped
        assert do(d, action="stop", turn="live", **sel)["status"] == "stopping"
        assert stopped == [sid]


def test_workbench_queue_only_when_same_live_owner_and_one_receipt(lab, monkeypatch):
    from tcode_agent.server._shared import _guidance_owner_scope_from_session, _guidance_store_workdir
    from tcode_agent.session.manager import SessionManager
    a, d, sel = linked(lab)
    sid = sel["session_id"]
    meta = dict(tenant_id=a.tid, user_id=a.uid, workspace_id="demo")
    with monkeypatch.context() as patch:
        patch.setitem(ServerState.sessions, sid, meta)
        patch.setitem(ServerState.agents, sid, SimpleNamespace(_engine=SimpleNamespace(_active_guidance_turn_id="live")))
        patch.setitem(ServerState.turn_tasks, sid, SimpleNamespace(done=lambda: False))
        patch.setitem(ServerState._running, sid, True)
        request = dict(action="guide", request_id="staged-1", message="keep original", turn="live", mode="queue")
        patch.setattr(site_policy, "isolated", lambda: False)
        do(d, 403, **sel, **request)
        patch.setattr(site_policy, "isolated", lambda: True)
        do(d, 409, **sel, **request)
        with signed(a):
            session = asyncio.run(SessionManager.get(sid))
            owner = _guidance_owner_scope_from_session(session)
            root = _guidance_store_workdir()
            GuidanceSQLiteStore.register_turn_owner(session_id=sid, turn_id="live", owner_id="test",
                phase="running", lease_seconds=60, owner=owner, workdir=root)
        do(d, 409, **sel, **{**request, "turn": "previous"})
        receipt = do(d, **sel, **request)
        assert receipt["status"] == "accepted" and receipt["mode"] == "queue"
        assert do(d, **sel, **request) == receipt
        do(d, 409, **sel, **{**request, "message": "changed"})
        assert do(d, **sel, action="guide_status", request_id="staged-1") == receipt
        assert do(d, **sel, action="guide_status", request_id="unknown") == {"status": "not_found"}
        assert len(GuidanceSQLiteStore.list_for_session(session_id=sid, owner=owner, workdir=root)) == 1
