"""Optional identity provider transport. Never derive an issuer from a browser request."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import ssl
import time
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import HTTPException
import httpx

from .server_discovery import configured, site
from .site_identity import now, require

PREFIX = "/api/auth/external"
CALLBACK = PREFIX + "/callback"
PROOF = re.compile(r"[A-Za-z0-9_-]{43}")


@dataclass(frozen=True)
class Provider:
    issuer: str
    key: str = field(repr=False)
    ca: str = field(repr=False)

    @property
    def redirect(self):
        return site().origin + CALLBACK

    def request(self, name: str, **payload):
        # Only these typed accounting commands share the station credential.
        reservation = re.fullmatch(r"reservations/(res-[a-f0-9]{64})/(commit|release)", name)
        metered = reservation or name in ("admissions/check", "reservations", "usage-events", "compute/capacity")
        resources = bool(metered) or name in ("resources/catalog", "resources/authorize")
        headers = {"Authorization": "Site " + self.key}
        if reservation:
            headers["Idempotency-Key"] = ".".join(reservation.groups())
        elif name in ("reservations", "usage-events"):
            headers["Idempotency-Key"] = payload["request_key" if name == "reservations" else "event_id"]
        try:
            url = self.issuer + ("/internal/v1/" if metered else "/internal/v1/site-links/") + name
            started = time.monotonic()
            with httpx.Client(trust_env=False, follow_redirects=False, timeout=4,
                              verify=ssl.create_default_context(cafile=self.ca or None)) as client:
                with client.stream("POST", url, headers=headers,
                                   json={"site_instance_id": site().instance, **payload}) as res:
                    if resources and res.status_code in (400, 401, 403, 404, 409, 422, 429):
                        if res.status_code == 422 and "reasoning_effort" in payload:
                            raise HTTPException(422, "请刷新模型配置并核对推理强度")
                        if metered and res.status_code == 429:
                            raise HTTPException(429, "模拟额度不足，请查看当前权益")
                        status = {409: 409, 429: 429}.get(res.status_code, 403)
                        raise HTTPException(status, "资源不可用或目录已更新，请刷新后重新选择")
                    if res.status_code in (400, 401, 403, 404, 409):
                        raise HTTPException(403, "授权未生效，请确认账号已关联本站并重新授权")
                    require(res.status_code == 200, 503, "外部账号服务暂时不可用")
                    size = 0
                    parts = []
                    for chunk in res.iter_bytes():
                        require(time.monotonic() - started <= 8, 503, "外部账号服务暂时不可用")
                        size += len(chunk)
                        require(size <= (262_144 if resources else 16_384), 503, "外部账号响应超出限制")
                        parts.append(chunk)
                    import json
                    result = json.loads(b"".join(parts))
                    require(isinstance(result, dict), 503, "外部账号响应无效")
                    return result
        except (httpx.HTTPError, OSError, ValueError, RecursionError):
            raise HTTPException(503, "外部账号服务暂时不可用") from None


def provider() -> Provider | None:
    issuer = os.getenv("TCODE_SITE_IDENTITY_ISSUER", "")
    path = os.getenv("TCODE_SITE_IDENTITY_KEY_FILE", "")
    if not issuer or not path or not configured():
        return None
    key_file = Path(path)
    try:
        parts = urlsplit(issuer)
        host = parts.hostname or ""
        if (parts.port == 443 or "." not in host or len(host) > 253 or
                not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part)
                        for part in host.split("."))
                or issuer != "https://" + host + (f":{parts.port}" if parts.port else "")
                or issuer == site().origin or not key_file.is_absolute() or key_file.is_symlink()
                or not key_file.is_file() or key_file.stat().st_size > 512):
            return None
        key = key_file.read_text(encoding="ascii").strip()
        if re.fullmatch(r"[A-Za-z0-9_.-]{32,256}", key):
            return Provider(issuer, key, os.getenv("TCODE_SITE_IDENTITY_CA_FILE", ""))
    except (OSError, ValueError):
        pass
    return None


@dataclass(frozen=True)
class Grant:
    issuer: str
    subject: str
    audience: str
    tenant_id: str
    user_id: str
    link_id: str
    grant_id: str
    expires_at: int
    cloud_workspace: bool = False

    @classmethod
    def validate(cls, document, source):
        try:
            fields = {"cloud_workspace": False, **document}
            grant = cls(**{name: fields[name] for name in cls.__annotations__})
            if (document.get("scope") == "site.login" and type(grant.cloud_workspace) is bool
                    and grant.issuer == source.issuer
                    and grant.audience == site().instance and type(grant.expires_at) is int
                    and now() < grant.expires_at <= now() + 86400
                    and all(isinstance(v, str) and re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}", v)
                            for v in (grant.user_id, grant.tenant_id))
                    and all(isinstance(v, str) and str(UUID(v)) == v
                            for v in (grant.link_id, grant.grant_id, grant.subject))):
                return grant
        except (KeyError, ValueError, TypeError):
            pass
        raise HTTPException(403, "外部授权与本站不匹配或已经过期")

    def active(self, *, report_outage=False):
        source = provider()
        if not source or source.issuer != self.issuer or self.expires_at <= now():
            return False
        try:
            data = source.request("inspect", grant_id=self.grant_id)
            return data.get("active") is True and self == Grant.validate(data, source)
        except HTTPException as error:
            if report_outage and error.status_code >= 500:
                raise
            return False


def resolve_grant(db, key, tenant, user):
    source = provider()
    if not source:
        return None
    row = db.execute("""SELECT l.issuer,l.subject,l.audience,l.tenant_id,l.user_id,l.link_id,
            g.grant_id,g.expires_at FROM site_external_grants g
            JOIN site_external_links l ON l.link_id=g.link_id
            WHERE g.session_key=? AND l.tenant_id=? AND l.user_id=? AND l.issuer=?
              AND l.audience=? AND g.expires_at>?""", (key, tenant, user, source.issuer, site().instance, now())).fetchone()
    return Grant(**dict(row), cloud_workspace=key.startswith("cloud.")) if row else None
