"""Desktop uses ordinary Web endpoints, with a scoped page identity."""
import secrets

import pytest
from starlette.websockets import WebSocketDisconnect

from tcode_agent.server import auth, desktop_authorization as devices, site_identity
from test_devices import Device
from test_surface import start


def signed_in(lab, owner):
    d = Device(lab, owner)
    return d.adopt(d.login(workspace_session="web"))


def test_recover_only_committed_web_rotation_without_replaying_refresh(lab):
    owner = lab.owner()
    d, other = signed_in(lab, owner), signed_in(lab, owner)
    key = secrets.token_urlsafe(32)
    proof = dict(d.renew, generation=2, receipt_key=key)
    proof.pop("refresh_token")

    def receipt(**change):
        return d.post("refresh-receipt", proof | change)

    assert receipt().status_code == 401
    first = d.refresh(workspace_session="web", receipt_key=key)
    assert first.status_code == 200
    d.me(401)
    assert d.refresh(workspace_session="web", receipt_key=key).status_code == 401
    for _ in range(2):
        assert receipt().json() == first.json()
    with auth._connect() as db:
        rows = db.execute("SELECT * FROM site_ephemeral WHERE purpose='rotation'").fetchall()
        assert len(rows) == 1
        assert all(v not in str(tuple(rows[0])) for v in (key, first.json()["access_token"], first.json()["refresh_token"]))
    for bad in (dict(installation=other.installation), dict(user_id="changed"), dict(tenant_id="other"),
                dict(device_id=other.device), dict(generation=3), dict(receipt_key=secrets.token_urlsafe(32))):
        assert receipt(**bad).status_code == 401
    assert receipt(refresh_token=d.renew["refresh_token"]).status_code == 400
    assert receipt(receipt_key="invalid").status_code == 400
    assert d.client.post("/api/devices/refresh-receipt", headers={"Origin": lab.origin},
                         json=d.params | proof).status_code == 403
    d.adopt(first).me()
    d.adopt(d.refresh(workspace_session="web"))
    assert receipt().status_code == 401
    other.me()


@pytest.mark.parametrize("reason", ["revoke", "expire", "tamper", "relogin"])
def test_pending_refresh_receipt_denied_after_transition(lab, reason):
    owner = lab.owner()
    d = signed_in(lab, owner)
    key = secrets.token_urlsafe(32)
    d.adopt(d.refresh(workspace_session="web", receipt_key=key))
    proof = dict(d.renew, receipt_key=key)
    proof.pop("refresh_token")
    if reason == "revoke":
        owner.call("devices/" + d.device, "DELETE")
    elif reason == "relogin":
        signed = Device(lab, owner, installation=d.installation)
        signed.adopt(signed.login(workspace_session="web")).me()
    else:
        with auth._connect() as db:
            if reason == "expire":
                db.execute("UPDATE site_ephemeral SET expires=0 WHERE purpose='rotation'")
            else:
                db.execute("UPDATE site_ephemeral SET session='broken' WHERE purpose='rotation'")
    assert d.post("refresh-receipt", proof).status_code == 401
    d.me(401 if reason in ("revoke", "relogin") else 200)


def test_refresh_receipt_cannot_upgrade_an_ordinary_grant(lab):
    d = Device(lab, lab.owner()).connect()
    key = secrets.token_urlsafe(32)
    d.adopt(d.refresh(workspace_session="web", receipt_key=key))
    proof = dict(d.renew, receipt_key=key)
    proof.pop("refresh_token")
    assert d.post("refresh-receipt", proof).status_code == 401
    with auth._connect() as db:
        assert not db.execute("SELECT 1 FROM site_ephemeral WHERE purpose='rotation'").fetchone()


def page(d):
    return d.auth | {"X-TCode-Studio": secrets.token_hex(32)}


def context(d, headers):
    response = d.client.get("/api/auth/context", headers=headers)
    assert response.status_code == 200
    attrs = response.json()
    assert attrs["user"]["user_id"] == d.web.uid and not d.client.cookies
    assert attrs["user"]["site_admin"] is False
    assert not attrs["user"].get("password_mode")
    return headers | {"X-TCode-Context-Version": attrs["user"]["context_version"],
                      "X-TCode-CSRF": attrs["csrf_token"]}


