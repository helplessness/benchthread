"""Desktop uses ordinary Web endpoints, with a separately consented page identity."""
import secrets

import pytest
from starlette.websockets import WebSocketDisconnect

from test_devices import Device
from test_surface import start


def approved(lab, owner, *, full=True):
    d = Device(lab, owner)
    grant = owner.call("devices/approve", request_id=d.request, tenant_id=owner.tid,
                       allow=True, workspace_access=True, web_workspace=full)
    d.material = dict(grant["fields"], redirect_uri=d.redirect, verifier=d.verifier)
    return d.adopt(d.exchange())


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
