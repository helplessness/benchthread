"""A narrow HTTPS/WSS application. Never mount or forward the desktop ASGI application here."""
from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import re
import time
from contextlib import suppress
from dataclasses import asdict, replace
from collections import deque
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import HTTPException
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect
from websockets.exceptions import InvalidState

from .access import BIND_SECONDS, Bindings, Device, require

COOKIE = "__Host-tcode-phone"
PROTOCOL = "tcode-phone-v1"


def _view_frame(last, view, sequence, delta):
    if last == view:
        return {"type": "alive"}
    if delta and last and all(view.get(k) == last.get(k) for k in
                              ("device", "access", "channel", "options", "workspace", "session", "focus", "locked")):
        old, new = last["messages"], view["messages"]
        keep = 0
        for a, b in zip(old, new):
            if a != b:
                break
            keep += 1
        if keep and len(new) - keep <= 128:
            return {"type": "delta", "sequence": sequence, "keep": keep,
                    "view": {**view, "messages": new[keep:]}}
    return {"type": "view", "view": view, **({"sequence": sequence} if delta else {})}


def _event_ticket(protocols):
    # Uvicorn 0.35 SansIO puts a comma-separated header into one ASGI entry.
    # Later versions already split it. Accept only the same two ordered values.
    require(1 <= len(protocols) <= 2)
    if len(protocols) == 1:
        protocols = [value.strip(" \t") for value in protocols[0].split(",", 2)]
    require(len(protocols) == 2 and protocols[0] == PROTOCOL)
    return protocols[1]


@lru_cache(maxsize=32)
def _static_variants(source: bytes) -> tuple[str, bytes | None]:
    """Only distribution JS/CSS. Never compress or cache phone data, documents or invitations."""
    tag = 'W/"' + hashlib.sha256(source).hexdigest() + '"'
    zipped = gzip.compress(source, compresslevel=5, mtime=0) if len(source) > 1024 else None
    return tag, zipped if zipped and len(zipped) < len(source) else None


def _accepts_gzip(value: str) -> bool:
    for field in value.lower().split(","):
        coding, sep, quality = field.strip().partition(";")
        if coding.strip() == "gzip":
            if not sep:
                return True
            match = re.fullmatch(r"\s*q\s*=\s*(0(?:\.\d{0,3})?|1(?:\.0{0,3})?)\s*", quality)
            return bool(match and float(match[1]) > 0)
    return False


def phone_assets(root: Path) -> dict[str, tuple[bytes, str]]:
    """Only the phone entry point and its static, Vite-preloaded closure."""
    html = root / "phone.html"
    require(html.is_file() and not html.is_symlink(), 503, "请先更新电脑端的手机页面资源")
    body = html.read_bytes()
    files = {"/": (body, "text/html")}
    # Keep the image exception specific to the two icons referenced by this shell.
    refs = re.findall(
        r'(?:src|href)="(/assets/[\w.-]+\.(?:js|css)|/assets/brand-[\w-]+\.svg|/favicon\.ico)"',
        body.decode(),
    )
    mime = {".js": "text/javascript", ".css": "text/css", ".svg": "image/svg+xml", ".ico": "image/x-icon"}
    require(any(name.endswith(".js") for name in refs), 503, "手机页面尚未构建")
    for ref in refs:
        path = root / ref[1:]
        require(path.is_file() and path.resolve() == root.resolve() / ref[1:],
                503, "手机页面资源不完整，请更新电脑端")
        files[ref] = (path.read_bytes(), mime[path.suffix])
    # Only the distribution's structure preview and its local runtime.
    # Never hand out the desktop shell, web entrypoint, or arbitrary /assets.
    viewer = root / "molstar.html"
    if viewer.is_file() and not viewer.is_symlink():
        body = viewer.read_bytes()
        files["/molstar.html"] = (body, "text/html")
        for ref in re.findall(r'(?:src|href)="(/(?:assets/(?:molstar|modulepreload-polyfill)-[\w-]+\.js|vendor/molstar-[\d.]+/molstar\.(?:js|css)))"', body.decode()):
            path = root / ref[1:]
            if path.is_file() and path.resolve() == root.resolve() / ref[1:]:
                files[ref] = (path.read_bytes(), "text/javascript" if ref.endswith(".js") else "text/css")
    # Construct variants on the desktop's loader thread, outside the event loop.
    for name, (data, _) in files.items():
        if name.endswith((".js", ".css")):
            _static_variants(data)
    return files