def test_skill_compression_only_selects_installed_catalogue_reads():
    from tcode_agent.server.site_boundary import _compact_read
    headers = [(b"x-tcode-studio", b"page"), (b"accept-encoding", b"gzip")]
    scope = {"method": "GET", "path": "/api/skills", "headers": headers}
    assert _compact_read(scope)
    assert not _compact_read({**scope, "method": "POST"})
    assert not _compact_read({**scope, "path": "/api/skills/example"})
    assert not _compact_read({**scope, "headers": headers[1:]})
    assert not _compact_read({**scope, "headers": headers + [(b"range", b"bytes=10-19")]})


def test_desktop_catalogue_gzip_is_scoped_to_authenticated_json_reads(lab):
    owner = lab.owner()
    for name in ("one", "two", "three"):
        start(lab, owner, name)
    device = signed_in(lab, owner)
    headers = context(device, page(device))
    client = device.client
    reference = client.get("/api/sessions", headers={**headers, "Accept-Encoding": "identity"})
    assert reference.status_code == 200 and len(reference.content) > 1536
    assert "content-encoding" not in reference.headers
    for offered, compressed in [("gzip", True), ("deflate, gzip", True), ("gzip;q=0", False)]:
        reply = client.get("/api/sessions", headers={**headers, "Accept-Encoding": offered})
        assert reply.status_code == 200
        assert (reply.headers.get("content-encoding") == "gzip") == compressed
        metric = reply.headers.get("server-timing", "")
        if compressed:
            assert metric.startswith("site;dur=") and metric[9:].isdigit()
        else:
            assert not metric
        assert reply.json() == reference.json()
        assert "no-store" in reply.headers["cache-control"]
        if compressed:
            # Starlette may stream gzip without a Content-Length.
            assert "accept-encoding" in reply.headers["vary"].lower()
            if "content-length" in reply.headers:
                assert int(reply.headers["content-length"]) < len(reply.content)
    for url, extra in [("/api/auth/context", {}), ("/api/sessions", {"Range": "bytes=0-9"})]:
        response = client.get(url, headers={**headers, **extra, "Accept-Encoding": "gzip"})
        assert "content-encoding" not in response.headers
        assert "server-timing" not in response.headers
    owner.call("devices/" + device.device, "DELETE")
    assert client.get("/api/sessions", headers={**headers, "Accept-Encoding": "gzip"}).status_code == 401


def test_only_the_packaged_structure_viewer_is_embeddable_by_the_same_site(lab):
    client = signed_in(lab, lab.owner()).client
    res = client.get('/molstar.html')
    assert res.status_code == 200
    assert res.headers['x-frame-options'] == 'SAMEORIGIN'
    assert "frame-ancestors 'self'" in res.headers['content-security-policy']
    for path in ('/', '/api/health'):
        res = client.get(path)
        assert res.headers['x-frame-options'] == 'DENY'
        assert "frame-ancestors 'none'" in res.headers['content-security-policy']


def test_live_page_uses_site_login_lifetime_and_rechecks_revocation(lab, monkeypatch):
    owner = lab.owner()
    before = devices.now()
    d = signed_in(lab, owner)
    h = context(d, page(d))
    with auth._connect() as db:
        row = db.execute("SELECT created,access_until FROM site_devices WHERE id=?", (d.device,)).fetchone()
    assert row[0] >= before
    assert row[1] - row[0] == pytest.approx(min(auth._SESSION_TTL_SECONDS, 7 * 86400))
    with monkeypatch.context() as clock:
        for elapsed in (301, 601, 901, 1800):
            clock.setattr(site_identity, "now", lambda: before + elapsed)
            assert context(d, h) == h
            assert d.client.get("/api/sessions", headers=h).status_code == 200
    # A saved device can start a fresh page even after access itself expired.
    with auth._connect() as db:
        db.execute("UPDATE site_devices SET access_until=? WHERE id=?", (before-1, d.device))
        db.commit()
    assert d.client.get("/api/auth/me", headers=h).status_code == 401
    result = d.refresh(workspace_session="web")
    assert result.json()["workspace_session"] == "web"
    d.adopt(result)
    h.update(d.auth)
    assert context(d, h) == h
    owner.call("devices/" + d.device, "DELETE")
    assert d.client.get("/api/sessions", headers=h).status_code == 401
    assert d.refresh(workspace_session="web").status_code == 401


