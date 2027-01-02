"""Operator-owned HTTPS sites. Never infer the issuer or trust from an HTTP request."""
from __future__ import annotations

import ipaddress
import os
import re
from dataclasses import dataclass
from functools import lru_cache
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException

from ..maintenance.paths import Blocked
from ..maintenance.runtime import current

DISCOVERY = "/.well-known/tcode-configuration"
PROTOCOL = 1
router = APIRouter()


@dataclass(frozen=True)
class Site:
    origin: str
    host: str
    name: str
    registration: str
    proxy: str
    mode: str

    @property
    def instance(self) -> str:
        owner = current()
        if not owner or not owner.lease or owner.scope.get("desktop"):
            raise Blocked("site_owner_required")
        return owner.state["instance_id"]


def cloud_enabled() -> bool:
    """Official cloud execution is opt-in on O, independent of compute targets."""
    return (os.getenv("TCODE_SITE_CLOUD_SESSIONS") == "1"
            and os.getenv("TCODE_SITE_TEST_CREDITS") == "1"
            and bool(os.getenv("TCODE_SITE_RESOURCE_POLICY")))


def configured() -> bool:
    return bool(os.environ.get("TCODE_SITE_ORIGIN")) and os.getenv("TCODE_DESKTOP_MANAGED") != "1"


_LAB_NETWORKS = tuple(ipaddress.ip_network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


def _site_host(host: str, authority: str, mode: str) -> bool:
    if len(host) > 253 or "." not in host or host.endswith(".localhost"):
        return False
    if re.search(r"\.[a-z][a-z0-9-]*$", host):
        return all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", s) for s in host.split("."))
    # Avoid addresses rewritten by browsers, including shorthand or IDNA.
    if mode != "lab" or authority.partition(":")[0] != host:
        return False
    address = ipaddress.IPv4Address(host)
    return str(address) == host and any(address in net for net in _LAB_NETWORKS)


@lru_cache(maxsize=8)
def _parse(origin, display, policy, proxy, mode):
    try:
        url = urlsplit(origin)
        host = (url.hostname or "").encode("idna").decode().lower()
        port = url.port
        if (url.scheme != "https" or url.username is not None or url.password is not None
                or url.path not in ("", "/") or any(c in origin for c in "\\?#%")
                or not origin.isprintable() or port == 0 or url.netloc.endswith(":")
                or (port is not None and not url.netloc.endswith(f":{port}"))
                or not _site_host(host, url.netloc, mode)):
            raise ValueError
        if proxy:
            proxy = str(ipaddress.ip_address(proxy))
    except (UnicodeError, ValueError) as exc:
        raise Blocked("invalid_site_origin") from exc
    if policy not in {"invite", "admin"} or mode not in {"lab", "public"}:
        # No unverified password reset or self-signup path.
        raise Blocked("invalid_site_policy")
    if len(display) > 60 or not display.isprintable():
        raise Blocked("invalid_site_name")
    authority = host if port in (443, None) else f"{host}:{port}"
    return Site(f"https://{authority}", authority, display.strip() or host, policy, proxy, mode)


def site() -> Site:
    if not configured():
        raise HTTPException(404, "站点连接未启用")
    return _parse(os.environ["TCODE_SITE_ORIGIN"], os.getenv("TCODE_SITE_NAME", ""),
                  os.getenv("TCODE_SITE_REGISTRATION", "invite"), os.getenv("TCODE_SITE_PROXY", ""),
                  os.getenv("TCODE_SITE_MODE", "lab"))


def preflight(*, local=False, host=None, direct_tls=False):
    if not configured():
        if host and host not in {"127.0.0.1", "::1", "localhost"}:
            raise Blocked("site_origin_required")
        return
    cfg = site()
    if local or any(os.environ.get(k, "1").lower().strip() not in {"1", "true", "yes", "on"}
                    for k in ("TCODE_ENTERPRISE_MODE", "TCODE_AUTH_REQUIRED")):
        raise Blocked("site_requires_authentication")
    if os.getenv("WEB_CONCURRENCY", "1") != "1":
        raise Blocked("site_requires_single_owner")
    if cfg.mode == "public" and os.getenv("TCODE_ISOLATION_MODE") != "strict":
        raise Blocked("site_requires_strict_isolation")
    if direct_tls and (cfg.proxy or cfg.mode != "lab" or urlsplit(cfg.origin).hostname != host):
        raise Blocked("invalid_site_origin")
    if host and not (cfg.proxy or direct_tls):
        raise Blocked("https_proxy_required")


@router.get(DISCOVERY, include_in_schema=False)
def discovery():
    cfg = site()
    return {"instance_id": cfg.instance, "origin": cfg.origin, "issuer": cfg.origin,
            "display_name": cfg.name, "protocol_min": PROTOCOL, "protocol_max": PROTOCOL,
            "registration": cfg.registration, "desktop_login": 1,
            "workspace_protocol": 1, "refresh_receipt": 1,
            **({"cloud_workspace": 1} if cloud_enabled() else {})}
