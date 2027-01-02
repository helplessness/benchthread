"""One opt-in ephemeral Quick Tunnel per desktop. No configuration or account is imported."""
from __future__ import annotations

import asyncio
import re
import secrets
import socket
import tempfile
from pathlib import Path

import httpx
from fastapi import HTTPException

from ..self_host import SiteTLS
from .connector import executable
from .listener import reserve_port, tls_identity
from . import tunnel_process
from .timing import Timing

_HOST = re.compile(rb"\|\s+(https://[a-z0-9][a-z0-9-]{0,61}[a-z0-9]\.trycloudflare\.com)/?\s+\|\s*$")
_NETWORK = "暂时连不上 Cloudflare，请检查电脑网络后重试"
_LOST = "临时通道已断开，请重新开启并扫码"


def _private_origin(directory):
    # Even an orphaned connector must not route to a reused TCP port. Trust a
    # new private issuer only for this process. Android sees the public edge certificate.
    pair = SiteTLS(directory, "127.0.0.1")
    tls, identity, until = tls_identity("127.0.0.1", pair.cert, pair.key)
    pair.key.unlink()
    pair.ca_key.unlink()
    (directory / "config.yml").write_text("{}\n")
    return tls, identity, until, pair.ca


class QuickTunnel:
    def __init__(self):
        self.proc = self.stream = self.folder = None
        self.address = asyncio.Event()
        self.url = None
        self.registered = False
        self.closed = False
        self.limited = False
        self.challenge = secrets.token_hex(24)
        self.timing = Timing()

    def live(self):
        return bool(self.proc and self.proc.returncode is None and self.stream
                    and not self.stream.done() and not self.closed)

    async def _listen(self):
        # Only trust the connector's own creation banner, never forwarded headers,
        # visitor-provided hosts, log snippets from failed requests, or redirects.
        try:
            while line := await self.proc.stdout.readline():
                if not self.address.is_set():
                    if b"provisioning failed with status 429" in line or b"status_code=429" in line:
                        self.limited = True
                        self.timing.note("provision_limited")
                        self.address.set()
                        continue
                    match = _HOST.search(line)
                    if match:
                        self.url = match[1].decode("ascii")
                        self.timing.note("address")
                    if b"Registered tunnel connection" in line:
                        self.registered = True
                        self.timing.note("registered")
                    if self.url and self.registered:
                        self.address.set()
        except (OSError, ValueError):
            pass
        finally:
            self.address.set()

    async def start(self, sock: socket.socket, update):
        program = await executable(update)
        self.timing.note("component")
        update("connect", 0)
        self.folder = tempfile.TemporaryDirectory(prefix="tcode-quick-")
        directory = Path(self.folder.name)
        tls, identity, until, ca = _private_origin(directory)
        reserve_port(sock)
        sock.bind(("127.0.0.1", 0))
        self.proc = await tunnel_process.launch(directory, (
            program, "tunnel", "--config", directory / "config.yml", "--no-autoupdate",
            "--metrics", "127.0.0.1:0", "--grace-period", "1s",
            "--origin-ca-pool", ca, "--url", f"https://127.0.0.1:{sock.getsockname()[1]}",
        ))
        self.timing.note("process")
        self.stream = asyncio.create_task(self._listen())
        try:
            await asyncio.wait_for(self.address.wait(), timeout=48)
        except asyncio.TimeoutError:
            raise HTTPException(503, _NETWORK) from None
        if self.limited:
            raise HTTPException(429, "Cloudflare 暂时限制新地址申请（429），请至少等 5 分钟后重试")
        if not self.url or not self.registered or not self.live():
            raise HTTPException(503, _NETWORK)
        return tls, identity, until

    def _verification_client(self):
        return httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=5)

    async def verify(self):
        """Wait for DNS, edge and the *same* TLS origin before creating an invitation."""
        self.timing.note("origin_listening")
        try:
            async with self._verification_client() as client:
                # A registered connector can precede DNS by minutes. Retain
                # this single address while the user waits. Cancellation,
                # sleep or locking tears down the unpaired connector.
                async with asyncio.timeout(30 * 60):
                    delay = 0
                    while self.live():
                        await asyncio.sleep(delay)
                        delay = min(5, delay + 1)
                        if not self.live():
                            raise HTTPException(503, _LOST)
                        try:
                            async def trace(event, info):
                                if event == "connection.connect_tcp.started":
                                    self.timing.note("resolving")
                                if event == "connection.connect_tcp.complete":
                                    self.timing.note("tcp")
                                if event == "connection.start_tls.failed":
                                    self.timing.note("tls_wait")
                                if event == "connection.start_tls.complete":
                                    self.timing.note("tls")

                            async with client.stream("GET", self.url + "/", extensions={"trace": trace}) as response:
                                self.timing.note("first_response")
                                if (response.status_code == 200
                                        and response.headers.get("x-tcode-ready") == self.challenge):
                                    self.timing.note("verified")
                                    return
                                self.timing.note(f"status_{response.status_code}")
                        except httpx.TransportError as exc:
                            if isinstance(exc.__cause__, socket.gaierror) or isinstance(
                                    getattr(exc.__cause__, "__cause__", None), socket.gaierror):
                                self.timing.note("dns_wait")
                            self.timing.note(type(exc).__name__)
                            continue
        except (asyncio.TimeoutError, httpx.HTTPError):
            pass
        raise HTTPException(503, "已连上 Cloudflare，但临时网址仍无法访问。请稍后重试")

    async def close(self):
        self.closed = True
        await tunnel_process.stop(self.proc)
        if self.stream:
            await asyncio.gather(self.stream, return_exceptions=True)
        if self.folder:
            self.folder.cleanup()
