from tcode_agent.server import auth


def test_new_site_owner_and_tenant_boundary(lab):
    assert lab.client().get("/api/health").json() == {"status": "ok"}
    public = lab.client().get("/.well-known/tcode-configuration")
    assert public.status_code == 200, public.text
    assert public.json()["issuer"] == lab.origin
    owner = lab.owner()
    assert owner.user["site_admin"] and owner.user["role"] == "owner"
    assert owner.get("auth/me")["user"] == owner.user
    first = owner.tid
    owner.create("member@example.test")
    another = owner.call("tenants", tenant_id="other", name="Other")["tenant"]["tenant_id"]
    assert another.startswith("t-") and another != first
    member = lab.web("member@example.test")
    assert not member.user["site_admin"]
    member.switch(another, 403)
    member.switch("unknown", 403)
    assert member.get("auth/me")["user"]["tenant_id"] == first
    owner.switch(another)
    assert owner.tid == another
    restricted = lab.owner()
    assert restricted.tid == ""
    restricted.get("sessions", 403)
    assert len(restricted.get("tenants")["tenants"]) == 2
    restricted.switch(first)
    assert restricted.tid == first
    with auth._connect() as db:
        assert db.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 2


def test_admin_only_policy_account_and_role_matrix(sites):
    with sites(TCODE_SITE_REGISTRATION="admin") as lab:
        root = lab.owner()
        m = "tenants/" + root.tid + "/members/"
        accounts = {}
        for role in ("member", "admin", "owner"):
            email = role + "@other.test"
            uid = root.create(email, role="member" if role == "owner" else role)["user_id"]
            if role == "owner":
                root.call(m + uid, "PATCH", role="owner")
            caller = lab.web(email)
            assert caller.user["role"] == role and not caller.user["site_admin"]
            caller.call("admin/users", status=403, email=role+"@fake.test", password=lab.password)
            caller.call(m[:-1], status=403, email="new@example.test", role="owner")
            caller.call(m + uid, "PATCH", 403 if role == "member" else 409, role="owner")
            caller.call("tenants", status=403, tenant_id="x", name="X")
            for path in ("config/web-models", "config/websearch", "config/internet-content",
                         "artifact-services/config", "mcp/config", "admin/runtime-capacity"):
                caller.get(path, 403)
                caller.call(path, "PUT", 403)
            caller.call("tenants/"+root.tid+"/invitations", email="other@lab.test", status=403)
            accounts[role] = caller
        accounts["admin"].call(m + root.uid, "DELETE", 403)
        root.call("admin/users", status=400, email="b@example.test", user_id="a", password=lab.password)
        root.call("admin/users", status=409, email="MEMBER@other.test", password=lab.password)
        root.call("tenants/" + root.tid, "DELETE", 403)
        with auth._connect() as db:
            assert db.execute("SELECT count(*) FROM users").fetchone()[0] == 4


def test_invite_single_commit_corrupt_expired_revoked_and_lost_response(lab):
    import secrets
    from concurrent.futures import ThreadPoolExecutor
    owner = lab.owner()
    email = "new@other.test"
    invalid = owner.invite(email)
    owner.call(f"tenants/{owner.tid}/invitations/" + invalid["id"], "DELETE")
    expired = owner.invite(email)
    with auth._connect() as db:
        db.execute("UPDATE site_invites SET expires=0 WHERE id=?", (expired["id"],))
    post = dict(email=email, password=lab.password, request_id=secrets.token_urlsafe())
    browser = lab.web()
    for token in ("wrong", invalid["invitation"], expired["invitation"]):
        browser.call("invitations/accept", status=403, invitation=token, **post)
    valid = owner.invite(email)
    post["invitation"] = valid["invitation"]
    browser.call("invitations/accept", status=403, **(post | {"email": "someone@other.test"}))
    clients = [browser, lab.web(), lab.web()]
    with ThreadPoolExecutor(3) as pool:
        results = list(pool.map(lambda c: c.client.post("/api/invitations/accept", headers=c.headers, json=post),
                                clients))
    assert sorted(r.status_code for r in results) == [200, 403, 403]
    retry = lab.web(email)
    assert retry.call("invitations/accept", invitation=post["invitation"], request_id=post["request_id"]) == {
        "status": "accepted", "tenant_id": owner.tid}
    retry.call("invitations/accept", invitation=post["invitation"], request_id=secrets.token_urlsafe(), status=403)
    with auth._connect() as db:
        assert [db.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in
                ("users", "tenant_memberships", "tenants", "site_devices")] == [2, 2, 1, 0]
        assert db.execute("SELECT count(*) FROM site_invites WHERE status='consumed'").fetchone()[0] == 1
        assert post["invitation"] not in str([tuple(r) for r in db.execute("SELECT * FROM site_invites")])


