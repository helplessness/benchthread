"""Direct tools are scoped to an authenticated turn, even without a job runner."""
import asyncio
import secrets
from contextlib import asynccontextmanager, contextmanager
from types import SimpleNamespace as Box

import pytest

from tcode_agent.mcp.agent_integration import MCPTool
from tcode_agent.mcp.site_targets import reserved, turn_catalog
from tcode_agent.runtime.async_resume import active_origin
from tcode_agent.server import job_protocol, site_identity
from tcode_agent.server.compute import chat
from tcode_agent.tools.base import ToolContext


NAME = "read-only"
PATH = "mcp/config/" + NAME
KEY = "mcp_" + NAME + "_lookup"
URL = "http://127.0.0.1:17803/mcp"


def settings(**overrides):
    return {**dict(site_direct=True, url=URL, token="station." + secrets.token_urlsafe(36),
                   enabled=True, members=["*"]), **overrides}


@pytest.fixture
def provider(monkeypatch):
    meta = {"version": 1, "server": NAME, "output": "json"}
    method = Box(name="lookup", description="查找条目。", meta={"tcode/direct": meta},
                 inputSchema=dict(type="object", properties={"query": {"type": "string"}}, required=["query"]))
    state = Box(calls=[], methods=[method], meta=meta, hook=None, checks=0, url=URL, prefix="station.",
                reply=Box(is_error=False, structured_content=dict(ok=True, answer="yes"), content=[Box(type="text")]))

    @asynccontextmanager
    async def connect(destination, *, station, timeout):
        assert station and destination["url"] == state.url and destination["token"].startswith(state.prefix)
        state.last_timeout = timeout

        async def discover():
            state.checks += 1
            return state.methods

        async def call(name, args, raise_on_error):
            assert name == "lookup" and not raise_on_error
            state.calls.append(args)
            if state.hook:
                state.hook()
            return state.reply

        yield Box(list_tools=discover, call_tool=call)

    monkeypatch.setattr(job_protocol, "_client", connect)
    return state


def actor(account):
    return site_identity.identify(account.client.cookies[site_identity.COOKIE])


@contextmanager
def active(account):
    origin = dict(session_id="s", request_id="r")
    turn = chat.catalog(actor(account), origin, [])
    info = turn.definitions()[KEY]
    tool = MCPTool(info["server"], info["tool"], info["description"], info["inputSchema"], info["_meta"])
    stamp, catalog = active_origin.set(origin), turn_catalog.set(turn)
    try:
        def call(session="s", **args):
            return asyncio.run(tool.execute({"query": "hello", **args}, ToolContext(session, "m", "build", None)))
        yield call
    finally:
        turn.active = False
        turn_catalog.reset(catalog)
        active_origin.reset(stamp)


def test_remote_direct_revoke_during_call_no_replay_or_new_jobs(sites, tmp_path, provider, monkeypatch):
    config = tmp_path / "lab/mcp.json"
    provider.url, provider.prefix = "https://10.34.0.5:17532/published/mcp", "api."
    payload = settings(url=provider.url, token="api." + secrets.token_urlsafe(36))
    with sites(TCODE_MCP_CONFIG=str(config), TCODE_SITE_MCP_PRIVATE_ENDPOINTS=provider.url) as lab:
        owner = lab.owner()
        owner.call(PATH, "PUT", **payload)
        assert provider.last_timeout == 30
        assert reserved("third", provider.url + "?alias")
        assert not reserved("third", provider.url + "/another")
        with active(owner) as call:
            assert not call().error
            provider.hook = lambda: monkeypatch.delenv("TCODE_SITE_MCP_PRIVATE_ENDPOINTS")
            assert call().error and len(provider.calls) == 2
            assert call().error and len(provider.calls) == 2
        assert not owner.call("v1/workbench", action="direct_tools")["result"]
        owner.call(PATH, "PUT", **settings(url=provider.url, enabled=False, token=""))
        owner.call(PATH, "DELETE")
        assert not reserved(NAME)
