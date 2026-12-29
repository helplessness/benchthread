"""No external network is needed to exercise the address policy."""
import asyncio
import ssl
import threading
from concurrent.futures import ThreadPoolExecutor

import certifi
import httpx
import pytest

from tcode_agent.mcp.site_targets import same_service
from tcode_agent.providers.site_transport import StationTransport, mcp_endpoint, private_destination
from tcode_agent.providers.web_model_transport import guarded_client, validate_base_url
from test_mcp_registry import discovery, settings as job_settings


def test_personal_ca_survives_proxy_isolation(monkeypatch, tmp_path):
    from tcode_agent.artifact_sdk import sdk
    from tcode_agent.mcp.personal_binding import personal_http_transport_options
    from tcode_agent.server.mcp_config_api import verify_personal_artifact
    from tcode_agent.tools.builtin.artifact_import import _artifact_http_client

    seen = []
    url = 'https://personal.example/mcp'
    monkeypatch.setenv("SSL_CERT_FILE", certifi.where())
    monkeypatch.setenv("HTTPS_PROXY", "http://invalid.example")

    def record(**options):
        seen.append(options)
        return client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json={
            'service_id': 'colour', 'status': 'ok', 'auth_mode': 'personal-tokens',
        })))

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', record)
    assert not personal_http_transport_options({'url': url})
    opts = personal_http_transport_options({'url': url, 'personal_artifact_id': 'colour'})

    async def probe():
        await verify_personal_artifact(url[:-4] + '/artifact', 'test')
        async with opts['httpx_client_factory'](follow_redirects=True, trust_env=True):
            pass
        async with _artifact_http_client({}, direct=True, base=url):
            pass

    asyncio.run(probe())
    assert len(seen) == 3
    for config in seen:
        assert not config['trust_env'] and not config['follow_redirects']
        assert config['verify'].check_hostname and config['verify'].verify_mode == ssl.CERT_REQUIRED
    for bad in ('relative-ca.pem', str(tmp_path / "invalid.pem")):
        monkeypatch.setenv("SSL_CERT_FILE", bad)
        with pytest.raises(ValueError):
            sdk().direct_tls(url)
    assert sdk().direct_tls("http://127.0.0.1") == {}
    monkeypatch.delenv("SSL_CERT_FILE")
    assert sdk().direct_tls(url) == {}


def _during_probe(monkeypatch, module, attr, request, change):
    """The competing write has to commit before the network wait finishes."""
    started, finish = threading.Event(), threading.Event()
    original = getattr(module, attr)

    async def blocked(*args, **kwargs):
        started.set()
        assert await asyncio.to_thread(finish.wait, 10)
        return await original(*args, **kwargs)

    monkeypatch.setattr(module, attr, blocked)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(request)
        try:
            assert started.wait(3)
            pool.submit(change).result(timeout=3)
        finally:
            finish.set()
        first.result(timeout=4)


@pytest.mark.parametrize("logout", [False, True])
def test_model_probe_does_not_delay_rotation_or_logout(lab, monkeypatch, logout):
    from tcode_agent.server import web_model_api

    async def healthy(**options):
        return {"ok": True, "reason": "", "tested_at": "2026-01-01T00:00:00+00:00"}

    monkeypatch.setattr(web_model_api, "probe_model", healthy)
    owner = lab.owner()
    config = dict(name="Test", protocol="openai_compatible", base_url="https://models.example.org/v1",
                  models=["original"])
    owner.call("config/web-models/services", **config, api_key="old")
    row, = owner.get("config/web-models")["services"]
    other = lab.owner()
    probe = dict(ref="web-model-" + row["id"] + "/original", purpose="text")

    def change():
        if logout:
            owner.call("auth/logout")
        else:
            other.call("config/web-models/services", id=row["id"], **config, api_key="new")

    _during_probe(monkeypatch, web_model_api, "probe_model",
                  lambda: owner.call("config/web-models/test", **probe, status=401 if logout else 409), change)
    latest, = other.get("config/web-models")["services"]
    assert not latest.get("results")
    assert other.call("config/web-models/test", **probe)["ok"]