def test_role_change_removal_private_recovery_and_no_old_grants(lab):
    import secrets
    root = lab.owner()
    email = "person@lab.test"
    uid = root.create(email)["user_id"]
    a = lab.web(email)
    path = f"tenants/{root.tid}/members/" + uid
    root.call(path, "PATCH", role="admin")
    a.get("auth/me", 401)
    elevated = lab.web(email)
    assert elevated.user["role"] == "admin"
    old = root.invite(email)
    root.call(path, "DELETE")
    elevated.get("auth/me", 401)
    blank = lab.web(email)
    assert not blank.tid
    blank.get("sessions", 403)
    blank.call("invitations/accept", invitation=old["invitation"], request_id=secrets.token_urlsafe(), status=403)
    root.call(f"tenants/{root.tid}/invitations", email=email, status=409)
    invitation = root.invite(email, recover_private=True)
    args = dict(invitation=invitation["invitation"], request_id=secrets.token_urlsafe())
    blank.call("invitations/accept", status=409, **args)
    blank.call("invitations/accept", recover_private=True, **args)
    assert blank.user["role"] == "member" and blank.uid == uid
    elevated.get("auth/me", 401)


def test_cookie_preflight_context_and_site_isolation(sites):
    with sites() as s1:
        web = s1.web()
        url = "/api/auth/login"
        params = {"email": "owner@example.test", "password": s1.password}
        response = web.client.post(url, headers=web.headers, json=params)
        web.adopt(response.json())
        cookie = response.headers.get_list("set-cookie")[0].lower()
        for part in ("__host-tcode_session=", "httponly", "secure", "samesite=lax", "path=/"):
            assert part in cookie
        assert "domain" not in cookie
        for headers in ({"origin": "https://evil.test"}, {"host": "evil.test"},
                        {"x-tcode-csrf": "none"}, {"x-forwarded-host": "lab.test"}):
            assert web.client.post("/api/workdirs", json={"name": "X"},
                                   headers=web.headers | headers).status_code == 403
        assert web.client.options(url, headers={"origin": "https://evil.test"}).status_code == 403
        changed = web.headers.copy()
        changed.pop("x-tcode-context-version")
        assert web.client.post("/api/workdirs", json={"name": "X"}, headers=changed).status_code == 409
        web.call("tenants", tenant_id="second", name="Second")
        new = next(t["tenant_id"] for t in web.get("tenants")["tenants"] if t["slug"] == "second")
        old = web.headers.copy()
        first = web.tid
        web.switch(new)
        web.switch(first)
        assert web.headers != old
        for path in ("workdirs", "sessions", "auth/socket", "files/upload", "chat/permission"):
            assert web.client.post("/api/" + path, headers=old, json={}).status_code == 409
        web.call("workdirs", name="First")
        for path in ("sessions", "workdirs", "tenants", "models", "config/web-models", "mcp/tools",
                     "devices", "runtime/jobs/nonexistent"):
            assert s1.client().get("/api/" + path).status_code == 401
    with sites("second") as s2:
        assert s2.owner().user["instance_id"] != web.user["instance_id"]
        c = s2.client()
        for cookie in web.client.cookies.jar:
            c.cookies.set(cookie.name, cookie.value)
        assert c.get("/api/auth/me").status_code == 401


def test_trusted_proxy_origin_survives_second_admission(sites):
    from fastapi.testclient import TestClient
    from tcode_agent.server.app import app
    from tcode_agent.server.site_identity import PRE_COOKIE
    with sites(TCODE_SITE_PROXY="127.0.0.1") as lab:
        client = TestClient(app, base_url="http://lab.test", client=("127.0.0.1", 8443))
        headers = {"X-Forwarded-Proto": "https", "X-Forwarded-For": "192.0.2.4", "Origin": lab.origin}
        ctx = client.get("/api/auth/context", headers=headers)
        assert ctx.status_code == 200
        assert "secure" in ctx.headers["set-cookie"].lower()
        headers.update({"X-TCode-CSRF": ctx.json()["csrf_token"], "Cookie": f"{PRE_COOKIE}={client.cookies[PRE_COOKIE]}"})
        data = {"email": "owner@example.test", "password": lab.password}
        for override in [{"X-Forwarded-Proto": "http"}, {"X-Forwarded-For": "1.2.3.4,1.1.1.1"},
                         {"Origin": "https://not-there.test"}]:
            assert client.post("/api/auth/login", headers=headers | override, json=data).status_code == 403
        assert client.post("/api/auth/login", headers=headers, json=data).status_code == 200
        assert client.post("/api/auth/login", headers=headers, json=data).status_code == 403

def test_private_site_origin_is_dedicated_canonical_https():
    import pytest
    from tcode_agent.maintenance.paths import Blocked
    from tcode_agent.server.server_discovery import _parse

    def parse(authority, mode='lab'):
        return _parse('https://' + authority, 'Lab', 'invite', '127.0.0.1', mode)
    assert parse('10.20.30.40:18663').origin == 'https://10.20.30.40:18663'
    assert parse('172.16.0.12:443').host == '172.16.0.12'
    assert parse('192.168.1.180').host == '192.168.1.180'
    assert parse('lab.example.org:8888').host == 'lab.example.org:8888'
    for value in ('127.0.0.1', '169.254.169.254', '100.100.100.200', '1.1.1.1', '10.2',
                  '[::ffff:10.20.30.40]', '10.20.30.40.', '0x0a.1.1.1', '010.20.30.40',
                  '１０.20.30.40', '10.20.30.40:0443', '10.20.30.40:0', '10.20.30.40:65536'):
        with pytest.raises(Blocked):
            parse(value)
    with pytest.raises(Blocked):
        parse('10.20.30.40', 'public')
