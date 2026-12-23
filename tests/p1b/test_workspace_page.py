"""Desktop uses ordinary Web endpoints, with a separately consented page identity."""
import secrets

import pytest
from starlette.websockets import WebSocketDisconnect

from tcode_agent.server import auth, desktop_authorization as devices, site_identity
from test_devices import Device
from test_surface import start


def approved(lab, owner, *, full=True, **extra):
    d = Device(lab, owner)
    grant = owner.call("devices/approve", request_id=d.request, tenant_id=owner.tid,
                       allow=True, workspace_access=True, web_workspace=full)
    d.material = dict(grant["fields"], redirect_uri=d.redirect, verifier=d.verifier)
    return d.adopt(d.exchange(**extra))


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


def test_live_page_uses_site_login_lifetime_and_rechecks_revocation(lab, monkeypatch):
    owner = lab.owner()
    before = devices.now()
    d = approved(lab, owner, workspace_session="web")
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


def test_only_explicit_workspace_consent_can_request_long_session(lab, monkeypatch):
    owner = lab.owner()
    monkeypatch.setattr(auth, "_SESSION_TTL_SECONDS", 7200)
    for full, requested in [(False, "web"), (True, "legacy"), (True, "web")]:
        d = approved(lab, owner, full=full, workspace_session=requested)
        lifetime = 7200 if full and requested == "web" else 300
        with auth._connect() as db:
            r = db.execute("SELECT access_until-created FROM site_devices WHERE id=?", (d.device,)).fetchone()
        assert r[0] == pytest.approx(lifetime)
        next_session = d.refresh(workspace_session="web").json()
        assert (next_session.get("workspace_session") == "web") is full
        assert next_session["expires_at"] - devices.now() == pytest.approx(7200 if full else 300, abs=3)


def test_distinct_workspace_grant_origin_and_privilege(lab):
    owner = lab.owner()
    for old in [Device(lab, owner).connect(), approved(lab, owner, full=False)]:
        assert old.client.get("/api/sessions", headers=page(old)).status_code == 403
    d = approved(lab, owner)
    h = page(d)
    assert d.client.get("/api/sessions", headers=d.auth).status_code == 403
    assert d.client.get("/api/sessions", headers=h | {"Origin": lab.origin}).status_code == 403
    assert owner.client.get("/api/sessions", headers=h).status_code == 403
    h = context(d, h)
    for path in ("devices", "tenants", "admin/users", "config/web-models", "v1/integrations", "desktop/space"):
        assert d.client.get("/api/" + path, headers=h).status_code == 403
    for path in ("devices/begin", "auth/password", "devices/approve", "auth/logout"):
        assert d.client.post("/api/" + path, json={}, headers=h).status_code == 403
    assert d.client.post("/api/workdirs", headers=page(d), json={"name": "blocked"}).status_code == 409
    assert d.client.post("/api/workdirs", headers=h | {"X-TCode-CSRF": "bad"}, json={}).status_code == 403
    assert d.client.post("/api/workdirs", headers=h | page(d), json={"name": "stale"}).status_code == 409
    assert d.client.post("/api/workdirs", headers=h, json={"name": "page-study"}).status_code == 200
    assert "page-study" in str(owner.get("workdirs"))


def test_real_web_session_socket_single_use_rotation_and_revoke(lab):
    web = lab.owner()
    _, sid = start(lab, web)
    d = approved(lab, web)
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
