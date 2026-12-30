"""Only admission can reconnect. A direct tools/call has no idempotency key."""
import asyncio
from contextlib import asynccontextmanager
import ssl

import httpx
import pytest

from tcode_agent.server import direct_mcp, job_protocol
from tcode_agent.providers.site_transport import HandshakeInterrupted, StationTransport
from test_direct_mcp import PATH, active, provider, settings


REMOTE = "https://10.34.0.7:17533/published/mcp"


@pytest.mark.parametrize("fault, recoverable", [
    (ssl.SSLEOFError, True), (ConnectionResetError, True),
    (ssl.SSLCertVerificationError, False), (ssl.SSLError, False), (OSError, False),
])
def test_transport_marks_only_interrupted_handshakes(monkeypatch, fault, recoverable):
    async def interrupted(self, request):
        try:
            raise fault()
        except OSError:
            try:
                raise OSError() from None
            except OSError as wrapper:
                raise httpx.ConnectError("failed", request=request) from wrapper

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", interrupted)
    monkeypatch.setenv("TCODE_SITE_ORIGIN", "https://lab.test")
    monkeypatch.setenv("TCODE_SITE_MCP_PRIVATE_ENDPOINTS", REMOTE)

    async def check():
        async with StationTransport(REMOTE) as transport:
            with pytest.raises(httpx.ConnectError) as caught:
                await transport.handle_async_request(httpx.Request("POST", REMOTE))
            assert isinstance(caught.value, HandshakeInterrupted) is recoverable

    asyncio.run(check())


@pytest.fixture
def site(sites, tmp_path, provider):
    provider.url = REMOTE
    with sites(TCODE_MCP_CONFIG=str(tmp_path / "lab/mcp.json"), TCODE_SITE_MCP_PRIVATE_ENDPOINTS=REMOTE) as lab:
        admin = lab.owner()
        admin.call(PATH, "PUT", **settings(url=REMOTE))
        yield lab, admin


def intercept(monkeypatch, phase, problem, *, repeat=False):
    connect = job_protocol._client
    attempts = []

    async def trip(point):
        if point == phase and (repeat or len(attempts) == 1):
            # A concurrent Web request must not re-enter its own ASGI portal.
            raise await asyncio.to_thread(problem)

    @asynccontextmanager
    async def opened(*args, **kwargs):
        attempts.append(kwargs["timeout"])
        await trip("initialize")
        async with connect(*args, **kwargs) as client:
            listing = client.list_tools

            async def methods():
                await trip("list")
                return await listing()

            client.list_tools = methods
            yield client
            await trip("close")

    monkeypatch.setattr(job_protocol, "_client", opened)
    return attempts


@pytest.mark.parametrize("phase", ["initialize", "list"])
def test_preflight_gets_one_new_session_and_calls_once(site, provider, monkeypatch, phase):
    def transient():
        failure = RuntimeError("private URL")
        failure.__cause__ = HandshakeInterrupted("private header")
        return failure

    attempts = intercept(monkeypatch, phase, transient)
    with active(site[1]) as call:
        assert not call().error
    assert attempts == [40, 40]
    assert provider.calls == [{"query": "hello"}]


def test_first_attempt_can_stall_but_does_not_own_full_window(site, provider, monkeypatch):
    connect = job_protocol._client
    stages = []

    @asynccontextmanager
    async def held(*args, **kwargs):
        if not stages:
            try:
                await asyncio.Future()
            finally:
                stages.append("closed")
        async with connect(*args, **kwargs) as client:
            stages.append("ready")
            yield client

    monkeypatch.setattr(job_protocol, "_client", held)
    monkeypatch.setattr(direct_mcp, "_FIRST_ATTEMPT_SECONDS", .02)
    with active(site[1]) as call:
        assert not call().error
    assert stages == ["closed", "ready"] and len(provider.calls) == 1


@pytest.mark.parametrize("problem", [httpx.ConnectError, RuntimeError, ValueError, asyncio.CancelledError])
def test_no_second_session_after_policy_or_unknown_failure(site, provider, monkeypatch, problem, caplog):
    attempts = intercept(monkeypatch, "initialize", lambda: problem("canary-secret"))
    with active(site[1]) as call:
        if problem is asyncio.CancelledError:
            with pytest.raises(asyncio.CancelledError):
                call()
        else:
            result = call()
            assert result.error and "canary-secret" not in result.error
    assert len(attempts) == 1 and not provider.calls and "canary-secret" not in caplog.text


@pytest.mark.parametrize("phase", ["call", "close"])
def test_post_dispatch_failure_never_replays(site, provider, monkeypatch, phase):
    def lost():
        raise httpx.RemoteProtocolError("lost response")

    attempts = intercept(monkeypatch, phase, lambda: httpx.ReadError("closing"))
    provider.hook = lost if phase == "call" else None
    with active(site[1]) as call:
        assert "勿重复" in call().error
    assert len(attempts) == len(provider.calls) == 1


def test_retry_is_bounded_and_schema_is_rechecked(site, provider, monkeypatch):
    with active(site[1]) as call:
        with monkeypatch.context() as patch:
            attempts = intercept(patch, "list", TimeoutError, repeat=True)
            assert "尚未执行" in call().error
            assert len(attempts) == 2

        attempts = intercept(monkeypatch, "list", lambda: httpx.RemoteProtocolError("closed"))
        provider.methods[0].description = "changed"
        assert call().error
    assert len(attempts) == 2 and not provider.calls


@pytest.mark.parametrize("context", ["chat", "check", "edit"])
def test_disable_while_connecting_blocks_second_credential_use(site, provider, monkeypatch, context):
    lab, owner = site
    other = lab.owner()

    def revoke():
        other.call(PATH, "PUT", **settings(url=REMOTE, enabled=False, token=""))
        return httpx.ReadError("dropped")

    attempts = intercept(monkeypatch, "list", revoke)
    if context == "chat":
        with active(owner) as call:
            assert call().error
    elif context == "check":
        owner.call(PATH + "/test", status=409)
    else:
        owner.call(PATH, "PUT", status=409, **settings(url=REMOTE))
    assert len(attempts) == 1 and not provider.calls
    assert not owner.call("v1/workbench", action="direct_tools")["result"]


def test_admin_probe_rechecks_session_and_never_issues_call(site, provider, monkeypatch):
    owner = site[1]
    with monkeypatch.context() as patch:
        attempts = intercept(patch, "initialize", TimeoutError)
        assert owner.call(PATH + "/test")["tools"] == ["lookup"]
        assert attempts == [30, 30]

    def logout():
        owner.call("auth/logout")
        return TimeoutError()

    attempts = intercept(monkeypatch, "initialize", logout)
    owner.call(PATH + "/test", status=401)
    assert len(attempts) == 1 and not provider.calls


def test_existing_loopback_remains_single_attempt(sites, tmp_path, provider, monkeypatch):
    with sites(TCODE_MCP_CONFIG=str(tmp_path / "lab/mcp.json")) as lab:
        owner = lab.owner()
        owner.call(PATH, "PUT", **settings())
        attempts = intercept(monkeypatch, "list", httpx.ReadError)
        with active(owner) as call:
            assert call().error
        assert len(attempts) == 1 and not provider.calls
