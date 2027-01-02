"""Resolve an explicitly remembered app's address without forwarding phone credentials."""
from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import re
import socket
import ssl
import time
from dataclasses import dataclass, field, replace

import httpx
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.serialization import Encoding
from fastapi import HTTPException

from ...maintenance.paths import read_json, sync_dir, write_json
from .host import paths, private_directory, private_file
from .discovery import LocalDiscovery
from ..self_host import SiteTLS
from .access import digest, require
from .listener import reserve_port, tls_identity
from .quick import QuickTunnel

QUICK = re.compile(r"https://[a-z0-9-]{1,63}\.trycloudflare\.com")
HTTPS = re.compile(r"https://(?:[a-z0-9][a-z0-9-]{0,62}\.)+[a-z]{2,63}")
INVALID = "请核对电脑上移动访问的专用 HTTPS 配置"
_LAB = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))


def _check_directory(value, private_ca):
    require(isinstance(value, str) and len(value) <= 260, 400, INVALID)
    origin, sep, port = value.removeprefix("https://").partition(":")
    require(value.startswith("https://") and (not sep or (
        re.fullmatch(r"[1-9][0-9]{0,4}", port) and int(port) <= 65535)), 400, INVALID)
    if HTTPS.fullmatch("https://" + origin):
        require(origin != "trycloudflare.com" and not origin.endswith(".trycloudflare.com"), 400, INVALID)
        return
    try:
        ip = ipaddress.IPv4Address(origin)
    except ValueError:
        raise HTTPException(400, INVALID) from None
    require(private_ca and any(ip in network for network in _LAB), 400, INVALID)


