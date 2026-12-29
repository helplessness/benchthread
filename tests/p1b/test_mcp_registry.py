"""Site configuration must not depend on desktop, private packages or a second registry."""
import json
import os
import stat
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from tcode_agent.mcp.site_targets import reserved
from tcode_agent.server import job_protocol
from tcode_agent.server.compute.catalog import Catalog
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


def test_remote_admin_roles_and_policy_retirement_keep_other_services(sites, tmp_path, discovery, monkeypatch):
    open_client = job_protocol._client
    timeouts = []

    def observe(*args, **kwargs):
        timeouts.append(kwargs["timeout"])
        return open_client(*args, **kwargs)

    monkeypatch.setattr(job_protocol, "_client", observe)
    dest = "https://10.50.1.8:14321/api/mcp"
    source = tmp_path.resolve() / "lab/mcp.json"
    path = "mcp/config/sum"
    with sites(TCODE_MCP_CONFIG=str(source)) as lab:
        admin = lab.owner()
        admin.create("member@example.test")
        member = lab.web("member@example.test")
        payload = settings(url=dest, members=[member.uid])
        admin.call(path, "PUT", status=400, **payload)
        assert discovery[1] == []
        monkeypatch.setenv("TCODE_SITE_MCP_PRIVATE_ENDPOINTS", dest)
        member.call(path, "PUT", status=403, **payload)
        assert not discovery[1]
        assert payload["token"] not in repr(admin.call(path, "PUT", **payload))
        assert discovery[1] == [dest]
        assert member.get("v1/compute/targets")["targets"]
        assert not admin.get("v1/compute/targets")["targets"]
        assert reserved("another", dest + "/")
        assert not reserved("another", dest + "2")
        discovery[0]["server"] = "other"
        admin.call("mcp/config/other", "PUT", **settings())
        assert timeouts == [30, 10]
        # Two admin registrations in one catalog must keep separate transport budgets.
        from tcode_agent.server.compute.catalog import discovery_seconds
        catalog = Catalog()
        assert catalog.network_for(catalog.entries["sum"])["query"] == 30_000
        assert catalog.network_for(catalog.entries["other"])["query"] == 10_000
        assert discovery_seconds(dest) == 30 and discovery_seconds(settings()["url"]) == 12
        monkeypatch.delenv("TCODE_SITE_MCP_PRIVATE_ENDPOINTS")
        catalog = Catalog()
        assert set(catalog.entries) == {"other"} and set(catalog.readers) == {"sum", "other"}
        assert catalog.readers["sum"].permits((None, admin.tid, member.uid), False)
        assert discovery[1] == [dest, settings()["url"]]
        admin.call(path, "PUT", **{**payload, "token": "", "enabled": False})
        assert reserved("alias", dest)
        assert discovery[1] == [dest, settings()["url"]]


def test_remote_schema_checked_before_send_intent_and_one_method_can_change(sites, tmp_path, discovery):
    import asyncio
    from copy import deepcopy
    from unittest.mock import AsyncMock
    from tcode_agent.server.compute.catalog import Rejected
    from tcode_agent.server.compute.gateway import Gateway

    rules, _ = discovery
    original = rules["tools"][0]
    added = dict(deepcopy(original), name="added", argumentStyle="input_config")
    rules["tools"].append(added)
    with sites(TCODE_MCP_CONFIG=str(tmp_path.resolve() / "lab/mcp.json")) as lab:
        admin = lab.owner()
        admin.call("mcp/config/sum", "PUT", **settings(url="https://tools.example.org/mcp"))
        first, second = Catalog().entries.values()
        gateway = object.__new__(Gateway)
        intent = AsyncMock()
        rules["tools"].reverse()
        assert asyncio.run(gateway.invoke(first, {}, 1000, "describe", {})) == first.info
        added["inputSchema"]["properties"]["scope"] = {"type": "string"}
        assert asyncio.run(gateway.invoke(first, {}, 1000, "describe", {})) == first.info
        with pytest.raises(Rejected, match="contract_changed"):
            asyncio.run(gateway.invoke(second, {}, 1000, "submitTool", {}, before=intent))
        intent.assert_not_awaited()
        rules["tools"].append(original)
        with pytest.raises(Rejected, match="contract_changed"):
            asyncio.run(gateway.invoke(first, {}, 1000, "describe", {}))


