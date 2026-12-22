"""Native exchange, cookie and WebSocket never share credentials."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import secrets

import pytest
from starlette.websockets import WebSocketDisconnect

from tcode_agent.server import auth, desktop_authorization as devices


class Device:
    def __init__(self, lab, user, *, installation=None):
        self.client = lab.client()
        self.web = user
        self.params = dict(instance_id=user.user["instance_id"], issuer=lab.origin, audience=lab.origin)
        self.verifier = secrets.token_urlsafe(32)
        self.state = secrets.token_urlsafe(32)
        self.installation = installation or secrets.token_urlsafe(32)
        self.redirect = "http://127.0.0.1:39712/tcode/return/" + secrets.token_urlsafe(24)
        self.request = self.begin().json()["request_id"]

    def begin(self, **opts):
        return self.post("begin", dict(redirect_uri=self.redirect, challenge=devices._challenge(self.verifier),
                                       state=self.state, method="S256", scope="account") | opts)

    def post(self, path, body):
        return self.client.post("/api/devices/" + path, json=self.params | body)

    def approve(self, allow=True, status=200):
        response = self.web.call("devices/approve", status=status, request_id=self.request,
                                 tenant_id=self.web.tid, allow=allow)
        if status != 200:
            return
        assert response["redirect_uri"] == self.redirect
        fields = response["fields"]
        assert fields.pop("iss") == self.params["issuer"] and fields["state"] == self.state
        self.material = fields | dict(redirect_uri=self.redirect, verifier=self.verifier)
        assert ("code" in fields) == allow
        return self

    def exchange(self, **extra):
        return self.post("exchange", self.material | dict(installation=self.installation,
                         user_id=self.web.uid, tenant_id=self.web.tid) | extra)

    def adopt(self, response):
        assert response.status_code == 200, response.status_code
        data = response.json()
        self.auth = {"Authorization": "Bearer " + data["access_token"]}
        self.device = data["device_id"]
        self.renew = dict(installation=self.installation, refresh_token=data["refresh_token"],
                          generation=data["generation"], user_id=data["user"]["user_id"],
                          tenant_id=data["user"]["tenant_id"], device_id=self.device)
        return self

    def connect(self):
        self.approve()
        return self.adopt(self.exchange())

    def me(self, status=200):
        res = self.client.get("/api/auth/me", headers=self.auth)
        assert res.status_code == status
        return res.json()

    def refresh(self, **opts):
        return self.post("refresh", self.renew | opts)


def test_refuse_timeout_cancel_issuer_state_pkce_replay(lab, monkeypatch):
    owner = lab.owner()
    d = Device(lab, owner)
    assert d.begin(redirect_uri="https://lab.test").status_code == 400
    assert d.begin(method="plain").status_code == 400
    d.approve(False)
    d.approve(status=409)
    dropped = Device(lab, owner).approve()
    assert dropped.post("cancel", dropped.material).status_code == 200
    assert dropped.exchange().status_code == 401
    timed = Device(lab, owner).approve()
    with monkeypatch.context() as m:
        m.setattr(devices, "now", lambda: 1e11)
        assert timed.exchange().status_code == 401

    check = Device(lab, owner).approve()
    for k in ("state", "redirect_uri", "verifier", "code", "audience", "issuer", "user_id", "tenant_id", "instance_id"):
        assert check.exchange(**{k: secrets.token_urlsafe(32)}).status_code in (401, 403)
    assert not owner.get("devices")["devices"]
    assert check.post("inspect", check.material).json()["user"]["user_id"] == owner.uid
    check.adopt(check.exchange())
    assert check.exchange().status_code == 401
    assert len(owner.get("devices")["devices"]) == 1


def test_two_devices_live_revoke_expiry_and_cookie_separation(lab, monkeypatch):
    owner = lab.owner()
    d1, d2 = (Device(lab, owner).connect() for _ in range(2))
    assert d1.device != d2.device
    for d in (d1, d2):
        assert d.me()["user"]["device_id"] == d.device
        assert not d.client.cookies
        assert d.client.get("/api/sessions", headers=d.auth).status_code == 403
        assert owner.client.get("/api/auth/me", headers=d.auth).status_code == 403
        assert d.client.get("/api/tenants", headers=d.auth).status_code == 200
    assert d1.client.delete("/api/devices/" + d2.device, headers=d1.auth).status_code == 403
    with d2.client.websocket_connect(lab.origin.replace("https", "wss") + "/ws/device", headers=d2.auth) as ws:
        assert ws.receive_json()["device_id"] == d2.device
        owner.call("devices/" + d2.device, "DELETE")
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()
    d2.me(401)
    assert d2.refresh().status_code == 401
    assert d2.client.post("/api/auth/password", headers=d2.auth, json={}).status_code == 401
    d1.me()
    with auth._connect() as db:
        db.execute("UPDATE site_devices SET refresh_until=0 WHERE id=?", (d1.device,))
    d1.me(401)
    assert d1.refresh().status_code == 401
    assert owner.get("auth/me")["user"] == owner.user


def test_concurrent_refresh_lost_result_and_reauthorization(lab):
    owner = lab.owner()
    device = Device(lab, owner).connect()
    with ThreadPoolExecutor(3) as pool:
        responses = list(pool.map(lambda _: device.refresh(), range(3)))
    assert sorted(r.status_code for r in responses) == [200, 401, 401]
    assert device.refresh().status_code == 401
    device.me(401)
    new = Device(lab, owner, installation=device.installation).connect()
    device.adopt(next(r for r in responses if r.status_code == 200))
    assert device.renew["generation"] == 2
    device.me(401)
    assert device.refresh().status_code == 401
    assert new.me()["user"]["device_id"] != device.device
    assert sum(d["active"] for d in owner.get("devices")["devices"]) == 1


@pytest.mark.parametrize("native", [False, True])
def test_password_from_each_side_revokes_every_old_credential(lab, native):
    first, second = lab.owner(), lab.owner()
    old = lab.owner()
    active = Device(lab, first).connect()
    pending = Device(lab, second).approve()
    other = Device(lab, second).connect()
    target = "auth/password"
    body = dict(current_password=lab.password, new_password="Fresh-pass!42.changed")
    invalid = dict(body, current_password="wrong password")
    if native:
        assert active.client.post("/api/" + target, headers=active.auth, json=invalid).status_code == 400
    else:
        first.call(target, status=400, **invalid)
    assert first.get("auth/me")["user"] == first.user
    second.get("auth/me")
    active.me()
    other.me()
    if native:
        result = active.client.post("/api/" + target, headers=active.auth, json=body)
        first.get("auth/me", 401)
        active.me(401)
        assert active.refresh().status_code == 401
        active.adopt(result).me()
    else:
        first.call(target, **body)
        first.get("auth/me")
        active.me(401)
        assert active.refresh().status_code == 401
    old.get("auth/me", 401)
    second.get("auth/me", 401)
    other.me(401)
    assert other.refresh().status_code == pending.exchange().status_code == 401
    web = lab.web()
    web.login(first.user["email"], status=401)
    web.login(first.user["email"], password=body["new_password"])
    for path in ("auth/recovery", "auth/reset", "registration/start", "registration/complete"):
        assert lab.client().post("/api/" + path).status_code == 403

def test_restart_preserves_devices_but_invalidates_pending_handshakes(sites):
    with sites() as first:
        user = first.owner()
        active = Device(first, user).connect()
        pending = Device(first, user).approve()
        user.call("auth/socket")
        assert active.refresh(generation=2**1024).status_code == 400
        with auth._connect() as db:
            assert db.execute("SELECT COUNT(*) FROM site_ephemeral WHERE purpose='socket'").fetchone()[0] == 1
    with sites() as second:
        active.client = pending.client = second.client()
        assert pending.exchange().status_code == 401
        active.adopt(active.refresh()).me()
        with auth._connect() as db:
            assert db.execute("SELECT COUNT(*) FROM site_ephemeral WHERE purpose='socket'").fetchone()[0] == 0
