"""Desktop provider, MCP and proxy isolation using only disposable loopback servers."""

import asyncio
import os
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import certifi
import httpx
import pytest

from tcode_agent.mcp.personal_binding import personal_http_transport_options
from tcode_agent.providers.desktop_transport import model_client


@pytest.fixture
def desktop(monkeypatch):
    monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1")
    monkeypatch.delenv("TCODE_SITE_ORIGIN", raising=False)


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:9100/v1", "http://localhost:11099", "https://10.5.3.2:6000/v1",
    "https://172.16.255.2", "https://192.168.2.56", "http://[::1]:8765/mcp",
    "https://[fd34::abcd]:7000",
])
def test_desktop_lan_client_is_scoped(desktop, url, monkeypatch):
    monkeypatch.setenv("SSL_CERT_FILE", certifi.where())
    monkeypatch.setenv("HTTPS_PROXY", "http://invalid.example")
    factory = personal_http_transport_options({"url": url})["httpx_client_factory"]
    before = dict(os.environ)

    async def exercise():
        async with model_client(url) as llm, factory(headers={"X-Test": "yes"}) as mcp:
            assert mcp.headers["X-Test"] == "yes" and "X-Test" not in llm.headers
            for client in (llm, mcp):
                assert not client.trust_env and not client.follow_redirects
    asyncio.run(exercise())
    assert dict(os.environ) == before


@pytest.mark.parametrize("url", [
    None, "", "https://example.org", "https://10.1.0.1.example.org",
    "https://172.32.1.5", "https://169.254.169.254", "https://localhost.example.org",
    "https://public.example.org@10.1.0.1", "file://localhost", "https://[broken",
    "https://10.0.0.1:65536", "https://10.5.0.1#other", "http://[fe80::1%25en0]",
])
def test_no_new_route_for_internet_or_malformed_endpoints(desktop, url):
    assert model_client(url) is None
    assert personal_http_transport_options({"url": url}) == {}


def test_web_and_third_party_client_keep_existing_transport(desktop, monkeypatch):
    url = "https://192.168.1.2:8100"
    monkeypatch.setenv("TCODE_SITE_ORIGIN", "https://site.example")
    assert model_client(url) is None
    assert personal_http_transport_options({"url": url}) == {}
    monkeypatch.delenv("TCODE_SITE_ORIGIN")
    monkeypatch.delenv("TCODE_DESKTOP_MANAGED")
    assert model_client(url) is None
    assert personal_http_transport_options({"url": url}) == {}


def test_private_ca_is_loaded_and_missing_ca_is_not_ignored(desktop, monkeypatch, tmp_path):
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "absent.pem"))
    with pytest.raises((OSError, ssl.SSLError)):
        model_client("https://10.0.0.1/v1")


@pytest.mark.parametrize("sdk", ["openai", "anthropic"])
def test_preconfigured_transport_is_never_overridden(desktop, monkeypatch, sdk):
    from tcode_agent.providers import anthropic, openai
    module, provider, constructor = (
        (openai.openai, openai.OpenAIProvider, "AsyncOpenAI") if sdk == "openai"
        else (anthropic.anthropic, anthropic.AnthropicProvider, "AsyncAnthropic")
    )
    seen = []
    monkeypatch.setattr(module, constructor, lambda **kw: seen.append(kw))
    supplied = object()
    provider(api_key="qa", model="example", base_url="https://10.1.2.3/v1", http_client=supplied)
    assert seen[0]["http_client"] is supplied


def test_sdk_and_mcp_reach_loopback_once_without_inheriting_proxy(desktop, monkeypatch):
    from tcode_agent.providers.openai import OpenAIProvider
    from tcode_agent.providers.anthropic import AnthropicProvider

    visits = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            visits.append(self.path)
            self.send_response(307)
            self.send_header("Location", "/not-followed")
            self.end_headers()

    for name in ("no_proxy", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
    # A broken proxy must not receive a local model request or MCP handshake.
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        url = f"http://127.0.0.1:{server.server_port}"

        async def exercise():
            for label, cls in (("openai", OpenAIProvider), ("anthropic", AnthropicProvider)):
                provider = cls(api_key="qa", model="example", base_url=url)
                async with provider._client as sdk:
                    assert (await sdk._client.get(url + "/" + label)).status_code == 307
            options = personal_http_transport_options({"url": url + "/mcp"})
            async with options["httpx_client_factory"]() as mcp:
                assert (await mcp.get(url + "/mcp")).status_code == 307

        try:
            asyncio.run(exercise())
        finally:
            server.shutdown()
            worker.join(timeout=2)
    assert visits == ["/openai", "/anthropic", "/mcp"]
