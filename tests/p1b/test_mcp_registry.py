"""Site configuration must not depend on desktop, private packages or a second registry."""
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from tcode_agent.mcp.site_targets import reserved
from tcode_agent.server import job_protocol
from tcode_agent.server.compute.mcp_config import registry


@pytest.fixture
def discovery(monkeypatch):
    path = Path(__file__).parents[2] / "examples/third_party_mcp/json-async/plugin/async-targets.json"
    target, = json.loads(path.read_text())["targets"]
    rules = dict(server="sum", label="求和", version=1, execution=target["execution"], tools=target["tools"])
    observed = []

    @asynccontextmanager
    async def open_client(destination, context=None, *, timeout, station):
        assert context is None
        assert station and 0 < timeout <= (30 if destination["url"].startswith("https://") else 12)

        async def read_resource(name):
            assert name == "tcode://async-target/v1"
            observed.append(destination["url"])
            return [SimpleNamespace(text=json.dumps(rules))]

        async def list_tools():
            tools = []
            for k, name in target["execution"].items():
                if k == "mode":
                    continue
                fields = {"request_id": "string", "tool": "string", "arguments": "object"} if k == "submitTool" else {
                    "request_id" if k == "lookupTool" else "job_id": "string"}
                schema = {"type": "object", "properties": {k: {"type": v} for k, v in fields.items()}}
                tools.append(SimpleNamespace(name=name, inputSchema=schema))
            return tools

        yield SimpleNamespace(read_resource=read_resource, list_tools=list_tools)

    monkeypatch.setattr(job_protocol, "_client", open_client)
    return rules, observed


def settings(**updates):
    return {**dict(site_async=True, url="http://127.0.0.1:17902/mcp", token="abc-" * 12,
                   enabled=True, members=["*"]), **updates}


def test_no_direct_or_cross_member_fallback_and_no_credential_reuse(sites, tmp_path, discovery):
    file = tmp_path.resolve() / "lab/mcp.json"
    path = "mcp/config/sum"
    with sites(TCODE_MCP_CONFIG=str(file)) as lab:
        admin = lab.owner()
        for payload, code in [
            (dict(url=settings()["url"]), 403),
            (settings(command="noop"), 400),
            (settings(members=["other"]), 400),
            (settings(url="https://example.test/mcp"), 400),
            (settings(token=""), 400),
            (settings(url="http://127.0.0.1:17902/mcp?query"), 400),
        ]:
            admin.call(path, "PUT", status=code, **payload)
        assert not file.exists() and not discovery[1]
        admin.call(path, "PUT", **settings())
        original = file.read_bytes()
        admin.call(path, "PUT", status=400, **settings(url="http://127.0.0.1:17903/mcp", token=""))
        assert len(discovery[1]) == 1
        admin.call(path, "PUT", status=400, url=settings()["url"])
        admin.call("mcp/config/reload", status=403)
        discovery[0]["server"] = "wrong"
        admin.call(path, "PUT", status=502, **settings())
        assert file.read_bytes() == original
        os.environ["TCODE_DESKTOP_MANAGED"] = "1"
        assert registry() is None and not reserved("sum")