class MobileWrites:
    """One desktop owns cleanup and admission, even with two independent listeners."""
    def __init__(self):
        self.lock = asyncio.Lock()
        self.prepared = False
        self.selections = {}


class Gateway:
    def __init__(self, bindings: Bindings, reader, files, *, expires=float("inf"), writes=None, tunnel=None):
        self.bindings = bindings
        self.tunnel = tunnel
        require((bindings.owner["channel"] == "quick") == (tunnel is not None))
        self.reader = reader
        self.files = files
        self.origin = bindings.owner["origin"]
        self.host = urlsplit(self.origin).netloc
        self.suspended = False
        self.keep_awake = False
        self.expires = expires
        self.connections: dict[str, WebSocket] = {}
        self.updates: dict[str, asyncio.Event] = {}
        self.model_views = {}
        # Serialize the last grant check and the short write with removal.
        # No network call or provider wait holds this lock.
        self.admission = writes or MobileWrites()
        self.writes = self.admission.lock
        self.turns = {}
        self.actions = None
        self.notices = {}
        self.selected: dict[str, Device] = {}
        self.deletions = {}
        self.routes = None
        if bindings.apps:
            self.selected.update({key: replace(device, selection=last)
                                  for key, (device, last, _) in bindings.apps.grants.items()
                                  if last != device.selection})
        self.on_commit = None
        self.limits: dict[str, deque] = {}
        self.headers = {
            "Cache-Control": "private, no-store",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Cross-Origin-Resource-Policy": "same-origin",
            "Permissions-Policy": "camera=(),microphone=(),geolocation=()",
            "Content-Security-Policy": (
                "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; frame-src 'self'; "
                f"connect-src 'self' wss://{self.host}; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
            ),
        }
        self.app = Starlette(routes=[
            Route(path, self.static) for path in self.files
        ] + [
            Route("/mcp-viewer.html", self.static),
            Route("/mobile/{action}", self.post, methods=["POST"]),
            WebSocketRoute("/mobile/events", self.events),
        ])
        self.app.router.redirect_slashes = False

    def ready(self):
        require(not self.tunnel or self.tunnel.live(), 503, "临时连接已结束，请重新扫码")
        require(time.time() < self.expires, 503, "连接证书已过期，请在电脑上更换")
        require(self.bindings.enabled and not self.suspended and self.reader.available(),
                503, "电脑暂时无法连接")

    def current(self, device: Device):
        return self.selected.get(device.id, device)

    def select(self, device, selection):
        self.check_current(device)
        target = replace(device, selection=selection)
        self.bindings.check(target)
        if self.bindings.apps:
            self.bindings.apps.remember(target)
        self.selected[device.id] = target
        self.deletions.pop(device.id, None)
        if event := self.updates.get(device.id):
            event.set()
        return target

    async def restore_selection(self, device):
        """Keep a broader grant usable if the current history disappears on either client."""
        from .library import catalog
        require(device.options.scope != "session", 410, "原会话已不可用")
        groups, choices = await catalog(self, device)
        replacement = next((s for s in choices.values() if s.workspace == device.selection.workspace), None)
        if replacement is None:
            # No implicit session creation or silent navigation into a different project.
            replacement = replace(device.selection, session="", created=0)
        return self.select(device, replacement)

    def check_current(self, device):
        self.ready()
        self.bindings.check(device)
        require(self.current(self.bindings.devices[device.id]) is device, 409, "会话已切换，请核对后重试")

    def changed(self, session_id, *, committed=False):
        if committed and self.on_commit:
            self.on_commit()
        for key, event in self.updates.items():
            device = self.bindings.devices.get(key)
            if device and self.current(device).selection.session == session_id:
                event.set()

    def notice(self, device, message):
        if message:
            self.notices[device.id] = (device.focus, message)
        elif self.notices.get(device.id, (None,))[0] == device.focus:
            self.notices.pop(device.id, None)
        self.changed(device.selection.session)

    def guard(self, request, *, public=False):
        headers = request.headers
        require(headers.getlist("host") == [self.host] and not request.scope.get("query_string"))
        if self.tunnel:
            require(self.tunnel.live() and self.bindings.enabled)
            require(request.scope.get("scheme") in ("https", "wss")
                    and request.client and request.client.host == "127.0.0.1")
            require(headers.getlist("x-forwarded-proto") == ["https"]
                    and "forwarded" not in headers
                    and headers.getlist("x-forwarded-host") in ([], [self.host])
                    and headers.getlist("x-forwarded-port") in ([], ["443"]))
        if public:
            return
        require(headers.getlist("origin") == [self.origin])
        require(not any(key in headers for key in ("authorization", "x-tcode-desktop-native", "x-tracker-token")))
        require(len(headers.getlist("cookie")) <= 1 and
                len(re.findall(r"(?:^|;\s*)" + COOKIE + r"\s*=", headers.get("cookie", ""))) <= 1)
        self.ready()

    def throttle(self, key: str, count: int):
        now = time.monotonic()
        queue = self.limits.setdefault(key, deque())
        while queue and queue[0] <= now - 60:
            queue.popleft()
        require(len(queue) < count, 429, "连接较多，请稍后再试")
        queue.append(now)

    async def static(self, request: Request):
        try:
            self.guard(request, public=True)
            if request.scope["path"] == "/mcp-viewer.html":
                from .viewer import sandbox
                self.ready()
                require(self.bindings.identify(request.cookies.get(COOKIE, "")).agent)
                return sandbox(self.origin, self.headers)
            data, media_type = self.files[request.scope["path"]]
            headers = self.headers
            path = request.scope["path"]
            if path.startswith(("/vendor/", "/assets/molstar-", "/molstar.html")):
                self.ready()
                device = self.current(self.bindings.identify(request.cookies.get(COOKIE, "")))
                require(device.agent)
                if path == "/molstar.html":
                    # This same-origin child loads the bundled Mol* renderer.
                    # Keep its document policy separate from the phone shell.
                    headers = {**headers, "X-Frame-Options": "SAMEORIGIN",
                               "Content-Security-Policy": (
                                   "default-src 'none'; script-src 'self' 'unsafe-eval'; "
                                   "style-src 'self' 'unsafe-inline'; img-src 'self' blob: data:; "
                                   "font-src 'self' data:; connect-src blob: data:; worker-src 'self' blob:; "
                                   "frame-ancestors 'self'; base-uri 'none'; form-action 'none'")}
            if path.endswith((".js", ".css")):
                # Revalidate even versioned files. In particular a 304 must never
                # allow a revoked phone to bypass the viewer grant above.
                tag, zipped = _static_variants(data)
                headers = {**headers, "Cache-Control": "private, no-cache, must-revalidate",
                           "Vary": "Accept-Encoding", "ETag": tag}
                if tag == request.headers.get("if-none-match"):
                    return Response(status_code=304, headers=headers)
                if zipped and _accepts_gzip(request.headers.get("accept-encoding", "")):
                    data = zipped
                    headers["Content-Encoding"] = "gzip"
            if self.tunnel and self.tunnel.challenge and path == "/":
                headers = {**headers, "X-TCode-Ready": self.tunnel.challenge}
            return Response(data, media_type=media_type, headers=headers)
        except (HTTPException, KeyError):
            return Response(status_code=403, headers=self.headers)

    async def post(self, request: Request):
        try:
            self.guard(request)
            require(request.headers.getlist("x-tcode-mobile") == ["1"])
            if request.path_params["action"] == "upload":
                from .files import upload
                response = await upload(self, request, request.cookies.get(COOKIE, ""))
                response.headers.update(self.headers)
                return response
            require(request.headers.getlist("content-type") == ["application/json"], 415)
            body = bytearray()
            maximum = 49152 if request.path_params["action"] in ("send", "steer", "queue", "files", "file", "app") else 2048
            async for chunk in request.stream():
                require(len(body) + len(chunk) <= maximum, 413, "这条消息过长，请分段发送")
                body.extend(chunk)
            data = json.loads(body)
            require(isinstance(data, dict) and all(isinstance(v, str) for v in data.values()), 400)
            result = await self.action(request.path_params["action"], data, request.cookies.get(COOKIE, ""))
        except HTTPException as exc:
            result = JSONResponse({"detail": exc.detail}, exc.status_code)
        except (ValueError, RecursionError):
            result = JSONResponse({"detail": "请求格式不正确"}, 400)
        except Exception:
            # A provider, snapshot or storage error must never leak paths or credentials.
            result = JSONResponse({"detail": "电脑暂不可用，请稍后再试"}, 503)
        result.headers.update(self.headers)
        return result

    async def action(self, action, data, cookie):
        auth = self.bindings
        self.ready()
        if action == "challenge" and auth.apps and set(data) == {"nonce"}:
            self.throttle("challenge", 90)
            if timing := getattr(self.tunnel, "timing", None):
                timing.note("phone_challenge")
            return JSONResponse(auth.apps.challenge(self.origin, data["nonce"]))
        if action == "reconnect" and auth.apps and set(data) == {"device", "signature", "nonce", "challenge"}:
            self.throttle("reconnect", 90)
            auth.prune()
            require(not auth.locked, 423, "请先解锁电脑")
            device, issued = auth.apps.resume(self.origin, data)
            auth.check(device)
            if timing := getattr(self.tunnel, "timing", None):
                timing.note("phone_authenticated")
            response = JSONResponse({"active": True, "device": device.id})
            response.set_cookie(COOKIE, issued, secure=True, httponly=True, samesite="strict", path="/")
            return response
        if action == "pair" and set(data) in ({"invite", "name"}, {"invite", "name", "appKey"}):
            self.throttle("pair", 16)
            require(not auth.identify(cookie, required=False), 409, "请先断开原连接")
            return JSONResponse(auth.request(data["invite"], data["name"], data.get("appKey", "")))
        if action == "poll" and set(data) == {"request"}:
            self.throttle("poll", 100)
            require(not auth.identify(cookie, required=False), 409)
            issued = auth.poll(data["request"], cookie)
            response = JSONResponse({"approved": bool(issued)})
            if issued:
                # A Quick hostname has no stable owner after this process ends.
                # Do not give it the persistent cookie used by a fixed LAN host.
                response.set_cookie(COOKIE, issued, secure=True, httponly=True,
                                    samesite="strict", path="/", max_age=None if self.tunnel else BIND_SECONDS)
            return response
        if action == "activate" and not data:
            if not auth.identify(cookie, required=False):
                invite = auth.activation_claim(cookie)
                await self.reader.resolve(invite.selection)
                self.ready()
                require(auth.invite is invite, 410)
            device = auth.activate(cookie)
            if auth.apps and device.id in auth.apps.grants:
                if self.routes:
                    self.routes.start()
                return JSONResponse({"active": True, "device": device.id, "remembered": True,
                                     "directory": self.routes.directory if self.routes else "",
                                     "directoryCA": self.routes.policy.directory_ca if self.routes else "",
                                     "expires": device.until})
            return JSONResponse({"active": True})

        device = auth.identify(cookie)
        if action == "logout" and not data:
            await self.remove(device.id)
            response = JSONResponse({"removed": True})
            response.delete_cookie(COOKIE, path="/", secure=True, httponly=True, samesite="strict")
            return response
        device = self.current(device)
        if action not in ("view", "ticket") or data:
            if device.options.scope != "session" or "focus" in data:
                require(data.get("focus") == device.focus, 409, "会话已切换，请刷新后重试")
                data = {k: v for k, v in data.items() if k != "focus"}
        if action == "app":
            from .viewer import open_app
            from ..mcp_apps_api import _viewer_document
            self.throttle("app:" + device.id, 30)
            return _viewer_document(await open_app(self, device, data))
        if action in ("files", "file", "uploaded", "references"):
            from .files import browse
            self.throttle("browse:" + device.id, 60)
            return await browse(self, device, action, data)
        if action == "computer" and not data:
            from .agent_turn import control_status
            self.throttle("control:" + device.id, 30)
            state = await control_status(self, device)
            self.check_current(device)
            return JSONResponse({"state": state})
        if action == "frame":
            self.throttle("frame:" + device.id, 44)
            turn = self.turns.get(device.selection.session)
            require(device.options.screen and turn and turn.boundary and turn.first.device.id == device.id
                    and turn.wait and data == {"reply": turn.wait.id}, 409, "已停止共享画面")
            frame = await turn.boundary.preview()
            self.check_current(device)
            return Response(frame, media_type="image/png" if frame.startswith(b"\x89PNG") else "image/jpeg")
        if action in ("cancel", "approve", "pause", "resume"):
            from .approvals import decide
            from .tasks import cancel
            self.throttle("control:" + device.id, 30)
            require(device.agent)
            if action in ("pause", "resume"):
                self.check_current(device)
                turn = self.turns.get(device.selection.session)
                require(set(data) == {"reply"} and turn and turn.wait and turn.wait.id == data["reply"]
                        and turn.first.device.id == device.id, 409, "本轮已结束")
                result = await turn.pause(action == "pause")
            else:
                result = await (cancel if action == "cancel" else decide)(self, device, data)
            self.check_current(device)
            return JSONResponse(result)
        if action in ("review-delete", "delete"):
            from .deletion import delete
            self.throttle("delete:" + device.id, 20)
            return JSONResponse(await delete(self, device, action, data))
        if action in ("library", "open", "new", "models"):
            from .library import models, navigate
            self.throttle("library:" + device.id, 48)
            result = (await models(self, device, data) if action == "models"
                      else await navigate(self, device, action, data))
            return JSONResponse(result)
        if action == "view" and data.keys() <= {"before"}:
            self.throttle("view:" + device.id, 48)
            return JSONResponse(await self.snapshot(device, before=data.get("before", "")))
        if action == "ticket" and (not data or data == {"sync":"delta"}):
            if device.selection.session:
                await self.reader.resolve(device.selection)
            self.ready()
            return JSONResponse({"ticket": auth.ticket(device, delta=bool(data))})
        if action in ("send", "steer", "queue", "stop", "continue", "receipt"):
            from .actions import Actions

            self.throttle(("receipt:" if action == "receipt" else "edit:") + device.id,
                          120 if action == "receipt" else 32)
            if self.actions is None:
                self.actions = Actions(self)
            receipt = await self.actions.dispatch(device, action, data)
            self.ready()
            auth.check(device)
            return JSONResponse(receipt)
        raise HTTPException(404, "此操作未开放")

    async def snapshot(self, device: Device, *, before=""):
        self.ready()
        self.bindings.check(device)
        if device.selection.session:
            try:
                result = await self.reader.snapshot(device.selection, before=before,
                                                    continuations=device.access in ("continue", "agent"),
                                                    **({"agent_device": device} if device.agent else {}))
            except HTTPException as exc:
                if exc.status_code != 410 or before or device.options.scope == "session":
                    raise
                async with self.writes:
                    self.check_current(device)
                    target = await self.restore_selection(device)
                if target.selection == device.selection:
                    raise
                return await self.snapshot(target)
        else:
            require(device.options.scope != "session", 410)
            result = dict(session="", workspace=device.selection.workspace, title="选择会话", revision=0,
                          messages=[], tasks=[], older=False, active=False, incomplete=False)
        if device.selection.session and device.access != "view" and not before:
            from .official_chat import describe
            from .turns import editable_reply
            session = await self.reader.resolve(device.selection)
            if official := await describe(self, session, device):
                result["official"] = official
            if device.agent:
                from .approvals import pending
                result["approval"] = pending(self, device, session)
            if wait := editable_reply(self, session, device):
                result.update(reply=wait.id, can_guide=not bool(official))
                if turn := self.turns.get(session.id):
                    result.update(turn.public(device))
                    if result.get("control") and turn.boundary:
                        result["waitingWindow"] = await turn.boundary.waiting_for_window()
            notice = self.notices.get(device.id)
            if notice and notice[0] == device.focus:
                result["notice"] = notice[1]
        self.ready()
        self.bindings.check(device)
        return dict(result, device=device.id, expires=device.until, access=device.access, delta=True,
                    channel=self.bindings.owner["channel"], focus=device.focus, options=asdict(device.options),
                    remembered=bool(self.bindings.apps and device.id in self.bindings.apps.grants),
                    locked=self.bindings.locked, keepAwake=self.keep_awake)

    async def remove(self, device_id):
        async with self.writes:
            await self.remove_locked(device_id)

    async def remove_locked(self, device_id):
        """Revoke a grant under writes, including when its only history was removed."""
        self.bindings.revoke(device_id)
        self.notices.pop(device_id, None)
        self.selected.pop(device_id, None)
        self.deletions.pop(device_id, None)
        if self.actions is not None:
            await self.actions.withdraw(device_id)
        if self.routes and not self.bindings.apps.grants:
            await self.routes.stop()
        await self.disconnect(device_id)

    async def disconnect(self, device_id: str | None = None, code=4401, reason=""):
        for key, connection in list(self.connections.items()):
            if device_id is None or device_id == key:
                self.connections.pop(key, None)
                self.updates.pop(key, None)
                try:
                    await connection.close(code=code, reason=reason)
                except (InvalidState, RuntimeError, OSError, WebSocketDisconnect):
                    pass

    async def events(self, ws: WebSocket):
        auth = self.bindings
        try:
            self.guard(ws)
            device = auth.identify(ws.cookies.get(COOKIE, ""))
            delta = auth.consume(device, _event_ticket(ws.scope["subprotocols"]))
            if self.current(device).selection.session:
                await self.reader.resolve(self.current(device).selection)
            self.ready()
            auth.check(device)
        except Exception:
            await ws.close(code=1008)
            return

        await ws.accept(subprotocol=PROTOCOL)
        await self.disconnect(device.id, code=4409)
        self.connections[device.id] = ws
        changed = self.updates[device.id] = asyncio.Event()
        last = None
        sequence = 0
        incoming = asyncio.create_task(ws.receive())
        try:
            while self.connections.get(device.id) is ws:
                changed.clear()
                try:
                    target = self.current(device)
                    view = await self.snapshot(target)
                    if self.current(device) is not target:
                        continue
                except HTTPException as exc:
                    if exc.status_code != 409:
                        raise
                    # A model trace or a task delivery advanced the revision
                    # during the read. Re-snapshot without dropping the stream.
                    await asyncio.sleep(.15)
                    continue
                if self.connections.get(device.id) is not ws:
                    return
                frame = _view_frame(last, view, sequence + 1, delta)
                if frame["type"] != "alive":
                    sequence += 1
                await ws.send_json(frame)
                last = view
                signal = asyncio.create_task(changed.wait())
                try:
                    done, _ = await asyncio.wait((incoming, signal), timeout=1 if view.get("active") else 4,
                                                 return_when=asyncio.FIRST_COMPLETED)
                    if incoming in done:
                        # Receive-only. Actions use individually authenticated HTTP requests.
                        if incoming.result()["type"] != "websocket.disconnect":
                            await ws.close(code=1008)
                        return
                    if signal in done:
                        await asyncio.sleep(.16)
                finally:
                    signal.cancel()
                    await asyncio.gather(signal, return_exceptions=True)
        except (WebSocketDisconnect, OSError, asyncio.CancelledError):
            pass
        except Exception as exc:
            if self.connections.get(device.id) is ws:
                code = 4401 if isinstance(exc, HTTPException) and exc.status_code in (401, 403, 410) else 1013
                await self.disconnect(device.id, code=code)
        finally:
            incoming.cancel()
            if self.connections.get(device.id) is ws:
                self.connections.pop(device.id, None)
                self.updates.pop(device.id, None)
            with suppress(asyncio.CancelledError):
                await asyncio.gather(incoming, return_exceptions=True)
