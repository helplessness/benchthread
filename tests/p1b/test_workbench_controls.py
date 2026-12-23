"""Remote controls are a projection of Web. No local hooks or unrestricted device API."""
import asyncio
from types import SimpleNamespace

from test_surface import start
from test_workbench import desktop, do, detail
from test_site_workflows import signed
from tcode_agent.server import site_policy
from tcode_agent.server.state import ServerState
from tcode_agent.runtime.guidance_store import GuidanceSQLiteStore


def linked(lab):
    a = lab.owner()
    _, sid = start(lab, a)
    return a, desktop(lab, a), dict(workspace_id="demo", generation=1, session_id=sid)


def test_same_name_in_web_list_detail_station_tree_archive_and_desktop(lab):
    from tcode_agent.session.manager import SessionManager
    from tcode_agent.types import Message

    web, d, sel = linked(lab)
    sid = sel["session_id"]
    def titles():
        tree, = (r for p in do(d) for r in p["sessions"] if r["session_id"] == sid)
        item, = (r for r in web.get("sessions")["sessions"] if r["session_id"] == sid)
        return {tree["title"], item["title"], detail(d, sid)["title"], web.get("sessions/" + sid)["title"]}
    assert titles() == {"新会话"}
    msg = "首行保留 🧪 中文\n第二行内容"
    user = Message(role="user", content=msg)
    with signed(web):
        assert asyncio.run(SessionManager.update(sid, tenant_id=web.tid, user_id=web.uid, workspace_id="demo",
                                                 messages=[Message(role="assistant", content="ignored"), user]))
    assert titles() == {"首行保留 🧪 中文"}
    for custom in ("同名实验 · 2607", "New Chat"):
        assert d.client.patch("/api/sessions/" + sid, json={"title":custom}, headers=d.headers).status_code == 200
        assert titles() == {custom}
    web.call("sessions/" + sid + "/archive")
    assert web.get("sessions?archived=true")["sessions"][0]["title"] == "New Chat"


def test_web_panel_session_and_conditional_reads(lab):
    a, d, sel = linked(lab)
    sid = sel["session_id"]
    view = detail(d, sid)
    assert view["metadata"]["chat_version"] == a.get("sessions/" + sid)["metadata"]["chat_version"]
    routes = [f"/api/sessions/{sid}/model-calls?user_message_id=missing&workspace_id=demo",
              f"/api/sessions/{sid}/side-chats", f"/api/sessions/{sid}/chat-receipts/missing"]
    for path, key in zip(routes[:2], ("calls", "side_chats")):
        assert d.client.get(path, headers=d.headers).json() == {key: []}
    assert d.client.get(routes[-1], headers=d.headers).json()["status"] == "not_found"
    do(d, 409, **{**sel, "generation": 2}, action="draft")
    a.create("other-panel@example.test")
    user = lab.web("other-panel@example.test")
    other = desktop(lab, user)
    start(lab, user)
    for path in routes:
        assert other.client.get(path, headers=other.headers).status_code == 404
    assert stop(other, sid, "live").status_code == 404


def stop(d, sid, turn):
    return d.client.post("/api/chat/cancel", headers=d.headers,
                         params=dict(session_id=sid, target_turn_id=turn))


def test_web_live_control_never_stops_later_or_foreign_turn(lab, monkeypatch):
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
        patch.setattr(site_policy, "isolated", lambda: True)
        assert stop(d, sid, "live").status_code == 404
        patch.setitem(ServerState.sessions, sid, owner)
        active = d.client.get(f"/api/chat/guidance/{sid}", headers=d.headers).json()
        assert active["active_turn_id"] == "live"
        for stale in ("", "old"):
            assert stop(d, sid, stale).status_code == 409
        assert not stopped
        res = stop(d, sid, "live")
        assert res.status_code == 200, res.text[:120]
        assert stopped == [sid]