@dataclass(frozen=True)
class Policy:
    fixed: str = ""
    port: int = 0
    directory: str = ""
    token: str = field(default="", repr=False)
    directory_ca: str = field(default="", repr=False)
    publish_local: bool = False
    protocol: str = "route-v1"
    managed: bool = False
    official_binding: str = ""

    @property
    def mode(self):
        if self.official_binding:
            return "official"
        if self.fixed:
            return "fixed"
        if self.managed:
            return "cloudflare"
        return "existing" if self.directory else "independent"

    @property
    def binding(self):
        scope = f"{self.fixed}:{self.port}:{self.directory}"
        if self.official_binding:
            scope += ":official:" + self.official_binding
        # Each Workers enrollment owns exactly one route. Re-enrolling at the
        # same URL after unlinking must not reuse the previous publisher's key.
        # Keep legacy directory / CA rotation semantics unchanged.
        if self.protocol == "worker-v1":
            scope += ":worker-v1:" + digest(self.token)
        return digest(scope + (":" + digest(self.directory_ca) if self.directory_ca else ""))

    @property
    def publisher(self):
        if not self.publish_local:
            return self.directory
        port = self.directory[8:].partition(":")[2] or "443"
        return "https://127.0.0.1:" + port

    def trust(self):
        if not self.directory_ca:
            return True
        # The lab CA is restricted to announcing addresses, never used by
        # the tunnel, the desktop API, other sites or the system trust store.
        return ssl.create_default_context(cadata=base64.b64decode(self.directory_ca, validate=True))

    @classmethod
    def folder(cls):
        return paths()[0]

    @classmethod
    def load(cls):
        path = cls.folder() / "route.json"
        if not (path.exists() or path.is_symlink()):
            return cls()
        private_directory(path.parent)
        require(private_file(path) and path.lstat().st_size < 4096,
                400, "请将移动访问配置设为仅自己可读")
        return cls.parse(read_json(path))

    @classmethod
    def parse(cls, data):
        data = dict(data)
        require(set(data) == {"fixed", "port"} or
                {"directory", "token"} <= set(data) <= {
                    "directory", "token", "private_ca", "publish_local", "protocol", "managed"},
                400, INVALID)
        private_ca = data.pop("private_ca", False)
        require(type(private_ca) is bool and type(data.get("publish_local", False)) is bool
                and (not data.get("publish_local") or private_ca), 400, INVALID)
        if private_ca:
            pem = cls.folder() / "directory-ca.pem"
            try:
                require(private_file(pem, public=True) and pem.lstat().st_size <= 8192, 400, INVALID)
                raw = pem.read_bytes()
                cert, = x509.load_pem_x509_certificates(raw)
                require(b"PRIVATE KEY" not in raw and
                        cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca, 400, INVALID)
                data["directory_ca"] = base64.b64encode(cert.public_bytes(Encoding.DER)).decode("ascii")
            except (ValueError, OSError, x509.ExtensionNotFound):
                raise HTTPException(400, "请核对自建寻址服务的专用 CA 公共证书") from None
        route = cls(**data)
        if "fixed" in data:
            require(type(route.port) is int and 1024 <= route.port <= 65535 and isinstance(route.fixed, str)
                    and HTTPS.fullmatch(route.fixed) and not route.fixed.endswith(".trycloudflare.com"), 400, INVALID)
        else:
            require(isinstance(route.token, str) and re.fullmatch(r"[A-Za-z0-9_-]{32,128}", route.token), 400, INVALID)
            _check_directory(route.directory, private_ca)
            require(route.protocol in ("route-v1", "worker-v1") and type(route.managed) is bool, 400, INVALID)
            if route.managed:
                require(route.protocol == "worker-v1" and route.directory.endswith(".workers.dev")
                        and not private_ca, 400, INVALID)
        return route

    def install(self, previous):
        """Only the local native controller may apply a successfully probed policy."""
        require(not previous.fixed and not previous.directory_ca and not previous.official_binding, 409,
                "已配置专用入口，请先在原配置中调整")
        require(Policy.load() == previous, 409, "配置已变化，请重新打开设置")
        folder = self.folder()
        if self.directory:
            private_directory(folder, create=True)
            write_json(folder / "route.json", dict(directory=self.directory, token=self.token,
                       protocol=self.protocol, managed=self.managed))
        elif previous.directory:
            (folder / "route.json").unlink()
            sync_dir(folder)

    def candidate(self, data):
        if data.get("mode") == "independent":
            return Policy()
        require(data.get("mode") in ("existing", "cloudflare"), 400, "请选择寻址方式")
        managed = data["mode"] == "cloudflare"
        return Policy.parse(dict(directory=data.get("directory"), token=data.get("token"),
                                 protocol="worker-v1" if managed else "route-v1", managed=managed))

    async def checked(self, expected_id=None):
        """An explicit, non-mutating credential check. No grants, origins or user data."""
        require(self.directory, 400, "请先配置寻址服务")
        try:
            async with asyncio.timeout(8), httpx.AsyncClient(
                    timeout=6, trust_env=False, follow_redirects=False, verify=self.trust()) as client:
                async with client.stream("POST", self.publisher + "/v1/check",
                        headers={"Authorization": "Bearer " + self.token, "Accept-Encoding": "identity"}) as res:
                    require(res.status_code not in (401, 403, 404), 400, "请核对寻址地址、独立发布令牌和服务版本")
                    require(res.status_code == 200 and "content-encoding" not in res.headers,
                            503, "寻址服务暂不可用")
                    body = bytearray()
                    async for chunk in res.aiter_bytes():
                        require(len(body) + len(chunk) <= 512, 400, INVALID)
                        body.extend(chunk)
                    doc = json.loads(body)
            require(isinstance(doc, dict) and doc.get("protocol") in ("worker-v1", "route-v1"),
                    400, "寻址服务未返回兼容的验证结果")
            require(self.protocol != "worker-v1" or doc["protocol"] == self.protocol, 409, "寻址服务协议已改变")
            require(doc.get("bound") is None or expected_id and doc["bound"] == expected_id,
                    409, "发布令牌已绑定其他电脑，请单独登记")
            return replace(self, protocol=doc["protocol"])
        except (ValueError, RecursionError, TimeoutError, httpx.HTTPError):
            raise HTTPException(503, "寻址检查未通过，请检查网络、域名和 HTTPS 证书") from None


def signed_route(app, method, origin, ms):
    """Prove a publisher controls the same P-256 key the Android app verifies."""
    from .paired import SIGN, encode, transcript
    message = transcript("route", method, app.fingerprint, str(ms), origin)
    r, s = decode_dss_signature(app.private.sign(message, SIGN))
    return dict(origin=origin, ms=ms, key=app.public,
                signature=encode(r.to_bytes(32, "big") + s.to_bytes(32, "big")))


