"""ASGI boundary for a named Web deployment, independent of the desktop Gate."""
from __future__ import annotations

import asyncio
import contextlib
import hmac
import ipaddress
import os
import re
import tempfile
import time

from fastapi import HTTPException
from starlette.datastructures import Headers, MutableHeaders
from starlette.middleware.gzip import GZipMiddleware
from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse

from ..maintenance.paths import Blocked
from . import managed_models, site_files, site_identity as identity
from .desktop_authorization import NATIVE
from .compute import clients
from .workbench import ROOT as WORKBENCH
from ..protocol.inference import ROOT as INFERENCE
from ..protocol import compute
from .server_discovery import DISCOVERY, configured, site
from .site_identity import require

PUBLIC = {"/", "/favicon.ico", "/molstar.html", "/api/health", DISCOVERY}
EXTERNAL = "/api/auth/external/"
WEB_MODELS = {EXTERNAL + "resources/inference/" + name for name in ("choices", "select", "preview", "status")}
CALLBACK = EXTERNAL + "callback"
PUBLIC.add(CALLBACK)
PREAUTH = {"/api/auth/login", "/api/invitations/accept", EXTERNAL + "start", EXTERNAL + "complete"}
CLOSED = {"/api/registration/start", "/api/registration/complete", "/api/auth/recovery", "/api/auth/reset"}
IDENTITY = ("/api/auth/", "/api/tenants/", "/api/invitations/", "/api/devices/")
RESTRICTED = re.compile(r"/api/(?:auth/(?:context|me|logout)|tenants(?:/[^/]+/(?:switch|restore))?|invitations/accept)")
SENSITIVE = ("/api/admin/", "/api/config/web-models", "/api/config/internet-content", "/api/config/websearch",
             "/api/config/reload", "/api/mcp/config", "/api/artifact-services/config", "/api/artifact-services/test")
UNIQUE = ("host", "origin", "cookie", "authorization", "x-forwarded-proto", "x-forwarded-for",
          "content-length", "x-tcode-studio", "x-artifact-token", "x-artifact-part", identity.CONTEXT, identity.CSRF)
DEVICE_READS = {"/api/auth/me", "/api/devices", "/api/tenants", "/ws/device", "/api/devices/resources"}
MAX_JSON = 4 * 1024 * 1024


def _source(scope, headers):
    cfg = site()
    require(headers.get("host", "").lower() == cfg.host and all(len(headers.getlist(k)) <= 1 for k in UNIQUE))
    require(not any(k in headers for k in ("forwarded", "x-forwarded-host", "x-forwarded-port", "x-real-ip")))
    peer = (scope.get("client") or ("",))[0]
    if scope["scheme"] in {"https", "wss"}:
        require("x-forwarded-proto" not in headers and "x-forwarded-for" not in headers)
    else:
        require(cfg.proxy and peer == cfg.proxy and headers.get("x-forwarded-proto") == "https")
        try:
            peer = str(ipaddress.ip_address(headers.get("x-forwarded-for", peer)))
        except ValueError as exc:
            raise HTTPException(403) from exc
    if allowed := os.getenv("TCODE_SITE_CLIENT_IP"):
        require(peer in {allowed, cfg.host.partition(":")[0]})
    scope.setdefault("state", {})["site_source"] = peer
    if "origin" in headers:
        require(headers["origin"] == cfg.origin)
    require(headers.get("sec-fetch-site") not in {"cross-site", "same-site"}
            or (scope["path"] in ("/", CALLBACK) and scope.get("method") == "GET"))


def _socket(scope, p):
    parts = scope.get("subprotocols", [])
    require(p and not p.device and p.user.tenant_id and len(parts) == 2 and parts[0] == "tcode-v1")
    with identity.transaction() as db:
        p.check(db)
        ok = db.execute("""DELETE FROM site_ephemeral WHERE id=? AND session=?
                           AND purpose='socket' AND expires>?""",
                        (identity.fingerprint("socket", parts[1]), p.key, identity.now())).rowcount
        require(ok == 1)


def _studio(headers, method, path, bearer):
    """Same workspace routes as Web, no account, admin, token or integration authority."""
    page = headers.get("x-tcode-studio")
    require(re.fullmatch(r"[a-f0-9]{64}", page or "") and re.fullmatch(r"Bearer [\w-]{43}", bearer)
            and "origin" not in headers and "cookie" not in headers)
    reads = {"/api/auth/context", "/api/auth/me"}
    if path.startswith(("/api/auth/", "/api/admin/", "/api/devices", "/api/tenants",
                        "/api/invitations", "/api/registration", "/api/desktop", clients.ROOT,
                        clients.MCP, INFERENCE, *SENSITIVE)):
        require((method == "GET" and path in reads) or (method == "POST" and (path == "/api/auth/socket" or path in WEB_MODELS)))
    require(path.startswith("/api/") or (method == "WS" and path == "/ws/chat"))
    return identity.identify_workspace(bearer[7:], page)


