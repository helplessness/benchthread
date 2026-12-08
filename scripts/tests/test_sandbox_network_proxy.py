import asyncio
import base64
import socket
from urllib.parse import urlsplit

import pytest

from tcode_agent.runtime.sandbox import network_proxy
from tcode_agent.runtime.sandbox.network_proxy import authorized_https_proxy


@pytest.mark.parametrize("address", ["127.0.0.1", "10.10.1.1", "169.254.169.254", "198.18.0.1", "224.0.0.1"])
def test_https_proxy_rejects_non_public_dns_answers(monkeypatch, address):
    monkeypatch.delenv("TCODE_PUBLIC_DNS_OVER_HTTPS", raising=False)
    async def run():
        async def resolve(*args, **kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443))]

        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
        with pytest.raises(ValueError, match="公开 HTTPS"):
            async with authorized_https_proxy({"packages.example"}, max_bytes=100):
                pytest.fail("opened a listener for a non-public address")

    asyncio.run(run())


def test_only_public_doh_answers_can_be_pinned(monkeypatch):
    monkeypatch.setenv("TCODE_PUBLIC_DNS_OVER_HTTPS", "1")
    answers = ["151.101.0.223"]
    monkeypatch.setattr(network_proxy, "_resolve_over_https", lambda host: answers)
    assert asyncio.run(network_proxy._public_address("pypi.org")) == "151.101.0.223"
    answers.append("198.18.0.255")
    with pytest.raises(ValueError, match="公开 HTTPS"):
        asyncio.run(network_proxy._public_address("pypi.org"))


def test_https_proxy_enforces_destination_credentials_and_pins_dns(monkeypatch):
    monkeypatch.delenv("TCODE_PUBLIC_DNS_OVER_HTTPS", raising=False)
    async def run():
        async def resolve(host, *args, **kwargs):
            assert host == "packages.example"
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

        loop = asyncio.get_running_loop()
        monkeypatch.setattr(loop, "getaddrinfo", resolve)

        async def mirror(reader, writer):
            try:
                writer.write(await reader.readexactly(4))
                await writer.drain()
                await reader.read()
            finally:
                writer.close()

        async with await asyncio.start_server(mirror, "127.0.0.1", 0) as upstream:
            upstream_port = upstream.sockets[0].getsockname()[1]
            actual_connect = asyncio.open_connection
            connections = []

            async def connect(host, port):
                connections.append((host, port))
                return await actual_connect("127.0.0.1", upstream_port)

            async with authorized_https_proxy({"packages.example"}, max_bytes=32) as proxy:
                monkeypatch.setattr(asyncio, "open_connection", connect)
                parsed = urlsplit(proxy.url)
                token = base64.b64encode(f"{parsed.username}:{parsed.password}".encode())

                async def request(authority, auth=b""):
                    reader, writer = await actual_connect("127.0.0.1", proxy.port)
                    writer.write(f"CONNECT {authority} HTTP/1.1\r\n".encode() + auth + b"\r\n")
                    await writer.drain()
                    head = await reader.readuntil(b"\r\n\r\n")
                    return head, reader, writer

                head, _, writer = await request("unapproved.example:443")
                assert head.startswith(b"HTTP/1.1 403")
                writer.close()
                head, _, writer = await request("packages.example:443")
                assert head.startswith(b"HTTP/1.1 407")
                writer.close()
                assert not connections
                head, reader, writer = await request(
                    "packages.example:443", b"Proxy-Authorization: Basic " + token + b"\r\n"
                )
                assert head.startswith(b"HTTP/1.1 200")
                writer.write(b"test")
                await writer.drain()
                assert await reader.readexactly(4) == b"test"
                assert connections == [("93.184.216.34", 443)]
            assert await reader.read() == b""
            writer.close()

    asyncio.run(run())
