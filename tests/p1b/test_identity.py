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