def test_web_admin_sole_registry_is_live_and_durable(sites, tmp_path, discovery):
    file = tmp_path.resolve() / "lab/mcp.json"
    cfg = dict(TCODE_MCP_CONFIG=str(file))
    path, targets = "mcp/config/sum", "v1/compute/targets"
    with sites(**cfg) as lab:
        admin = lab.owner()
        assert admin.reload()["capabilities"]["site_mcp"]
        admin.create("member@example.test")
        member = lab.web("member@example.test")
        assert admin.get(targets) == {"targets": []} and not file.exists()
        member.get("mcp/config", status=403)
        member.call(path, "PUT", status=403, **settings())
        assert discovery[1] == []
        result = admin.call(path, "PUT", **settings(members=[member.uid]))
        public = admin.get("mcp/config")
        assert public["servers"] == [result["server"]]
        assert result["server"]["members"] == [member.uid]
        assert stat.S_IMODE(file.stat().st_mode) == 0o600
        assert reserved("sum") and reserved("alias", "http://localhost:17902/mcp")
        assert not reserved("other", "http://127.0.0.1:17903/mcp")
        assert not admin.get(targets)["targets"]
        descriptor, = member.get(targets)["targets"]
        assert descriptor["tool"] == "sum_numbers" and not descriptor["external"]
        assert "url" not in descriptor and "members" not in descriptor
        assert settings()["token"] not in repr([public, result, descriptor, Catalog().entries])
        assert admin.call(path + "/test")["tools"] == ["sum_numbers"]
        member.call(path + "/test", status=403)
        assert member.get("v1/compute/jobs")["jobs"] == []
        admin.call(path, "PUT", **settings(token=""))
        assert admin.get(targets)["targets"] == [descriptor]
    with sites(**cfg) as lab:
        admin = lab.owner()
        assert admin.get(targets)["targets"] == [descriptor]
        admin.call(path, "PUT", **settings(token="", enabled=False))
        assert admin.get(targets)["targets"] == [] and reserved("sum")
        assert "sum" in Catalog().readers
        admin.call(path, "DELETE")
        assert not reserved("sum") and not admin.get("mcp/config")["servers"]


def test_held_publication_allows_only_permissions_without_rediscovery_or_resuming(
    sites, tmp_path, discovery, monkeypatch
):
    import asyncio
    from test_compute import call, data
    from tcode_agent.maintenance.runtime import current
    from tcode_agent.server.compute.dispatch import Dispatcher
    from tcode_agent.server.compute.station import change_state
    from tcode_agent.server.compute.storage import find

    async def idle(service):
        await asyncio.Future()

    monkeypatch.setattr(Dispatcher, "run", idle)
    path = "mcp/config/sum"
    with sites(TCODE_MCP_CONFIG=str(tmp_path.resolve() / "lab/mcp.json")) as lab:
        admin = lab.owner()
        admin.create("member@example.test")
        member = lab.web("member@example.test")
        admin.call(path, "PUT", **settings())
        key = call(member, "jobs", data(member, target="sum"), 201)["execution_id"]
        reduced = settings(token="", members=[admin.uid])
        admin.call(path, "PUT", status=409, **reduced)  # queued, not a held publication
        service = current().compute

        def held(next_ms):
            with service.store.change(key) as db:
                change_state(db, find(db, key), service.clock(), execution_state="succeeded",
                             handoff_state="finished", queue_state="reconcile", check_state="unknown",
                             publication_state="pending", next_ms=next_ms, reason_code="publication_pending")

        held(service.clock() + 60000)
        admin.call(path, "PUT", status=409, **reduced)
        held(None)
        original = call(member, "jobs/" + key)
        before = list(discovery[1])
        for paused in (True, False):
            server, = admin.get("mcp/config")["servers"]
            admin.call(path, "PUT", **settings(token="", policy_version=server["policy_version"],
                                                tool_policies={"sum_numbers": {"paused": paused}}))
            assert bool(call(member, "targets")["targets"]) is not paused
            assert call(member, "jobs/" + key) == original
        admin.call(path, "PUT", **reduced)
        call(member, "jobs/" + key, status=404)
        assert not call(member, "targets")["targets"]
        assert discovery[1] == before
        admin.call(path, "PUT", status=409, **settings(token="", enabled=False))
        admin.call(path, "PUT", status=409, **settings(token="rotated-" * 8))
        admin.call(path, "DELETE", status=409)
        admin.call(path, "PUT", **settings(token=""))
        assert call(member, "jobs/" + key) == original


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
