"""A single-purpose listener owned by the desktop event loop, never by a Web site."""
from __future__ import annotations

import hashlib
import ipaddress
import logging
import socket
import ssl
import stat
from datetime import datetime, timezone
from pathlib import Path

import uvicorn
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from uvicorn.protocols.http.h11_impl import H11Protocol
from websockets.exceptions import InvalidState
try:
    from uvicorn.protocols.websockets.websockets_sansio_impl import WebSocketsSansIOProtocol as WebSocketProtocol
except ImportError:  # Uvicorn before 0.35
    from uvicorn.protocols.websockets.websockets_impl import WebSocketProtocol

from ..server_discovery import _LAB_NETWORKS, _site_host
from .access import require
from .host import protected


def reserve_port(sock):
    # On Windows REUSEADDR can take over an existing listener.
    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    else:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)


def lan_address(address: str, host: str, port: int):
    """Never trust the renderer to pick the bind interface or an arbitrary origin."""
    ip = ipaddress.IPv4Address(address)
    require(any(ip in net for net in _LAB_NETWORKS) and str(ip) == address, 400, "请选择本机的局域网地址")
    require(type(port) is int and 1024 <= port <= 65535, 400, "端口应为 1024 至 65535")
    host = host.strip().lower() or address
    if host != address:
        require(_site_host(host, host, "official"), 400, "请输入用于这台电脑的专用主机名")
        try:
            answers = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError:
            answers = ()
        require({row[4][0] for row in answers} == {address}, 400, "主机名未指向所选局域网地址")
    return host, f"https://{host}:{port}"


def tls_identity(host: str, chain: Path, key: Path, *, excluded=()):
    """A user-selected, dedicated PEM identity. No trust-store changes or key copies."""
    for path in (chain, key):
        # Never use key material from the desktop's managed or backup directories.
        resolved = path.resolve(strict=True)
        require(not any(resolved.is_relative_to(root) for root in excluded),
                400, "请从工作区和备份目录之外选择专用证书和私钥")
        mode = path.lstat()
        require(path.is_absolute() and stat.S_ISREG(mode.st_mode) and mode.st_nlink == 1
                and mode.st_size < 256 * 1024, 400, "请选择独立的 PEM 证书和私钥文件")
        if path == key:
            require(protected(path, mode),
                    400, "请选择仅当前用户可读的私钥")
    pem = chain.read_bytes()
    leaf = x509.load_pem_x509_certificate(pem)
    now = datetime.now(timezone.utc)
    require(leaf.not_valid_before_utc <= now < leaf.not_valid_after_utc, 400, "证书尚未生效或已过期")
    try:
        san = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except x509.ExtensionNotFound:
        raise ValueError("missing SAN") from None
    try:
        matches = ipaddress.ip_address(host) in san.get_values_for_type(x509.IPAddress)
    except ValueError:
        matches = host in [name.lower() for name in san.get_values_for_type(x509.DNSName)]
    require(matches, 400, "证书未包含此地址，请核对专用主机名或局域网 IP")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    # Empty callback prevents terminal or keychain password prompts.
    context.load_cert_chain(chain, key, password=lambda: b"")
    require(chain.read_bytes() == pem, 409, "证书已更换，请重试")
    public_key = leaf.public_key().public_bytes(serialization.Encoding.DER,
                                               serialization.PublicFormat.SubjectPublicKeyInfo)
    return context, hashlib.sha256(public_key).hexdigest(), leaf.not_valid_after_utc.timestamp()


class _PhoneHTTP(H11Protocol):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.access_log = False

    def shutdown(self):
        # The gateway is already disabled. An idle or half-finished mobile
        # request must not hold desktop shutdown while its TLS peer is asleep.
        self.transport.abort()


class _PhoneWS(WebSocketProtocol):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.logger = logging.Logger("phone.websocket", level=logging.WARNING)

    def shutdown(self):
        try:
            super().shutdown()
        except InvalidState:
            # The peer can win the close handshake while the gateway is
            # revoking it. Uvicorn must still release the listener and peers.
            self.transport.close()


async def start_listener(gateway, sock: socket.socket, context: ssl.SSLContext):
    """Start and stop directly, without another signal handler or global log changes."""
    config = uvicorn.Config(
        gateway.app, log_config=None, loop="asyncio", lifespan="off", http=_PhoneHTTP, ws=_PhoneWS,
        proxy_headers=False, server_header=False, ws_per_message_deflate=False, ws_max_size=2048,
        ws_max_queue=2, timeout_keep_alive=5, timeout_graceful_shutdown=2, limit_concurrency=48,
    )
    config.load()
    config.ssl = context
    server = uvicorn.Server(config)
    server.lifespan = config.lifespan_class(config)
    await server.startup(sockets=[sock])
    return server
