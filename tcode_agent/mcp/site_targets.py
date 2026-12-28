"""Prevent a named installation's managed services being auto-imported as direct tools."""

from __future__ import annotations

from contextvars import ContextVar
import ipaddress
import os
from pathlib import Path
import posixpath
from urllib.parse import unquote, urlsplit


def _https_route(url):
    parsed = urlsplit(str(url or ""))
    if parsed.scheme != "https" or not parsed.hostname:
        return None
    host = parsed.hostname.lower().rstrip(".")
    try:
        host = str(ipaddress.ip_address(host))
    except ValueError:
        pass
    path = posixpath.normpath("/" + unquote(parsed.path).lstrip("/"))
    return host, parsed.port or 443, path


def same_service(left, right):
    """Reserve a station endpoint even if another client adds a local alias."""
    if left == right and left:
        return True
    route = _https_route(left)
    if route:
        return route == _https_route(right)
    port = _local_port(left)
    return bool(port and port == _local_port(right))


def _local_port(url):
    spec = urlsplit(str(url or ""))
    host = (spec.hostname or "").lower().rstrip(".")
    if host in ("localhost", "localhost.localdomain"):
        return spec.port
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return None
    return (
        spec.port
        if (
            address.is_loopback
            or address.is_unspecified
            or (getattr(address, "ipv4_mapped", None) and address.ipv4_mapped.is_loopback)
        )
        else None
    )


def reserved(name="", url=""):
    """Match the immutable operator ID or the local service, including disabled entries.

    The site directory is independent of personal installations, the desktop's
    configured tools, and third parties on other machines with the same port.
    """
    raw = os.getenv("TCODE_SITE_COMPUTE")
    if not os.getenv("TCODE_SITE_ORIGIN") or os.getenv("TCODE_DESKTOP_MANAGED") == "1":
        return False
    from ..server.compute.catalog import Rejected, _read

    try:
        from ..server.compute.mcp_config import managed, read, registry
        rows = list(_read(Path(raw))["targets"]) if raw else []
        if path := registry():
            rows.extend(dict(id=key, url=entry.get("url")) for key, entry in managed(read(path)).items())
        for row in rows:
            if (name and str(name).lower() == row["id"].lower()) or (
                url and same_service(url, row.get("url"))
            ):
                return True
    except (OSError, TypeError, KeyError, ValueError, AttributeError, Rejected, RecursionError):
        # An unavailable operator directory cannot authorize a bypass.
        return True
    return False


def standalone(name="", url=""):
    if reserved(name, url):
        raise ValueError("本站管理的工具请在会话中使用，第三方连接请使用独立服务地址")


# A server-admitted turn can supply job-protocol definitions. Never persist
# these in a workspace's MCP settings, cached clients or global tool registry.
turn_catalog = ContextVar("site_turn_catalog", default=None)
# Bound only for one ordered assistant proposal. Its identity is never a request ID.
submit_proposal = ContextVar("site_submit_proposal", default=None)


def current_catalog():
    turn = turn_catalog.get()
    if turn is not None and turn.active:
        from ..runtime.async_resume import active_origin

        if active_origin.get() is turn.origin:
            return turn
    return None
