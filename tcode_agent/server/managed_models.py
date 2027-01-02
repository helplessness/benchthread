"""Opt-in station catalog for immutable, operator-provisioned Chat Completions routes."""
from __future__ import annotations

import asyncio
from contextlib import aclosing
import hmac
import os
import re
import sqlite3
from typing import Literal
from uuid import uuid4

from cryptography.exceptions import InvalidTag
from fastapi import HTTPException
from pydantic import Field, SecretStr

from ..protocol.inference import SHA, Completion, RequestBody, Strict, Text, canonical, decode, digest
from ..providers.web_model_transport import validate_base_url
from . import auth, site_identity, site_metering
from .external_provider import provider
from .server_discovery import site
from .site_identity import require
from .site_secrets import cipher

KEY = "TCODE_SITE_MODEL_KEY_FILE"
PATH = "/api/auth/external/resources/model-admin"
MAX_BYTES = 16384
RESOURCE = r"^bt-official/[a-f0-9]{32}$"
UNAVAILABLE = "模型接入暂不可用"
TABLE = """CREATE TABLE IF NOT EXISTS site_managed_models(
    resource TEXT PRIMARY KEY, sealed BLOB NOT NULL, created_at INTEGER NOT NULL)"""


def reserved(ref):
    return re.fullmatch(RESOURCE, ref) is not None


def admit(headers):
    issuer = provider()
    require(issuer and site_metering.enabled() and os.getenv(KEY), 404)
    values = headers.getlist("authorization")
    require(len(values) == 1 and hmac.compare_digest(values[0].encode(), ("Site " + issuer.key).encode()), 403)
    require(headers.getlist("content-type") == ["application/json"] and
            not any(k in headers for k in ("origin", "cookie", "x-tcode-studio", "x-artifact-token",
                                           "sec-fetch-site", "content-encoding")))
    return issuer


class Connection(Strict):
    label: str = Field(min_length=1, max_length=64)
    provider: str = Field(min_length=1, max_length=64)
    upstream: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_./:+@-]{0,191}$")
    base_url: str = Field(min_length=9, max_length=1024, repr=False)
    credential: SecretStr = Field(min_length=1, max_length=4096, repr=False)
    tools: bool
    vision: bool

    def metadata(self):
        return self.model_dump(exclude={"credential"})

    def resource(self):
        return "bt-official/" + digest(self.metadata())[7:39]

    def target(self):
        from .inference_catalog import target
        url = validate_base_url(self.base_url, allow_loopback=False)
        key = self.credential.get_secret_value()
        if (not re.fullmatch(r"[!-~]+", key) or not self.provider.isprintable()
                or key.encode() in canonical(self.metadata())):
            raise ValueError()
        # Do not resolve environment-variable references in operator input.
        rule = dict(recipient="官方云端 · " + self.label, tools=self.tools, vision=self.vision,
                    members={"authorization": "external"})
        return target(self.resource(), self.upstream, rule, dict(name=self.label, supports_images=self.vision),
                      url, "@ai-sdk/openai-compatible", digest(self.metadata()), key)


class Command(Strict):
    site_instance_id: str
    action: Literal["install", "test"]
    connection: Connection | None = None
    resource: str | None = Field(default=None, min_length=3, max_length=193)
    version: str | None = Field(default=None, pattern=SHA)


def _aad(issuer, ref):
    return canonical(["station-model-v1", issuer.issuer, site().instance, ref])


def _read(issuer, ref, sealed):
    data = cipher(KEY).decrypt(sealed[:12], sealed[12:], _aad(issuer, ref))
    value = Connection.model_validate(decode(data))
    if value.resource() != ref:
        raise ValueError()
    return value


def _rows(db, ref=None):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='site_managed_models'").fetchone():
        return []
    return db.execute("SELECT resource,sealed FROM site_managed_models WHERE ? IS NULL OR resource=?",
                      (ref, ref)).fetchall()


