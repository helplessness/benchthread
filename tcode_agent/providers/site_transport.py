"""Outbound HTTPS for named sites. Web settings cannot extend deployment trust."""

from __future__ import annotations

import asyncio
from functools import lru_cache
import ipaddress
import os
import re
import socket
import ssl
from urllib.parse import urlsplit

import httpx


PRIVATE = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")))
LOOPBACK_MCP = re.compile(r"http://127\.0\.0\.1:([1-9][0-9]{3,4})/mcp")


def public_address(ip):
    return (ip.is_global and not ip.is_multicast and not ip.is_reserved
            and not getattr(ip, "ipv4_mapped", None) and not getattr(ip, "sixtofour", None)
            and not getattr(ip, "teredo", None))


def private_destination(kind: str, url: str) -> bool:
    """Only literal private addresses explicitly configured by the operator.

    An MCP has one exact endpoint. A model base also owns its API subpaths.
    No DNS exception, trust inherited from a browser, or wildcard host.
    """
    site = os.getenv("TCODE_SITE_ORIGIN")
    if not site or os.getenv("TCODE_DESKTOP_MANAGED") == "1":
        return False
    rules = os.getenv(f"TCODE_SITE_{kind}_PRIVATE_ENDPOINTS", "")
    if not rules:
        return False
    for rule in rules.split(","):
        base = rule.strip()
        if not base or not (url == base or kind == "MODEL" and url.startswith(base.rstrip("/") + "/")):
            continue
        try:
            parts = urlsplit(url)
            if (parts.scheme != "https" or parts.username is not None or parts.password is not None
                    or parts.port is not None and parts.port != 443 and parts.port < 1024
                    or not re.fullmatch(r"(?:/[a-zA-Z0-9._~-]+)*/?", parts.path)
                    or set(parts.path.split("/")) & {".", ".."}
                    or httpx.URL(url).netloc == httpx.URL(site).netloc):
                return False
            address = ipaddress.ip_address(parts.hostname or "")
            return any(address in net for net in PRIVATE)
        except (ValueError, httpx.InvalidURL):
            return False
    return False


def mcp_endpoint(value: str, *, historical: bool = False) -> str:
    """Validate the exact address both at admission and when connecting."""
    if not isinstance(value, str) or not 1 <= len(value) <= 1024:
        raise ValueError("invalid MCP address")
    local = LOOPBACK_MCP.fullmatch(value)
    if local and 1024 <= int(local[1]) <= 65535:
        return value
    if not value.startswith("https://") or re.search(r"[\s\\%?#\x00-\x1f\x7f]", value):
        raise ValueError("expected HTTPS")
    parts = urlsplit(value)
    host = parts.hostname
    port = parts.port
    if (not host or not host.isascii() or parts.username is not None or parts.password is not None
            or parts.netloc.endswith(":") or port is not None and port != 443 and port < 1024
            or not re.fullmatch(r"(?:/[a-zA-Z0-9._~-]+)+/?", parts.path)
            or set(parts.path.split("/")) & {".", ".."}):
        raise ValueError("invalid MCP address")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if (len(host) > 253 or "." not in host or host.split(".")[-1].isdigit()
                or host.endswith((".localhost", ".local", ".internal", ".test", ".invalid"))
                or not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part)
                           for part in host.split("."))):
            raise ValueError("invalid MCP host") from None
    else:
        historical_private = historical and any(address in n for n in PRIVATE)
        if not historical_private and not public_address(address) and not private_destination("MCP", value):
            raise ValueError("private MCP address not approved")
    try:
        url = httpx.URL(value)
        if url.host != host or (url.port or 443) != (port or 443):
            raise ValueError("ambiguous MCP address")
    except httpx.InvalidURL:
        raise ValueError("invalid MCP address") from None
    return value


def approved_mcp(value: str) -> bool:
    try:
        mcp_endpoint(value)
        return True
    except ValueError:
        return False


async def resolve_addresses(host, port):
    infos = await asyncio.wait_for(
        asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM), 5,
    )
    return list(dict.fromkeys(ipaddress.ip_address(row[4][0]) for row in infos))


async def pin_request(request, allowed):
    """Resolve once per request. Preserve HTTP Host and TLS name on the checked IP."""
    host = request.url.host
    addresses = await resolve_addresses(host, request.url.port or 443)
    if not addresses or not all(map(allowed, addresses)):
        raise ValueError("unapproved peer")
    address = next((ip for ip in addresses if ip.version == 4), addresses[0])
    headers = httpx.Headers(request.headers)
    headers["host"] = request.url.netloc.decode("ascii")
    return httpx.Request(
        request.method, request.url.copy_with(host=str(address)), headers=headers, stream=request.stream,
        extensions={**request.extensions, "sni_hostname": host},
    )


@lru_cache(maxsize=6)
def _context(path, identity):
    # Rebuild after a CA rotation. The operator file is scoped to private upstreams only.
    return ssl.create_default_context(cafile=path)


def private_ca(kind):
    path = os.getenv(f"TCODE_SITE_{kind}_CA_FILE")
    if not path:
        return True
    if not os.path.isabs(path):
        raise ValueError("expected an absolute CA file path")
    st = os.stat(path)
    return _context(path, (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns))


class HandshakeInterrupted(httpx.ConnectError):
    """Transport EOF/reset before HTTP. FastMCP flattens the original TLS cause."""


class StationTransport(httpx.AsyncHTTPTransport):
    """One station client, one endpoint, no redirects or environment proxies."""

    def __init__(self, endpoint):
        self.endpoint = mcp_endpoint(endpoint)
        self.private = private_destination("MCP", endpoint)
        super().__init__(verify=private_ca("MCP") if self.private else True, trust_env=False)

    async def handle_async_request(self, request):
        try:
            if request.url != httpx.URL(self.endpoint) or self.private != private_destination("MCP", self.endpoint):
                raise ValueError("destination changed")
            if self.private:
                expected = ipaddress.ip_address(request.url.host)
                outbound = await pin_request(request, lambda ip: ip == expected)
            else:
                outbound = await pin_request(request, public_address)
        except (OSError, TimeoutError, ValueError):
            raise httpx.ConnectError("无法连接已授权的站点 MCP 地址", request=request) from None
        try:
            response = await super().handle_async_request(outbound)
        except httpx.ConnectError as exc:
            # Tag only positive evidence of a lost connection. Certificate,
            # endpoint policy and redirect errors must never authorize a retry.
            cause = exc.__cause__
            for _ in range(5):
                if cause is None or isinstance(cause, ssl.SSLCertVerificationError):
                    break
                if isinstance(cause, (ssl.SSLEOFError, ConnectionResetError, ConnectionAbortedError)):
                    raise HandshakeInterrupted("MCP handshake interrupted", request=request) from exc
                # AnyIO may report an EOF with the underlying TLS error as context.
                cause = cause.__cause__ or cause.__context__
            raise
        if response.is_redirect:
            await response.aclose()
            raise httpx.ConnectError("站点 MCP 地址不能重定向", request=request)
        return response