def _admit(scope):
    headers = Headers(scope=scope)
    _source(scope, headers)
    socket = scope["type"] == "websocket"
    method = "WS" if socket else scope["method"]
    path = scope["path"]
    require("//" not in path and "\\" not in path and not (path != "/" and path.endswith("/")))
    require(method in {"GET", "HEAD", "WS", "POST", "PUT", "PATCH", "DELETE"})
    write = method not in {"GET", "HEAD"}
    if path == managed_models.PATH:
        require(method == "POST" and not scope.get("query_string"))
        managed_models.admit(headers)
        return None
    if path in CLOSED:
        raise HTTPException(403, "本站未开放此操作")
    if not write and (path in PUBLIC or path.startswith(("/assets/", "/vendor/"))):
        return None
    cookies = HTTPConnection(scope).cookies
    raw = cookies.get(identity.COOKIE, "")
    bearer = headers.get("authorization", "")
    studio = "x-tcode-studio" in headers
    if studio:
        require(path not in NATIVE and path != clients.MCP and not headers.get("x-artifact-token"))
    if path in NATIVE:
        require(method == "POST" and not bearer and not headers.get("cookie") and not headers.get("origin"))
        return None
    if path == WORKBENCH:
        require(method in {"GET", "POST"} and not scope.get("query_string"))
    if path == clients.MCP or bearer.startswith("Bearer tc1."):
        require(not headers.get("cookie") and not headers.get("origin") and not scope.get("query_string")
                and method == "POST" and bearer.startswith("Bearer tc1."), 401)
        value = clients.identify(bearer[7:])
        if path != clients.MCP:
            require("files" in value.permissions and site_files.accepts(path, method)
                    and not headers.get("x-artifact-token") and path.rsplit("/", 1)[1] not in {"delete", "list"})
        return value
    computing = compute.accepts(path, method)
    files = path.startswith(site_files.ROOT)
    if files:
        token = headers.get("x-artifact-token")
        require(not scope.get("query_string") and site_files.accepts(path, method, worker=bool(token)))
        if token:
            require(not raw and not bearer and not headers.get("cookie") and not headers.get("origin")
                    and re.fullmatch(r"renew\.[0-9a-f]{64}" if path == site_files.ROOT + "renew" else
                                     r"work\.[0-9a-f]{64}\.[A-Za-z0-9_-]{43}", token))
            scope["state"]["file_worker"] = token
            return None
    inference = path.startswith(INFERENCE + "/")
    if inference:
        require(bearer and not scope.get("query_string") and len(headers.getlist("x-tcode-inference")) <= 1)
    if studio:
        p = _studio(headers, method, path, bearer)
        raw = p.key
    elif bearer:
        require(not headers.get("cookie") and not headers.get("origin") and bearer.startswith("Bearer "))
        require(computing or files or path == WORKBENCH or (inference and (
                    method == "GET" and re.fullmatch(INFERENCE + r"/(?:models|requests/[a-f0-9]{32})", path)
                    or method == "POST" and re.fullmatch(INFERENCE + r"/(?:authorize|requests(?:/[a-f0-9]{32}/cancel)?)", path)))
                or (not write and path in DEVICE_READS) or (path == "/ws/device" and socket)
                or (path == "/api/auth/password" and method == "POST")
                or (method == "DELETE" and re.fullmatch(r"/api/devices/[a-f0-9]{32}", path)))
        p = identity.identify(bearer[7:], device=True)
        require(p, 401, "设备登录已失效")
        if p.external:
            require(inference or (path == WORKBENCH and p.external.cloud_workspace)
                    or (method == "GET" and path == "/api/devices/resources")
                    or (method == "DELETE" and path == "/api/devices/" + p.device))
        if path == INFERENCE + "/requests":
            from .inference_api import verify_permit
            verify_permit(p, headers)
        return p
    else:
        p = identity.identify(raw)
    if path == "/api/auth/context" and method == "GET":
        return p
    if write and not studio:
        require(headers.get("origin") == site().origin)
    if not p:
        if method == "POST" and path in PREAUTH:
            pre = cookies.get(identity.PRE_COOKIE)
            require(pre and hmac.compare_digest(identity.csrf(pre).encode(), headers.get(identity.CSRF, "").encode()))
            return None
        raise HTTPException(401, "请先登录")
    if not p.user.tenant_id:
        require(RESTRICTED.fullmatch(path), 403, "请选择已加入的空间或接受邀请")
    if socket:
        require(path == "/ws/chat")
        _socket(scope, p)
        return p
    if path == "/api/auth/login":
        raise HTTPException(409, "请先退出当前账号")
    # A linked session is local to exactly one verified membership. Do not
    # rotate it into an independent password session through another endpoint.
    if p.external:
        require(not path.startswith(SENSITIVE) and (not write or path == EXTERNAL + "resources/device"
                or (path in WEB_MODELS and method == "POST") or (
                path not in {"/api/invitations/accept", "/api/auth/password", "/api/tenants", clients.ROOT}
                and not path.startswith(("/api/tenants/", "/api/devices/", clients.ROOT + "/", EXTERNAL)))), 403,
                "请先用本站密码登录，再管理本站身份")
    if write or identity.CONTEXT in headers:
        require(headers.get(identity.CONTEXT) == p.context, 409, "页面身份已变化，请重新核对")
    if write:
        require(hmac.compare_digest(identity.csrf(raw).encode(), headers.get(identity.CSRF, "").encode()))
    if path.startswith(SENSITIVE):
        require(identity.is_admin(p.user))
    from .site_policy import permit
    if not files and not computing and path != WORKBENCH and not (path == clients.ROOT or path.startswith(clients.ROOT + "/")):
        permit(path, method, p.user)
    return p


