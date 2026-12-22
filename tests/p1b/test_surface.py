"""P1-B authenticated Web access. Exercise real routes, files and session ownership."""
import asyncio
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from tcode_agent.server import site_identity
from tcode_agent.session.store_sqlite import SessionSQLiteStore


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


def test_mixed_history_blocks_derived_material_but_keeps_independent_input(lab):
    from tcode_agent.session.manager import SessionManager
    from tcode_agent.types import Message

    web = lab.owner()
    _, sid = start(lab, web)
    key = "sessions/" + sid
    session = SessionManager._sessions[sid]
    session.title = "restricted-tag title"
    session.messages.extend([Message(role="user", content="independent input", id="original"),
                             Message(role="assistant", content="restricted-tag")])
    session.display_messages.append(Message(role="assistant", content="restricted-tag display"))
    session.metadata["side_chat_context"] = {"checkpoint": "restricted-tag summary"}
    data = web.get(key)
    assert data["metadata"]["restricted_history"] and "restricted-tag" not in str(data)
    assert [m["content"] for m in data["messages"]] == ["independent input"]
    assert sid not in str(web.get("sessions"))
    assert web.get("session-search?q=restricted-tag")["total"] == 0
    web.get(key + "/archived-events?workspace_id=demo", 404)
    web.call(key + "/side-chats/child/inject", status=403)
    web.call("subagents/side-question", status=403)
    with socket(web, web.call("auth/socket")["ticket"]) as ws:
        ws.send_json(dict(action="replay", session_id=sid))
        assert ws.receive_json()["code"] == "session_not_found"
    assert session.title == "restricted-tag title" and session.metadata["side_chat_context"]


def test_archives_filter_before_search_limit_read_and_restore(lab):
    import gzip
    import json
    import sqlite3
    from contextlib import closing
    from tcode_agent.session.event_archive import EventArchiveStore
    from tcode_agent.session.revision_archive import RevisionArchiveStore

    a = lab.owner()
    _, sid = start(lab, a)
    owner = dict(tenant_id=a.tid, user_id=a.uid, workspace_id="demo")
    key = "sessions/" + sid + "/archived-"
    events = EventArchiveStore._root(str(lab.root)) / "proof.jsonl.gz"
    events.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(events, "wt") as out:
        for n in [1, 2]:
            meta = {} if n == 1 else {"access":"shared_read_only", "share_id": "private-marker"}
            content = "independent" if n == 1 else "private-marker"
            payload = dict(role="user", content=content, metadata=meta)
            row = dict(message_order=0, message_json=json.dumps(payload), role="user",
                       content=content, search_text=content)
            RevisionArchiveStore.archive(session=dict(id=sid, **owner), revision=80+n,
                                          messages=[row], workdir=str(lab.root))
            event = dict(owner=owner, sequence=n, created_at=n, session_id=sid,
                         payload=payload, event_type="session.patch")
            event["checksum"] = EventArchiveStore._checksum(event)
            out.write(json.dumps(event)+"\n")
    assert EventArchiveStore.index(events, workdir=str(lab.root)) == 2
    def count():
        with closing(sqlite3.connect("file:" + str(lab.root/".tcode/sessions.sqlite") + "?mode=ro", uri=True)) as db:
            return [db.execute(f"SELECT COUNT(*) FROM {table} WHERE session_id=?", (sid,)).fetchone()[0]
                    for table in ("messages","message_search_chunks")]
    before = count()
    for kind, forbidden in [("events", "2"), ("revisions", "82")]:
        assert a.get(key + kind + "?workspace_id=demo&q=private-marker")["count"] == 0
        page = a.get(key + kind + "?workspace_id=demo&limit=1")
        assert page["count"] == 1 and "independent" in str(page)
        a.get(key + kind + "/" + forbidden + "?workspace_id=demo", 404)
    a.call(key + "revisions/82/restore?workspace_id=demo", status=404)
    assert before == count()
    assert a.call(key + "revisions/81/restore?workspace_id=demo")["restored"]
    assert count()[0] == before[0]+1