@pytest.mark.parametrize("edit", [False, True])
def test_slow_discovery_cannot_block_disable_or_restore_a_disabled_service(sites, tmp_path, monkeypatch, edit):
    from tcode_agent.server import direct_mcp

    async def tools(name, row):
        return [dict(name="preview", title="preview", description="preview",
                     inputSchema=dict(type="object", properties={}), output="json")]

    monkeypatch.setattr(direct_mcp, "_discover", tools)
    with sites(TCODE_MCP_CONFIG=str(tmp_path / "lab/mcp.json")) as lab:
        owner, other = lab.owner(), lab.owner()
        path = "mcp/config/new-sample"
        settings = dict(url="http://127.0.0.1:17803/mcp", site_direct=True, members=["*"])
        owner.call(path, "PUT", enabled=True, **settings, token="station." + "x" * 40)

        def read_or_save():
            if edit:
                owner.call(path, "PUT", enabled=True, **settings, token="station." + "y" * 40, status=409)
            else:
                owner.call(path + "/test", status=409)

        _during_probe(monkeypatch, direct_mcp, "_discover", read_or_save,
                      lambda: other.call(path, "PUT", enabled=False, **settings))
        other.call(path + "/test", status=409)


@pytest.mark.parametrize("edit", [False, True])
def test_late_job_protocol_discovery_cannot_publish_an_old_token(sites, tmp_path, discovery, monkeypatch, edit):
    from tcode_agent.server.compute import mcp_config

    with sites(TCODE_MCP_CONFIG=str(tmp_path / "lab/mcp.json")) as lab:
        owner, other = lab.owner(), lab.owner()
        path = "mcp/config/sum"
        owner.call(path, "PUT", **job_settings())

        def read_or_save():
            if edit:
                owner.call(path, "PUT", status=409, **job_settings(token="late" * 12))
            else:
                owner.call(path + "/test", status=409)

        _during_probe(monkeypatch, mcp_config, "_discover", read_or_save,
                      lambda: other.call(path, "PUT", **job_settings(token="", enabled=False)))
        assert owner.get("v1/compute/targets") == {"targets": []}
        other.call(path + "/test", status=409)


def test_instance_admin_can_test_saved_model_without_a_command_runner(sites, monkeypatch):
    from tcode_agent.server import web_model_api

    probes = []
    async def probe(**options):
        probes.append(options)
        return {"ok": True, "reason": "", "tested_at": "2026-01-01T00:00:00+00:00"}

    monkeypatch.setattr(web_model_api, "probe_model", probe)
    with sites() as lab:
        owner = lab.owner()
        owner.create("reader@lab.example")
        reader = lab.web("reader@lab.example")
        owner.call("config/web-models/services", name="Example", protocol="openai_compatible",
                   base_url="https://models.example.org/v1", api_key="private-example", models=["first"])
        row = owner.get("config/web-models")["services"][0]
        request = dict(ref="web-model-" + row["id"] + "/first", purpose="text")
        reader.call("config/web-models/test", status=403, **request)
        owner.call("config/web-models/test", status=400, base_url="https://unregistered.example")
        owner.call("artifact-services/test", status=403)
        assert not probes
        assert owner.call("config/web-models/test", **request)["ok"]
        assert len(probes) == 1 and probes[0]["base"] == "https://models.example.org/v1"
        assert probes[0]["trusted_config"] is False


@pytest.mark.parametrize("value", [
    "http://example.org/mcp", "https://127.0.0.1:8888/mcp", "https://example.org:25/mcp",
    "https://example.org:99999/mcp", "https://169.254.169.254/mcp", "https://[::1]/mcp",
    "https://[::ffff:127.0.0.1]/mcp", "https://0.0.0.0/mcp", "https://localhost/mcp",
    "https://example.org/%2E/mcp", "https://example.org/../mcp", "https://a.example.org/mcp?",
    "https://example.org/mcp#access", "https://example.org:/mcp", "https://192.168.1.2/mcp",
    "https://user@example.org/mcp", "http://127.0.0.1:8000/more", "https://mcp.local/v1",
    "https://example.org//mcp", "https://example.org/mcp\n", "https://[ff02::1]/mcp",
])
def test_reject_ambiguous_or_unapproved_address(value):
    with pytest.raises(ValueError):
        mcp_endpoint(value)