async def _body(receive, scope, stream):
    # Recheck after a slow body without locking out revocation. Spill larger
    # requests to an anonymous temporary file, never to the workspace.
    limit = managed_models.MAX_BYTES if scope["path"] == managed_models.PATH else MAX_JSON
    if scope["path"] == "/api/files/upload":
        from .files_api import _MULTIPART_OVERHEAD_BYTES, _upload_limit
        limit = _upload_limit() + _MULTIPART_OVERHEAD_BYTES
    length = Headers(scope=scope).get("content-length", "")
    if length:
        require(length.isascii() and length.isdecimal() and len(length) <= 20, 400)
        require(int(length) <= limit, 413, "请求过大")
    remaining = 0
    async with asyncio.timeout(60):
        while True:
            message = await receive()
            require(message["type"] == "http.request", 400)
            chunk = message.get("body", b"")
            remaining += len(chunk)
            require(remaining <= limit, 413, "请求过大")
            if remaining > 256 * 1024:
                await asyncio.to_thread(stream.write, chunk)
            else:
                stream.write(chunk)
            if not message.get("more_body"):
                break
    stream.seek(0)
    exhausted = False

    async def replay():
        nonlocal remaining, exhausted
        if exhausted:
            return await receive()
        chunk = await asyncio.to_thread(stream.read, 256 * 1024) if remaining > 256 * 1024 else stream.read()
        remaining -= len(chunk)
        exhausted = remaining == 0
        return {"type": "http.request", "body": chunk, "more_body": not exhausted}
    return replay


async def _live_socket(app, scope, receive, send, value):
    last, frames, closed = time.monotonic(), 0, False

    async def still_active():
        if not value.valid():
            return False
        grant = getattr(value, "external", None)
        return not grant or await asyncio.to_thread(grant.active)

    async def close(code=4401):
        nonlocal closed
        if not closed:
            closed = True
            await send({"type": "websocket.close", "code": code})

    async def checked_receive():
        nonlocal last, frames
        msg = await receive()
        if msg["type"] == "websocket.receive":
            at = time.monotonic()
            if at - last >= 1:
                frames, last = 0, at
            frames += 1
            if (frames > 64 or len(msg.get("text") or msg.get("bytes") or b"") > MAX_JSON):
                await close(1009)
            elif not await still_active():
                await close()
            if closed:
                return {"type": "websocket.disconnect", "code": 4401}
        return msg

    async def checked_send(msg):
        nonlocal closed
        if closed:
            return
        if msg["type"] == "websocket.close":
            closed = True
        elif not value.valid():
            return await close()
        await send(msg)

    child = asyncio.create_task(app(scope, checked_receive, checked_send))
    try:
        while not child.done():
            await asyncio.wait([child], timeout=0.5)
            if not child.done() and (closed or not await still_active()):
                await close()
                child.cancel()
        if not child.cancelled():
            await child
    finally:
        if not child.done():
            child.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await child


