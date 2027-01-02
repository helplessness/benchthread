"""P1-B authenticated Web access. Exercise real routes, files and session ownership."""
import asyncio
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from tcode_agent.server import site_identity


def start(lab, user, name="demo"):
    user.call("workdirs", name=name)
    result = user.call("sessions/bootstrap", workdir_name=name, agent_name="build")
    assert result["workspace_id"] == name and result["user_id"] == user.uid
    return lab.root / "workdirs" / user.tid / user.uid / name, result["session_id"]


def test_workspace_files_and_real_sessions(lab):
    a = lab.owner()
    a.create("reader@lab.test")
    b = lab.web("reader@lab.test")
    root, sid = start(lab, a)
    other, other_id = start(lab, b)
    data = b"private user A"
    def upload(user, session=""):
        return user.client.post("/api/files/upload?" + session, headers=user.headers,
                                files={"file": ("study.txt", data, "text/plain")})
    assert upload(b, "session_id=" + sid).status_code == 404
    assert upload(a, "session_id=" + other_id).status_code == 404
    assert upload(a, "session_id=" + sid + "&workspace_id=other").status_code == 403
    assert upload(a).status_code == 400
    response = upload(a, "session_id=" + sid)
    assert response.status_code == 200, response.text
    assert str(lab.root) not in response.text
    path = response.json()["relative_path"]
    assert path == "upload/study.txt" and (root/path).read_bytes() == data
    assert not (other/path).exists()
    api = "files/content?workspace_id=demo&path="
    assert a.get(api + path)["content"] == data.decode()
    b.get(api + path + "&tenant_id=lab&user_id=" + a.uid, 404)
    download = a.client.get("/api/files/download?workspace_id=demo&path=" + path)
    assert download.content == data and "attachment" in download.headers["Content-Disposition"]
    assert download.headers["X-Content-Type-Options"] == "nosniff"
    assert "sandbox" in download.headers["Content-Security-Policy"]
    (other/"file").write_text("private B")
    os.link(other/"file", root/"linked")
    (root/"soft").symlink_to(root/path)
    os.mkfifo(root/"pipe")
    for item in ["../demo/" + path, ".tcode/site-workspace.json", "soft", "linked", "pipe", str(root/path)]:
        a.get(api + item, 403)
    assert not {"linked", "soft", "pipe", ".tcode"} & {i["name"] for i in a.get("files?workspace_id=demo")["items"]}
    (root/"upload"/"inside").symlink_to(root/"upload", target_is_directory=True)
    assert upload(a, "session_id=" + sid + "&relative_path=inside/test.txt").status_code == 403
    assert not (root/"upload/test.txt").exists()
    b.get("sessions/" + sid, 404)
    a.get("sessions/" + sid)
    b.call("sessions/bootstrap", status=404, workdir_name="demo", session_id=sid, agent_name="build")
    (root/".tcode/site-workspace.json").rename(root/".tcode/disabled")
    a.get(api + path, 403)


