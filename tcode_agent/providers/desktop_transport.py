"""Direct connections to private, explicitly addressed desktop services."""

import ipaddress
import os
from urllib.parse import urlsplit

import httpx

from .site_transport import PRIVATE


def _direct(url: str | None) -> bool:
    # HTTPX picks up the macOS system proxy even in a clean child environment.
    # Limit the exception to the desktop's own endpoint. Never change NO_PROXY
    # for unrelated providers, processes, or Web tenants.
    if not url or os.getenv("TCODE_DESKTOP_MANAGED") != "1" or os.getenv("TCODE_SITE_ORIGIN"):
        return False
    try:
        endpoint = urlsplit(url)
        if (endpoint.scheme not in ("http", "https") or not endpoint.hostname
                or endpoint.username is not None or endpoint.password is not None
                or endpoint.fragment or endpoint.port == 0 or "%" in endpoint.hostname):
            return False
        if endpoint.hostname == "localhost":
            return True
        ip = ipaddress.ip_address(endpoint.hostname)
    except (TypeError, ValueError):
        return False
    return ip.is_loopback or any(ip in network for network in PRIVATE)


def _direct_client(**kwargs) -> httpx.AsyncClient:
    # Turning off proxy discovery must not discard the configured CA bundle.
    if "verify" not in kwargs:
        kwargs["verify"] = httpx.create_ssl_context(trust_env=True)
    kwargs.update(trust_env=False, follow_redirects=False)
    return httpx.AsyncClient(**kwargs)


def model_proxy_exclusion(url: str, env: dict[str, str]) -> dict[str, str]:
    """Mirror the desktop client policy for a dedicated model subprocess."""
    if not _direct(url):
        return {}
    host = urlsplit(url).hostname
    current = env.get("no_proxy", env.get("NO_PROXY", ""))
    entries = [part.strip() for part in current.split(",") if part.strip()]
    if host and host not in entries and "*" not in entries:
        entries.append(host)
    value = ",".join(entries)
    return {"NO_PROXY": value, "no_proxy": value}


def model_client(url: str | None, sdk=None):
    if not _direct(url):
        return None
    # Some SDK wrappers rebuild proxy mounts even when trust_env is false.
    # Supply the matching native client, preserving the configured TLS roots.
    client = getattr(sdk, "DefaultAsyncHttpxClient", httpx.AsyncClient)
    if issubclass(client, httpx.AsyncClient):
        return _direct_client()
    import httpx2
    if not issubclass(client, httpx2.AsyncClient):
        raise TypeError("无法识别模型服务的 HTTP 客户端")
    return httpx2.AsyncClient(verify=httpx.create_ssl_context(trust_env=True),
                              trust_env=False, follow_redirects=False)


def mcp_client_options(url: str | None) -> dict:
    return {"httpx_client_factory": _direct_client} if _direct(url) else {}