# Only these existing JSON reads cross the installed bridge as gzip.
# Auth, file bytes, byte ranges, live streams and writes keep their formats.
_STUDIO_READ = re.compile(
    r"/api/(?:sessions(?:/[a-zA-Z0-9_:-]{1,160})?|skills|symphony/local-issues|async-completions|runtime/jobs/exec-[a-f0-9]{32})"
)


def _compact_read(scope):
    if scope["method"] != "GET" or not _STUDIO_READ.fullmatch(scope["path"]):
        return False
    headers = Headers(scope=scope)
    return ("x-tcode-studio" in headers and "range" not in headers and
            "gzip" in {item.strip() for item in headers.get("accept-encoding", "").split(",")})


class SiteGate:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        path = scope["path"]
        socket = scope["type"] == "websocket"
        if path.startswith(EXTERNAL):
            from .external_provider import provider
            if not provider():
                return await self.reject(scope, receive, send, 404, "未启用外部账号")
        if not configured():
            if path in (DISCOVERY, clients.MCP, clients.ROOT, WORKBENCH) or path.startswith(clients.ROOT + "/") or path.startswith((INFERENCE + "/", site_files.ROOT, compute.ROOT + "/")) or path.startswith(
                    ("/api/devices", "/ws/device", "/api/invitations", "/api/registration",
                     "/api/auth/socket")) or re.fullmatch(r"/api/tenants/[^/]+/invitations(?:/[^/]+)?", path):
                return await self.reject(scope, receive, send, 404, "未启用站点连接")
            return await self.app(scope, receive, send)
        write = not socket and scope["method"] not in {"GET", "HEAD", "OPTIONS"}
        received_at = time.monotonic()
        acquired = started = False
        marker = stream = None
        try:
            # Do not let a blocked SQLite open/close stall the HTTP loop.
            # Static reads need no DB. Keep single-use socket admission local.
            public = not write and (path in PUBLIC or path.startswith(("/assets/", "/vendor/")))
            local_socket = (socket and "x-tcode-studio" not in Headers(scope=scope)
                            and not HTTPConnection(scope).cookies.get(identity.COOKIE, "").startswith("external."))
            value = _admit(scope) if public or local_socket else await asyncio.to_thread(_admit, scope)
            if write:
                if path == site_files.ROOT + "part":
                    await asyncio.to_thread(site_files.preflight, scope, value)
                # Never hold admission across an upload or a slow HTTP request body.
                stream = tempfile.SpooledTemporaryFile(max_size=256 * 1024)
                receive = await _body(receive, scope, stream)
                from ..maintenance.runtime import current
                owner = current()
                require(owner and owner.lease, 503, "站点不可用")
                # Each ASGI lifespan owns its own event loop and mutation fence.
                if not hasattr(owner, "site_mutations"):
                    owner.site_mutations = asyncio.Lock()
                mutations = owner.site_mutations
                # A slow external issuer must not hold the site's write lock.
                # Recheck the grant after reading the body, then check the local
                # membership and session again once the write lock is ours.
                linked = getattr(value, "external", None)
                if linked:
                    require(value == await asyncio.to_thread(_admit, scope), 409, "页面身份已变化")
                await mutations.acquire()
                acquired = True
                # The browser may have switched while the body was in flight.
                if linked:
                    await asyncio.to_thread(value.check)
                else:
                    latest = await asyncio.to_thread(_admit, scope)
                    require(value == latest, 409, "页面身份已变化")
                from .site_policy import JOB_RESULT
                if path in WEB_MODELS or path in {managed_models.PATH, EXTERNAL + "complete", EXTERNAL + "unlink", "/api/devices/external"}:
                    # Both endpoints commit their single-use proof or member
                    # check before I/O and recheck the actor in a new transaction.
                    mutations.release()
                    acquired = False
                elif path == JOB_RESULT:
                    # Read-only callback. Its MCP checks the published receipt via
                    # /space/renew (lookup in the POST body). Holding this lock would deadlock.
                    mutations.release()
                    acquired = False
                elif value and (
                    path in {compute.ROOT + "/jobs", INFERENCE + "/authorize", INFERENCE + "/requests",
                             "/api/config/web-models/test"} or path.startswith("/api/mcp/config/")
                ):
                    # Only release around remote I/O. Recheck the same principal before any
                    # local write. Config probes also need an administrator after the wait.
                    probe = path == "/api/config/web-models/test" or path.startswith("/api/mcp/config/")

                    @contextlib.asynccontextmanager
                    async def network_window():
                        nonlocal acquired
                        require(acquired, 409, "重复的服务检查")
                        mutations.release()
                        acquired = False
                        yield
                        await mutations.acquire()
                        acquired = True
                        await asyncio.to_thread(value.check)
                        if probe:
                            require(await asyncio.to_thread(identity.is_admin, value.user))

                    scope["state"]["site_probe_window" if probe else "resource_window"] = network_window
            # The second admission must inspect the actual transport too. Only
            # normalize the scheme once the peer and both admissions passed.
            scope["scheme"] = "wss" if socket else "https"
            scope["state"].update(site_checked=True, site_principal=value)
            if value:
                scope["state"]["current_user"] = value.user
            check_wiki = not write and path.startswith("/api/paper-wiki/")
            if check_wiki:
                from ..maintenance.runtime import current
                stamp = current().scope.get("site_shares")
            marker = identity.principal.set(value)
            if socket:
                return await _live_socket(self.app, scope, receive, send, value)
            protected = value and not (write and path.startswith(IDENTITY))
            compact = protected and _compact_read(scope)

            async def checked(msg):
                nonlocal acquired, started
                if msg["type"] == "http.response.start":
                    if protected:
                        await asyncio.to_thread(value.check)
                    if check_wiki:
                        require(current().scope.get("site_shares") == scope["state"].get("sharing_started", stamp),
                                409, "分享授权已变化，请重新读取")
                    started = True
                    if acquired:
                        mutations.release()
                        acquired = False
                    headers = MutableHeaders(scope=msg)
                    if compact and msg["status"] == 200:
                        # Only the authenticated installed page needs the site
                        # share of time to headers. No request or owner IDs.
                        headers["server-timing"] = f"site;dur={round((time.monotonic() - received_at) * 1000)}"
                    headers["x-content-type-options"] = "nosniff"
                    headers["referrer-policy"] = "no-referrer"
                    if path.startswith(("/api/files/", "/api/media/")):
                        headers["content-security-policy"] = "default-src 'none'; sandbox; frame-ancestors 'self'"
                    elif path == "/molstar.html":
                        headers["content-security-policy"] = "base-uri 'self'; object-src 'none'; frame-ancestors 'self'"
                    else:
                        headers["content-security-policy"] = "base-uri 'self'; object-src 'none'; frame-ancestors 'none'"
                    headers["x-frame-options"] = "SAMEORIGIN" if path == "/molstar.html" else "DENY"
                    if not path.startswith(("/assets/", "/vendor/")):
                        headers["cache-control"] = "private, no-store"
                elif msg["type"] == "http.response.body" and protected and msg.get("body"):
                    if not await asyncio.to_thread(value.valid):
                        raise ConnectionAbortedError("authorization changed during response")
                await send(msg)

            if compact:
                # Keep the authorization checks outside the encoder, including
                # the final validity check immediately before sending bytes.
                return await GZipMiddleware(self.app, minimum_size=1536, compresslevel=3)(scope, receive, checked)
            return await self.app(scope, receive, checked)
        except (HTTPException, Blocked, TimeoutError) as exc:
            if started:
                raise
            status = exc.status_code if isinstance(exc, HTTPException) else 503
            detail = exc.detail if isinstance(exc, HTTPException) else "暂时无法核对站点身份"
            await self.reject(scope, receive, send, status, detail)
        finally:
            scope.get("state", {}).pop("site_probe_window", None)
            scope.get("state", {}).pop("resource_window", None)
            if stream is not None:
                stream.close()
            if marker is not None:
                identity.principal.reset(marker)
            if acquired:
                mutations.release()

    @staticmethod
    async def reject(scope, receive, send, status, detail):
        if scope["type"] == "websocket":
            return await send({"type": "websocket.close", "code": 4401 if status == 401 else 4403})
        if scope["path"].startswith(compute.ROOT + "/"):
            from .compute.api import failure
            return await failure(status)(scope, receive, send)
        if scope["path"].startswith(INFERENCE + "/"):
            from .inference_api import failure
            return await failure(status, detail)(scope, receive, send)
        codes = {401: "reauth", 403: "forbidden", 409: "context_changed", 503: "site_unavailable"}
        if status == 409 and scope["path"].startswith("/api/paper-wiki/") and detail == "分享授权已变化，请重新读取":
            codes[409] = "share_changed"
        await JSONResponse({"detail": detail, "code": codes.get(status, "invalid_request")},
                           status_code=status, headers={"Cache-Control": "no-store"})(scope, receive, send)