def test_storage_is_private_and_purge_uses_reviewed_generation(lab, monkeypatch):
    monkeypatch.setenv("TCODE_STORAGE_WARNING_BYTES", "1000")
    a = lab.owner()
    a.create("storage@lab.test")
    b = lab.web("storage@lab.test")
    folder, sid = start(lab, a)
    other, _ = start(lab, b, "private")
    (folder / "large").write_bytes(b"x" * 5000)
    (folder / "alias").symlink_to(other, target_is_directory=True)
    (other / "keep").write_bytes(b"z" * 1000000)
    route = "v1/workbench"
    a.get("workdirs/storage", 403)
    a.call(route, action="storage", user_id=b.uid, status=422)
    usage = a.call(route, action="storage")["result"]
    assert usage["warning_bytes"] == 1000 and not usage["partial"]
    assert "runtime_bytes" not in usage and "database_bytes" not in usage
    assert str(lab.root) not in str(usage) and sid not in str(usage)
    row, = usage["workspaces"]
    assert row["workspace_id"] == "demo" and 5000 <= row["files"] < 1000000 and row["history"] > 0
    import time
    a.call("sessions/" + sid, "PATCH", title="old title")
    a.call("sessions/" + sid, "DELETE")
    for _ in range(100):
        state = a.get("sessions/" + sid + "/delete-status")
        if not state["pending"]:
            break
        time.sleep(.05)
    assert not state["pending"] and not state["error"]
    pending = a.call(route, action="storage")["result"]
    assert pending["count"] == 1, pending
    from test_devices import Device
    device = Device(lab, a)
    device.adopt(device.login(workspace_session="web"))
    def native(**command):
        return device.client.post("/api/" + route, headers=device.auth, json=command)
    paired = native(action="storage")
    assert paired.status_code == 200
    assert paired.json()["result"]["count"] == 1
    clean = dict(action="clean_history", confirmation_token=pending["confirmation_token"])
    assert native(**clean).status_code == 409
    b.call(route, **clean, status=409)
    result = a.call(route, **clean)["result"]
    assert result["cleaned"] == 1 and not result["failed"]
    assert 0 < result["freed"] < pending["batch_bytes"]
    a.call(route, **clean, status=409)
    assert a.call(route, action="storage")["result"]["retired_bytes"] == 0
    a.call("workdirs/demo", "DELETE")
    row, = a.call(route, action="storage")["result"]["workspaces"]
    assert row["status"] == "deleted" and row["files"] >= 5000
    target = dict(workspace_id="demo", generation=row["generation"], operation="purge")
    review = a.call(route, action="review_project", **target)["result"]
    b.call(route, action="change_project", confirmed_name="demo", **target, **review, status=409)
    assert (other / "keep").exists() and (folder / "large").exists()
    result = a.call(route, action="change_project", confirmed_name="demo", **target, **review)
    assert result["result"]["status"] == "purging"
    for _ in range(100):
        usage = a.call(route, action="storage")["result"]
        if not usage["workspaces"] and not usage["partial"]:
            break
        time.sleep(.05)
    assert not usage["workspaces"] and not usage["partial"]
    assert not folder.exists() and (other / "keep").exists()


def test_storage_chat_review_skips_changed_protected_and_foreign_sessions(lab):
    from test_devices import Device
    from tcode_agent.server import session_lifecycle
    from tcode_agent.session import SessionManager

    a = lab.owner()
    a.create("old@lab.test")
    b = lab.web("old@lab.test")
    folder, sid = start(lab, a)
    _, foreign = start(lab, b)
    (folder / "keep").write_text("project")
    route = "v1/workbench"

    def review():
        item, = a.call(route, action="review_chats")["result"]["chats"]
        assert item["session_id"] == sid and item["size"] > 0 and foreign not in str(item)
        return item

    def remove(item):
        return dict(action="remove_chat", **{key: item[key] for key in (
            "session_id", "workspace_id", "generation", "confirmation_token")})

    initial = review()
    assert not initial["protected"] and not initial["archived"]
    a.call("sessions/" + sid, "PATCH", title="edited")
    assert a.call(route, **remove(initial))["result"]["status"] == "skipped"
    a.call("sessions/" + sid + "/archive")
    item = review()
    assert item["archived"] and item["title"] == "edited"
    assert b.call(route, **remove(item))["result"]["status"] == "skipped"
    session_lifecycle._SESSION_DELETE_PENDING.add(sid)
    try:
        assert review()["protected"]
        assert a.call(route, **remove(item))["result"]["status"] == "skipped"
    finally:
        session_lifecycle._SESSION_DELETE_PENDING.discard(sid)
    device = Device(lab, a)
    device.adopt(device.login(workspace_session="web"))
    def native(cmd):
        response = device.client.post("/api/" + route, headers=device.auth, json=cmd)
        assert response.status_code == 200, response.text
        return response.json()["result"]
    assert native(remove(item))["status"] == "skipped"
    current, = native(dict(action="review_chats"))["chats"]
    result = native(remove(current))
    assert result["status"] == "deleted" and result["deleted"] == [sid] and result["freed"] > 0
    assert native(remove(current))["status"] == "skipped"
    assert sid not in SessionManager._sessions and (folder / "keep").read_text() == "project"
    b.get("sessions/" + foreign)