def test_aliases_are_reserved_at_endpoint_granularity():
    url = "https://tools.example.org/api/mcp"
    for alias in ["https://TOOLS.example.org:443/api/mcp",
                  "https://tools.example.org./api/mcp/", "https://tools.example.org:443/api/%6dcp",
                  "https://tools.example.org/api/mcp?x=y"]:
        assert same_service(url, alias)
    assert not same_service(url, "https://tools.example.org/api/mcp2")
    assert not same_service(url, "https://other.example.org/api/mcp")
    assert not same_service(url, "https://tools.example.org:8800/api/mcp")
    assert same_service("http://127.0.0.1:1900/mcp", "http://localhost:1900/server")


def test_address_authority_is_per_site_and_role(monkeypatch):
    server = "https://10.55.0.101:8812"
    base = server + "/v1"
    mcp = server + "/direct/mcp"
    monkeypatch.setenv("TCODE_SITE_MCP_PRIVATE_ENDPOINTS", mcp)
    monkeypatch.setenv("TCODE_SITE_MODEL_PRIVATE_ENDPOINTS", base)
    monkeypatch.setenv("TCODE_SITE_ORIGIN", server)
    with pytest.raises(ValueError):
        mcp_endpoint(mcp)
    assert not private_destination("MODEL", base)
    monkeypatch.setenv("TCODE_SITE_ORIGIN", "https://10.55.0.101:8813")
    assert validate_base_url(base, allow_loopback=False) == base
    assert private_destination("MODEL", base + "/chat/completions")
    assert not private_destination("MODEL", base + "2")
    assert not private_destination("MODEL", base + "/../mcp")
    assert mcp_endpoint(mcp) == mcp
    for addr in [mcp + "/jobs", base, base + "/mcp"]:
        with pytest.raises(ValueError):
            mcp_endpoint(addr)
    with pytest.raises(ValueError):
        validate_base_url(mcp, allow_loopback=False)
    monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1")
    assert not private_destination("MODEL", base)
    assert not private_destination("MCP", mcp)


def test_station_request_pins_dns_and_disallows_redirects(monkeypatch):
    async def run():
        seen = []
        endpoint = "https://tools.example.org:10443/mcp"
        values = ["1.1.1.1"]

        async def resolve(host, port, **kwargs):
            return [(0, 0, 0, "", (ip, port)) for ip in values]

        async def record(self, request):
            seen.append(request)
            return httpx.Response(303, headers={"location": endpoint + "/other"})

        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
        monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", record)
        async with StationTransport(endpoint) as t:
            with pytest.raises(httpx.ConnectError, match="重定向"):
                await t.handle_async_request(httpx.Request("POST", endpoint))
            assert seen[0].url.host == "1.1.1.1"
            assert seen[0].headers["host"] == "tools.example.org:10443"
            assert seen[0].extensions["sni_hostname"] == "tools.example.org"
            values.append("127.0.0.1")
            for address in (endpoint, endpoint + "/other"):
                with pytest.raises(httpx.ConnectError):
                    await t.handle_async_request(httpx.Request("POST", address))
            assert len(seen) == 1
    asyncio.run(run())


def test_private_api_rechecks_policy_after_client_creation(monkeypatch):
    monkeypatch.setenv("TCODE_SITE_ORIGIN", "https://site.example.org")
    address = "https://192.168.20.2:40000"
    monkeypatch.setenv("TCODE_SITE_MCP_PRIVATE_ENDPOINTS", address + "/mcp")
    monkeypatch.setenv("TCODE_SITE_MODEL_PRIVATE_ENDPOINTS", address + "/v1")

    async def run():
        async with StationTransport(address + "/mcp") as mcp, guarded_client(allow_loopback=False) as model:
            request = httpx.Request("POST", address + "/v1/chat/completions")
            assert (await model._transport._pin(request)).url == request.url
            monkeypatch.delenv("TCODE_SITE_MODEL_PRIVATE_ENDPOINTS")
            monkeypatch.delenv("TCODE_SITE_MCP_PRIVATE_ENDPOINTS")
            with pytest.raises(httpx.ConnectError):
                await model._transport._pin(request)
            with pytest.raises(httpx.ConnectError):
                await mcp.handle_async_request(httpx.Request("POST", address + "/mcp"))
    asyncio.run(run())