def test_only_workspace_login_can_refresh_as_a_workspace(lab, monkeypatch):
    owner = lab.owner()
    monkeypatch.setattr(auth, "_SESSION_TTL_SECONDS", 7200)
    for full in (False, True):
        d = signed_in(lab, owner) if full else Device(lab, owner).connect()
        lifetime = 7200 if full else 300
        with auth._connect() as db:
            r = db.execute("SELECT access_until-created FROM site_devices WHERE id=?", (d.device,)).fetchone()
        assert r[0] == pytest.approx(lifetime)
        next_session = d.refresh(workspace_session="web").json()
        assert (next_session.get("workspace_session") == "web") is full
        assert next_session["expires_at"] - devices.now() == pytest.approx(lifetime, abs=3)


def test_workspace_login_survives_server_restart_and_still_obeys_revocation(sites):
    with sites() as first:
        d = signed_in(first, first.owner())
        headers = context(d, page(d))
    with sites() as second:
        d.client = second.client()
        assert context(d, headers) == headers
        d.adopt(d.refresh(workspace_session="web"))
        assert context(d, page(d))
        second.owner().call("devices/" + d.device, "DELETE")
        assert d.refresh(workspace_session="web").status_code == 401


def test_distinct_workspace_grant_origin_and_privilege(lab):
    owner = lab.owner()
    old = Device(lab, owner).connect()
    assert old.client.get("/api/sessions", headers=page(old)).status_code == 403
    d = signed_in(lab, owner)
    h = page(d)
    assert d.client.get("/api/sessions", headers=d.auth).status_code == 403
    assert d.client.get("/api/sessions", headers=h | {"Origin": lab.origin}).status_code == 403
    assert owner.client.get("/api/sessions", headers=h).status_code == 403
    h = context(d, h)
    for path in ("devices", "tenants", "admin/users", "config/web-models", "v1/integrations", "desktop/space"):
        assert d.client.get("/api/" + path, headers=h).status_code == 403
    for path in ("devices/login", "auth/password", "devices/register", "auth/logout"):
        assert d.client.post("/api/" + path, json={}, headers=h).status_code == 403
    assert d.client.post("/api/workdirs", headers=page(d), json={"name": "blocked"}).status_code == 409
    assert d.client.post("/api/workdirs", headers=h | {"X-TCode-CSRF": "bad"}, json={}).status_code == 403
    assert d.client.post("/api/workdirs", headers=h | page(d), json={"name": "stale"}).status_code == 409
    assert d.client.post("/api/workdirs", headers=h, json={"name": "page-study"}).status_code == 200
    assert "page-study" in str(owner.get("workdirs"))


def test_real_web_session_socket_single_use_rotation_and_revoke(lab):
    web = lab.owner()
    _, sid = start(lab, web)
    d = signed_in(lab, web)
    h = context(d, page(d))
    assert d.client.get("/api/sessions/" + sid, headers=h).json()["session_id"] == sid
    result = d.client.post("/api/auth/socket", json={}, headers=h)
    assert result.status_code == 200
    ticket = result.json()["ticket"]
    url = lab.origin.replace("https", "wss") + "/ws/chat?protocol_version=2"
    def connect(headers):
        return d.client.websocket_connect(url, headers=headers, subprotocols=["tcode-v1", ticket])
    with pytest.raises(WebSocketDisconnect):
        with connect(page(d)):
            pytest.fail("ticket from another page")
    d.adopt(d.refresh())
    assert d.client.get("/api/auth/me", headers=h).status_code == 401
    h.update(d.auth)
    assert context(d, h) == h
    with connect(h) as ws:
        ws.send_json(dict(action="replay", session_id=sid, after_sequence=0))
        assert ws.receive_json()["type"] == "messages.snapshot"
    with pytest.raises(WebSocketDisconnect):
        with connect(h):
            pytest.fail("ticket reused")
    web.call("devices/" + d.device, "DELETE")
    assert d.client.get("/api/sessions/" + sid, headers=h).status_code == 401
    assert web.get("sessions/" + sid)["session_id"] == sid