def test_web_queue_only_when_same_live_owner_and_one_receipt(lab, monkeypatch):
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
        request = dict(session_id=sid, client_request_id="staged-1", message="keep original",
                       target_turn_id="live", mode="queue")

        def send(code, **changes):
            result = d.client.post("/api/chat/guide", headers=d.headers, json={**request, **changes})
            assert result.status_code == code, result.text[:192]
            return result.json()

        patch.setattr(site_policy, "isolated", lambda: False)
        send(403)
        patch.setattr(site_policy, "isolated", lambda: True)
        send(409)
        with signed(a):
            session = asyncio.run(SessionManager.get(sid))
            owner = _guidance_owner_scope_from_session(session)
            root = _guidance_store_workdir()
            GuidanceSQLiteStore.register_turn_owner(session_id=sid, turn_id="live", owner_id="test",
                phase="running", lease_seconds=60, owner=owner, workdir=root)
        send(409, target_turn_id="previous")
        receipt = send(202)
        assert receipt["status"] == "accepted" and receipt["accepted_mode"] == "queue"
        assert send(200)["guidance_id"] == receipt["guidance_id"]
        send(409, message="changed")
        items = d.client.get(f"/api/chat/guidance/{sid}", headers=d.headers).json()["items"]
        assert len(items) == 1 and items[0]["id"] == receipt["guidance_id"]
        assert len(GuidanceSQLiteStore.list_for_session(session_id=sid, owner=owner, workdir=root)) == 1


def test_session_menu_uses_web_contract_and_never_deletes_other_users_or_busy_turns(lab, monkeypatch):
    import time
    from contextlib import closing
    from tcode_agent.server import sessions_api, site_turns
    from tcode_agent.session.manager import SessionManager
    from tcode_agent.session.store_sqlite import SessionSQLiteStore

    web, d, selection = linked(lab)
    sid = selection["session_id"]
    url = "/api/sessions/" + sid
    with signed(web):
        original = asyncio.run(SessionManager.get(sid, tenant_id=web.tid, user_id=web.uid))
        assert original
    saved = do(d, action="draft", **selection)
    do(d, action="save", **selection, draft_id=saved["draft_id"], revision=0, text="my draft", operation_id="save")
    web.create("second@example.test")
    other = lab.web("second@example.test")
    start(lab, other)
    # The tree has no destructive authority. Real Web context + CSRF required.
    assert d.client.delete(url, headers=d.auth).status_code == 403
    assert d.client.delete(url, headers=d.headers | {"X-TCode-CSRF":"wrong"}).status_code == 403
    assert d.client.delete(url + "/subagents", headers=d.headers).status_code == 403
    other.call("sessions/" + sid, "DELETE", 404)
    other.get("sessions/" + sid + "/delete-status", 404)
    with monkeypatch.context() as m:
        m.setattr(sessions_api, "_is_chat_session_busy", lambda _sid: True)
        assert d.client.delete(url, headers=d.headers).status_code == 409
        assert d.client.post(url + "/archive", headers=d.headers).status_code == 409
    assert d.client.patch(url, json={"title":"Web and desktop"}, headers=d.headers).status_code == 200
    assert web.get("sessions/" + sid)["title"] == "Web and desktop"
    assert d.client.post(url + "/archive", headers=d.headers).status_code == 200
    assert sid not in str(do(d))
    web.call("sessions/" + sid + "/unarchive")
    assert sid in str(do(d))
    assert d.client.delete(url, headers=d.headers).status_code == 200
    for _ in range(150):
        result = web.get("sessions/" + sid + "/delete-status")
        if not result["pending"] and not result["running"]:
            break
        time.sleep(.04)
    assert not (result["error"] or result["pending"] or result["running"]), result
    assert sid not in str(do(d))
    web.get("sessions/" + sid, 404)
    other.get("sessions/" + sid + "/delete-status", 404)
    with signed(web), closing(SessionSQLiteStore._connect()) as conn:
        assert not conn.execute("SELECT 1 FROM site_text_draft WHERE sid=?", (sid,)).fetchone()
    import pytest
    with signed(web), pytest.raises(site_turns.Conflict):
        site_turns.draft(original, text="late save", operation="later", revision=0)