class FixedEndpoint(QuickTunnel):
    """An operator's own HTTPS proxy. The only upstream is the isolated phone gateway."""
    def __init__(self, policy):
        super().__init__()
        self.url, self.port = policy.fixed, policy.port

    def live(self):
        return self.registered and not self.closed

    async def start(self, sock, update):
        identity = SiteTLS(Policy.folder(), "127.0.0.1")
        tls = tls_identity("127.0.0.1", identity.cert, identity.key)
        try:
            reserve_port(sock)
            sock.bind(("127.0.0.1", self.port))
        except OSError:
            raise HTTPException(409, "自建移动入口的本机端口不可用") from None
        self.registered = True
        return tls

    async def verify(self):
        try:
            async with asyncio.timeout(25):
                await super().verify()
        except (asyncio.TimeoutError, HTTPException):
            raise HTTPException(503, "无法验证自建地址，请核对 HTTPS 代理及本机专用端口") from None


class Discovery:
    """DNS-SD and a user's optional directory announce only a locator. App verifies the PC separately."""
    def __init__(self, policy, gateway):
        self.policy = policy
        self.directory = policy.directory
        self.app = gateway.bindings.apps
        self.gateway = gateway
        self.task = None
        self.local = None
        self.directory_problem = ""
        self._last_ms = 0

    @property
    def problem(self):
        return self.directory_problem or (self.local.problem if self.local else "")

    def start(self):
        if self.policy.fixed or (self.task and not self.task.done()):
            return
        if self.app.grants and QUICK.fullmatch(self.gateway.origin):
            self.task = asyncio.create_task(self._publish())

    async def _send(self, method):
        origin = self.gateway.origin
        payload = {"origin": origin}
        if self.policy.protocol == "worker-v1":
            self._last_ms = max(self._last_ms + 1, int(time.time() * 1000))
            payload = signed_route(self.app, method, origin, self._last_ms)
        async with httpx.AsyncClient(timeout=6, trust_env=False, follow_redirects=False,
                                     verify=self.policy.trust()) as client:
            async with client.stream(method, self.policy.publisher + "/v1/routes/" + self.app.fingerprint,
                    headers={"Authorization": "Bearer " + self.policy.token}, json=payload) as response:
                response.raise_for_status()

    async def _publish(self):
        route_id = self.app.fingerprint
        self.local = LocalDiscovery(route_id, self.gateway.host)
        worker = self.policy.protocol == "worker-v1"
        attempted = False
        retry = 3
        try:
            while self.gateway.bindings.enabled and any(
                    row[0].until > time.time() for row in self.app.grants.values()):
                self.local.start()
                wait = 40
                if self.directory:
                    attempted = True
                    wait = retry
                    retry = min(60, retry * 2)
                    try:
                        await self._send("PUT")
                        if timing := getattr(getattr(self.gateway, "tunnel", None), "timing", None):
                            timing.note("published")
                        self.directory_problem = ""
                        wait, retry = (300 if worker else 40), 3
                    except httpx.HTTPStatusError as exc:
                        wait = 300 if worker else 60
                        if exc.response.status_code in (401, 403, 404):
                            self.directory_problem = "寻址服务未接受地址，请核对发布令牌和服务路径"
                        elif exc.response.status_code == 409:
                            self.directory_problem = "请检查电脑时间和该电脑的登记状态"
                        else:
                            self.directory_problem = "自建寻址服务暂不可用，正在重试"
                    except httpx.ConnectError as exc:
                        self.directory_problem = ("自建寻址证书验证失败，请核对域名和证书链"
                                        if "CERTIFICATE_VERIFY_FAILED" in str(exc)
                                        else "无法连接自建寻址服务，正在重试")
                    except httpx.HTTPError:
                        self.directory_problem = "自建寻址暂不可用，正在重试"
                remaining = max((row[0].until for row in self.app.grants.values()), default=0) - time.time()
                await asyncio.sleep(max(0, min(wait, remaining)))
        finally:
            if attempted and worker:
                try:
                    async with asyncio.timeout(2):
                        await self._send("DELETE")
                except (TimeoutError, httpx.HTTPError):
                    pass  # Expiry still limits stale hints. A hint cannot authorize the phone.
            await self.local.stop()
            self.local = None

    async def stop(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