def exports(principal):
    if not os.getenv(KEY) or not site_metering.enabled() or not (issuer := provider()):
        return {}
    if not principal.external and not site_identity.is_admin(principal.user):
        return {}
    with auth._connect() as db:
        rows = _rows(db)
    result = {}
    for ref, sealed in rows:
        try:
            result[ref] = _read(issuer, ref, sealed).target()
        except (ValueError, InvalidTag, TypeError):
            # A damaged credential must neither erase healthy routes nor
            # permit an unmetered local fallback for this reserved name.
            continue
    return result


def _stored(issuer, ref):
    with auth._connect() as db:
        rows = _rows(db, ref)
        return _read(issuer, *rows[0]) if rows else None


def _install(issuer, spec):
    ref = spec.resource()
    nonce = os.urandom(12)
    data = canonical(dict(spec.metadata(), credential=spec.credential.get_secret_value()))
    sealed = nonce + cipher(KEY).encrypt(nonce, data, _aad(issuer, ref))
    with site_identity.transaction() as db:
        db.execute(TABLE)
        rows = _rows(db, ref)
        if rows:
            require(_read(issuer, *rows[0]) == spec, 409, "模型连接已存在")
            return
        require(db.execute("SELECT count(*) FROM site_managed_models").fetchone()[0] < 128, 409)
        db.execute("INSERT INTO site_managed_models VALUES (?,?,unixepoch())", (ref, sealed))


async def _probe(target):
    from .inference_api import _upstream
    body = RequestBody(profile="jcs-v1", inference_id=uuid4().hex, model=target.public["id"],
                       version=target.public["version"], purpose="chat", max_tokens=32, tools=[],
                       messages=[Text(role="user", content="Reply only with OK.")])
    result = Completion((), metered=True)
    async with asyncio.timeout(18), aclosing(_upstream(target, body, lambda: None)) as stream:
        async for part in stream:
            result.feed(part)
    result.finish()
    return site_metering.verified_counts(result.usage)


async def manage(request):
    from .resource_access import binding, policy
    from .inference_api import ProviderDenied
    from .inference_catalog import _target
    issuer = admit(request.headers)
    try:
        body = Command.model_validate(decode(await request.body()))
        require(body.site_instance_id == site().instance, 409)
        install = body.action == "install"
        require(install == bool(body.connection) and install != bool(body.resource) and install != bool(body.version), 422)
        ref = body.connection.resource() if install else body.resource
        cipher(KEY)  # Reject before contacting an upstream if storage is unavailable.
        config = policy().get("inference", {})
        rule = config.get("site_inference", {}).get(ref)
        if not reserved(ref):
            # Only an exact, previously exported station binding can be probed.
            # No access to personal providers, user credentials or local workspaces.
            require(not install and isinstance(rule, dict) and isinstance(rule.get("members"), dict), 404)
            require(not config["provider"][ref.split("/", 1)[0]]["options"].get("webModelService"), 403)
            target = _target(ref, rule, config)
        else:
            require(rule is None, 409)
            stored = await asyncio.to_thread(_stored, issuer, ref)
            if install and stored:
                require(stored == body.connection, 409, "模型连接已存在")
            spec = body.connection if install else stored
            require(spec, 404)
            target = spec.target()
        require(install or body.version == target.public["version"], 409)
    except HTTPException:
        raise
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError, InvalidTag, sqlite3.Error):
        raise HTTPException(422, UNAVAILABLE) from None
    if not install or not stored:
        try:
            counts = await _probe(target)
        except ProviderDenied:
            raise HTTPException(422, "provider_denied") from None
        except Exception:
            # Provider errors, response bodies and validation input stay private.
            raise HTTPException(422, "连接失败或无法核验用量") from None
        require(counts, 422, "usage_missing")
        require(admit(request.headers) == issuer, 409)
        if install:
            try:
                await asyncio.to_thread(_install, issuer, spec)
            except (ValueError, InvalidTag, sqlite3.Error):
                raise HTTPException(503, UNAVAILABLE) from None
    return {"site": site().instance, "binding": binding("model", target.public)}
