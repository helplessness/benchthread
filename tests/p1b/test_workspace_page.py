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
