"""Public synthetic provider. No credentials, services or private repositories are required."""
from base64 import urlsafe_b64encode
from hashlib import sha256
from urllib.parse import parse_qsl, urlsplit
from uuid import uuid4

from fastapi import HTTPException
import pytest

from tcode_agent.server import external_provider as external
from tcode_agent.server import site_identity as identity


class Example:
    def __init__(self):
        self.subject = str(uuid4())
        self.codes = {}
        self.grants = {}
        self.binding = None
        self.calls = []
        self.override = {}

    def approve(self, web, intent="login", **extra):
        params = {} if intent == "login" else {"password": web.password}
        url = web.call("auth/external/start", intent=intent, **params, **extra)["authorize"]
        target = urlsplit(url)
        assert target.netloc == "identity.example.test" and target.path == "/authorize"
        assert web.password not in url and "code_verifier" not in url
        request = dict(parse_qsl(target.query))
        assert request["code_challenge_method"] == "S256"
        assert request["redirect_uri"] == web.origin + external.CALLBACK
        code = identity.secret()
        self.codes[code] = request
        return dict(issuer="https://identity.example.test", state=request["state"], code=code)

    def respond(self, name, **payload):
        self.calls.append(name)
        if name == "inspect":
            row = self.grants.get(payload["grant_id"])
            return {"active": bool(row), **(row or {})}
        if name == "revoke":
            assert self.binding["link_id"] == payload["link_id"]
            self.grants.clear()
            self.binding = None
            return {"revoked": True}
        assert name == "exchange"
        data = self.codes.pop(payload["code"])
        for key in ("nonce", "intent", "redirect_uri", "state"):
            assert payload[key] == data[key]
        assert data["code_challenge"] == urlsafe_b64encode(
            sha256(payload["code_verifier"].encode()).digest()).decode().rstrip("=")
        if data["intent"] == "link":
            self.binding = dict(user_id=payload["user_id"], tenant_id=payload["tenant_id"],
                                link_id=str(uuid4()), issuer="https://identity.example.test",
                                audience=data["client_id"], subject=self.subject)
        if not self.binding:
            raise HTTPException(403, "not linked")
        result = dict(**self.binding, intent=data["intent"], nonce=data["nonce"], scope="site.login",
                      expires_at=int(identity.now()) + 600, grant_id=str(uuid4()))
        self.grants[result["grant_id"]] = result
        return {**result, **self.override}


@pytest.fixture
def example(tmp_path, monkeypatch):
    fake = Example()
    key = tmp_path / "identity-credential"
    key.write_text(identity.secret())
    key.chmod(0o600)
    monkeypatch.setattr(external.Provider, "request", lambda self, *a, **kw: fake.respond(*a, **kw))
    fake.options = dict(TCODE_SITE_IDENTITY_ISSUER="https://identity.example.test",
                        TCODE_SITE_IDENTITY_KEY_FILE=str(key))
    return fake


def test_explicit_link_issuance_cross_tenant_rejection_revoke_and_local_fallback(sites, example):
    with sites(**example.options) as lab:
        local, user = lab.owner(), lab.web()
        assert not example.calls
        user.call("auth/external/complete", status=403, **example.approve(user))
        local.call("auth/external/start", status=400, intent="link", password="wrong")
        local.call("auth/external/start", status=400, intent="link", password=local.password, role="owner")
        code = example.approve(local, "link")
        assert local.call("auth/external/complete", **code) == {"linked": True}
        assert local.get("auth/context")["external_identity"]["linked"]
        local.call("auth/external/complete", status=403, **code)
        for change in ({"issuer":"https://wrong.test"}, {"audience":"other"}, {"scope":"admin"},
                       {"expires_at":0}, {"nonce":"stale"}, {"user_id":"different"},
                       {"tenant_id":"other"}, {"subject":str(uuid4())}):
            example.override = change
            result = user.client.post(external.PREFIX+"/complete", headers=user.headers,
                                      json=example.approve(user))
            assert result.status_code == 403
        example.override = {}
        proof = example.approve(user)
        result = user.call("auth/external/complete", **proof)
        assert user.uid == local.uid and user.tid == local.tid
        assert user.get("auth/context")["external_identity"]["external_session"]
        user.switch(user.tid, status=403)
        assert not user.get("auth/me")["user"]["site_admin"]
        for path in ("tenants", "admin/users", "v1/integrations"):
            user.call(path, status=403)
        user.call("devices/" + "a" * 32, "DELETE", status=403)
        user.call("auth/password", status=403, current_password=user.password, new_password=identity.secret())
        user.call("auth/external/start", status=403, intent="link", password=user.password)
        local.call("auth/external/unlink", password=local.password)
        user.get("auth/me", 401)
        assert local.get("auth/me")["user"]["user_id"] == local.uid
