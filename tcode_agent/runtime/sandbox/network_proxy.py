"""Short-lived HTTPS tunnels for explicitly authorized public destinations."""

from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager
from dataclasses import dataclass
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import socket


@dataclass(frozen=True)
class NetworkProxy:
    port: int
    url: str


def _resolve_over_https(host: str) -> list[str]:
    connection = http.client.HTTPSConnection("dns.google", timeout=8)
    try:
        connection.request("GET", f"/resolve?name={host}&type=A&edns_client_subnet=0.0.0.0/0")
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError(f"HTTP {response.status}")
        result = json.loads(response.read(65536))
        if result["Status"] != 0 or result.get("TC"):
            raise ValueError("没有完整的 DNS 结果")
        return [record["data"] for record in result.get("Answer", []) if record["type"] == 1]
    except (OSError, http.client.HTTPException, KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"无法通过 HTTPS 解析公开域名 {host}") from exc
    finally:
        connection.close()


async def _public_address(host: str) -> str:
    if os.environ.get("TCODE_PUBLIC_DNS_OVER_HTTPS") == "1":
        records = await asyncio.wait_for(asyncio.to_thread(_resolve_over_https, host), 10)
    else:
        answers = await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(
            host, 443, family=socket.AF_INET, type=socket.SOCK_STREAM,
        ), 10)
        records = [record[4][0] for record in answers]
    addresses = [ipaddress.IPv4Address(record) for record in records]
    if not addresses or any(not ip.is_global or ip.is_multicast for ip in addresses):
        raise ValueError("仅允许公开 HTTPS 来源")
    return str(addresses[0])


@asynccontextmanager
async def authorized_https_proxy(hosts: set[str], *, max_bytes: int):
    """Pin exact approved names before opening the listener; never resolve client input."""
    if not hosts or any(not re.fullmatch(r"[a-z0-9.-]+", host) for host in hosts):
        raise ValueError("请指定已获授权的 HTTPS 主机名")
    resolved = {(host + ":443").encode(): await _public_address(host) for host in sorted(hosts)}
    password = secrets.token_hex(24)
    credential = base64.b64encode(f"project:{password}".encode())
    active: set[asyncio.Task] = set()
    remaining = max_bytes

    async def pump(source, destination):
        nonlocal remaining
        while data := await source.read(65536):
            if len(data) > remaining:
                return
            remaining -= len(data)
            destination.write(data)
            await destination.drain()

    async def tunnel(reader, writer):
        current = asyncio.current_task()
        active.add(current)
        upstream = None
        streams = []
        try:
            header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
            first, *lines = header.split(b"\r\n")
            request = first.split()
            if len(request) != 3 or request[0] != b"CONNECT" or request[1] not in resolved:
                writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                await writer.drain()
                return
            for line in lines:
                name, _, value = line.partition(b":")
                if name.lower() != b"proxy-authorization":
                    continue
                kind, _, token = value.strip().partition(b" ")
                if kind.lower() == b"basic" and secrets.compare_digest(token, credential):
                    break
            else:
                writer.write(
                    b'HTTP/1.1 407 Proxy Authentication Required\r\nProxy-Authenticate: Basic realm="tcode"\r\n'
                    b'Content-Length: 0\r\nConnection: close\r\n\r\n'
                )
                await writer.drain()
                return
            remote, upstream = await asyncio.wait_for(asyncio.open_connection(resolved[request[1]], 443), 10)
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await writer.drain()
            streams = [asyncio.create_task(pump(reader, upstream)), asyncio.create_task(pump(remote, writer))]
            await asyncio.wait(streams, return_when=asyncio.FIRST_COMPLETED)
        except (OSError, TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            pass
        finally:
            for stream in streams:
                stream.cancel()
            if streams:
                await asyncio.gather(*streams, return_exceptions=True)
            writer.close()
            if upstream:
                upstream.close()
            active.discard(current)

    listener = await asyncio.start_server(tunnel, "127.0.0.1", 0)
    port = listener.sockets[0].getsockname()[1]
    try:
        yield NetworkProxy(port, f"http://project:{password}@127.0.0.1:{port}")
    finally:
        listener.close()
        tasks = tuple(active)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await listener.wait_closed()


async def download_https_file(
    proxy: NetworkProxy, root: Path, target: Path, url: str, *, limit: int, assert_active,
) -> bytes:
    """Fetch a bounded file through the approved proxy without inherited host state."""
    from .macos_native import profile

    if limit <= 0:
        raise ValueError("依赖下载超过大小限制")
    rule = f'(allow network-outbound (remote ip "localhost:{proxy.port}"))'
    tls_files = tuple(path.resolve() for path in (
        Path("/private/etc/ssl/openssl.cnf"), Path("/private/etc/ssl/cert.pem"),
    ) if path.is_file())
    policy = profile(root, extra_read=tls_files).replace("(deny network*)", rule)
    policy += '\n(allow mach-lookup (global-name "com.apple.trustd.agent") (global-name "com.apple.trustd"))'
    for attempt in range(3):
        assert_active()
        process = await asyncio.create_subprocess_exec(
            "/usr/bin/sandbox-exec", "-p", policy, "/usr/bin/curl", "-q",
            "--fail", "--silent", "--globoff", "--proto", "=https", "--max-time", "25",
            "--proxy", proxy.url, "--max-filesize", str(limit), "--output", str(target), "--", url,
            cwd=root, env={"PATH": "/usr/bin:/bin", "HOME": str(root)},
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        status = asyncio.create_task(process.wait())
        try:
            async with asyncio.timeout(30):
                while not status.done():
                    assert_active()
                    await asyncio.wait({status}, timeout=0.25)
        finally:
            if process.returncode is None:
                process.kill()
            await status
        if process.returncode == 0 and target.is_file() and target.stat().st_size <= limit:
            return target.read_bytes()
        if process.returncode not in {7, 18, 28, 35, 52, 55, 56}:
            break
        if attempt < 2:
            await asyncio.sleep(0.5)
    raise ValueError(f"依赖下载失败或超出大小限制（curl 状态码 {process.returncode}）")