def test_revoked_while_receiving_write_never_reaches_route(lab):
    a = lab.owner()
    a.create("b@lab.test")
    b = lab.web("b@lab.test")
    seen, resume = Event(), Event()
    async def submit():
        from tcode_agent.server.app import app
        headers = {**b.headers, "host": "lab.test", "content-type": "application/json",
                   "cookie": site_identity.COOKIE + "=" + b.client.cookies[site_identity.COOKIE]}
        scope = dict(type="http", scheme="https", method="POST", path="/api/workdirs", query_string=b"",
                     headers=[(k.encode(), v.encode()) for k, v in headers.items()])
        statuses = []
        async def receive():
            if not seen.is_set():
                seen.set()
                return {"type": "http.request", "body": b'{"name":', "more_body": True}
            assert await asyncio.to_thread(resume.wait, 10)
            return {"type": "http.request", "body": b'"stale"}'}
        async def send(message):
            if message["type"] == "http.response.start":
                statuses.append(message["status"])
        await app(scope, receive, send)
        return statuses
    with ThreadPoolExecutor(1) as pool:
        delayed = pool.submit(b.client.portal.call, submit)
        assert seen.wait(10)
        try:
            a.call(f"tenants/{a.tid}/members/{b.uid}", "DELETE")
        finally:
            resume.set()
        assert delayed.result() == [401]
    assert not (lab.root/"workdirs"/b.tid/b.uid/"stale").exists()


def socket(web, ticket):
    return web.client.websocket_connect(web.origin.replace("https", "wss") + "/ws/chat?protocol_version=2",
            headers={"origin": web.origin}, subprotocols=["tcode-v1", ticket])


def test_live_web_socket_ticket_scope_switch_and_replay(lab):
    from starlette.websockets import WebSocketDisconnect
    from tcode_agent.protocol.v2.emitter import runtime_event_replay

    web = lab.owner()
    first = web.tid
    _, sid = start(lab, web)
    other = web.call("tenants", name="Other", tenant_id="other")["tenant"]["tenant_id"]
    ticket = web.call("auth/socket")["ticket"]
    with socket(web, ticket) as ws:
        ws.send_json(dict(action="replay", session_id=sid, after_sequence=0))
        snapshot = ws.receive_json()
        assert snapshot["type"] == "messages.snapshot"
    with pytest.raises(WebSocketDisconnect):
        with socket(web, ticket):
            pytest.fail("ticket consumed")
    # A stale socket buffer is opaque, even after returning to the same tenant.
    runtime_event_replay._events[sid].append(dict(type="old", sequence=1, body="STALE_FRAME"))
    with socket(web, web.call("auth/socket")["ticket"]) as ws:
        web.switch(other)
        assert ws.receive()["type"] == "websocket.close"
    with socket(web, web.call("auth/socket")["ticket"]) as ws:
        ws.send_json(dict(action="replay", session_id=sid))
        assert ws.receive_json()["code"] == "session_not_found"
    web.switch(first)
    with socket(web, web.call("auth/socket")["ticket"]) as ws:
        ws.send_json(dict(message="no model call", session_id=sid, selected_skills=["private-note"]))
        assert ws.receive_json()["code"] == "capability_disabled"
        ws.send_json(dict(message="no model call", session_id=sid, wiki_context=dict(page={"source_id":"x"})))
        assert ws.receive_json()["code"] == "capability_disabled"
        ws.send_json(dict(action="replay", session_id=sid, after_sequence=0))
        reply = ws.receive_json()
        assert reply["type"] == "messages.snapshot" and "STALE_FRAME" not in str(reply)
        assert reply["sequence"] > snapshot["sequence"]
    runtime_event_replay._events.pop(sid, None)
