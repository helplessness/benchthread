"""Native login, cookie and WebSocket never share credentials."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import secrets

import pytest
from starlette.websockets import WebSocketDisconnect

from tcode_agent.server import auth


class Device:
    def __init__(self, lab, user, *, installation=None):
        self.client = lab.client()
        self.web = user
        self.params = dict(instance_id=user.user["instance_id"], issuer=lab.origin, audience=lab.origin)
        self.installation = installation or secrets.token_urlsafe(32)
        self.credentials = dict(installation=self.installation, email=user.user["email"],
                                password=user.password, tenant_id=user.tid)

    def post(self, path, body):
        return self.client.post("/api/devices/" + path, json=self.params | body)

    def login(self, **extra):
        return self.post("login", self.credentials | extra)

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
        return self.adopt(self.login())

    def me(self, status=200):
        res = self.client.get("/api/auth/me", headers=self.auth)
        assert res.status_code == status
        return res.json()

    def refresh(self, **opts):
        return self.post("refresh", self.renew | opts)


def test_direct_login_checks_station_password_and_tenant(lab):
    owner = lab.owner()
    d = Device(lab, owner)
    for name in ("instance_id", "issuer", "audience", "tenant_id"):
        assert d.login(**{name: "elsewhere"}).status_code == 403
    assert d.login(password="wrong").status_code == 401
    assert d.login(user_id=owner.uid).status_code == 400
    body = d.params | d.credentials
    for headers in ({"Origin": lab.origin}, {"Cookie": "a=b"}, {"Authorization": "Bearer other"},
                    {"X-TCode-Studio": "a"*64}):
        assert d.client.post("/api/devices/login", headers=headers, json=body).status_code == 403
    assert not owner.get("devices")["devices"]
    d.connect().me()
    assert not d.client.cookies


def test_native_invite_is_consumed_once_and_browser_can_login(lab):
    owner = lab.owner()
    d = Device(lab, owner)
    email = "new-invite@example.test"
    invitation = owner.invite(email)["invitation"]
    args = dict(installation=d.installation, email=email, password=lab.password, invitation=invitation,
                request_id=secrets.token_urlsafe(24), workspace_session="web")
    assert d.post("register", args | {"email": "wrong@example.test"}).status_code == 403
    assert d.post("register", args | {"password": "short"}).status_code == 400
    d.adopt(d.post("register", args))
    assert d.me()["user"]["email"] == email
    assert d.post("register", args).status_code == 403
    assert lab.web(email).uid == d.renew["user_id"]
    assert not d.client.cookies


def test_native_respects_admin_only_policy(sites):
    with sites(TCODE_SITE_REGISTRATION="admin") as site:
        d = Device(site, site.owner())
        assert d.post("register", dict(installation=d.installation)).status_code == 403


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
    pending = Device(lab, second)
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
    assert other.refresh().status_code == pending.login().status_code == 401
    web = lab.web()
    web.login(first.user["email"], status=401)
    web.login(first.user["email"], password=body["new_password"])
    for path in ("auth/recovery", "auth/reset", "registration/start", "registration/complete"):
        assert lab.client().post("/api/" + path).status_code == 403

def test_restart_preserves_devices_but_invalidates_socket_tickets(sites):
    with sites() as first:
        user = first.owner()
        active = Device(first, user).connect()
        user.call("auth/socket")
        assert active.refresh(generation=2**1024).status_code == 400
        with auth._connect() as db:
            assert db.execute("SELECT COUNT(*) FROM site_ephemeral WHERE purpose='socket'").fetchone()[0] == 1
    with sites() as second:
        active.client = second.client()
        active.adopt(active.refresh()).me()
        with auth._connect() as db:
            assert db.execute("SELECT COUNT(*) FROM site_ephemeral WHERE purpose='socket'").fetchone()[0] == 0
