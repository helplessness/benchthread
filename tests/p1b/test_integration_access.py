"""Public MCP policy tests. No remote worker, private package or model is started."""
import json
from types import SimpleNamespace

import pytest

from test_compute import EXAMPLES, config
from tcode_agent.server.compute.clients import MCP
from tcode_agent.server.compute.dispatch import Dispatcher
from tcode_agent.server.compute.gateway import Gateway

API = "v1/integrations"
NAME = "fixture-new-420"


def create(web, permissions=("submit", "files", "cancel"), status=200):
    return web.call(API, name="CI access", targets=[NAME], permissions=list(permissions), days=1, status=status)


def connect(s, info):
    return SimpleNamespace(client=s.client(), auth={"Authorization": "Bearer " + info["token"]})


def rpc(who, method, status=200, **params):
    result = who.client.post(MCP, headers=who.auth,
                             json={"id": 1, "jsonrpc": "2.0", "method": method, "params": params})
    assert result.status_code == status, result.text[:120]
    if status == 200:
        assert "result" in result.json(), result.text[:150]
        return result.json()["result"]


def invoke(who, name, fail=None, **params):
    result = rpc(who, "tools/call", name=name, arguments=params)
    assert result["isError"] is (fail is not None), str(result)[:200]
    data = result["structuredContent"]
    if fail:
        assert data["status"] == fail
    return data


def registry(home, reads=False, writes=False):
    env = config(home, files=reads, without_cancel=not reads)
    path = home / "compute.json"
    settings = json.loads(path.read_text())
    entry = settings["targets"][0]
    definition = json.loads((EXAMPLES / entry["declaration"]).read_text())
    target = definition["targets"][0]
    target["tools"][0]["output"]["contract"] = "artifact-bundle-v1" if writes else "json"
    entry.update(id=NAME, integrations=True, token_env="TCODE_COMPUTE_FIXTURE", declaration=str(home / "contract.json"))
    (home / "contract.json").write_text(json.dumps(definition))
    path.write_text(json.dumps(settings))
    return env


@pytest.fixture(autouse=True)
def no_dispatch(monkeypatch):
    async def describe(self, target, context, timeout, action, arguments, **kw):
        assert action == "describe"
        return {}

    monkeypatch.setattr(Gateway, "invoke", describe)
    monkeypatch.setattr(Dispatcher, "claim", lambda *args, **kw: None)


def test_external_grants_rotate_revoke_and_cannot_use_account(sites, tmp_path):
    with sites(**registry(tmp_path)) as s:
        web = s.owner()
        issued = create(web, ())
        one = connect(s, issued)
        assert web.get(API)["clients"][0]["id"] == issued["id"]
        assert "token" not in web.get(API)["clients"][0]
        assert rpc(one, "initialize", protocolVersion="2025-06-18")["protocolVersion"] == "2025-06-18"
        assert {t["name"] for t in rpc(one, "tools/list")["tools"]} == {
            "describe_targets", "lookup_submission", "get_job"}
        invoke(one, "submit_job", fail=403)
        invoke(one, "cancel_job", fail=403)
        assert one.client.get("/api/auth/me", headers=one.auth).status_code >= 400
        assert one.client.get("/api/v1/compute/targets", headers=one.auth).status_code >= 400
        assert web.client.post(MCP, headers=one.auth, json={}).status_code == 401
        replacement = web.call(API + "/" + issued["id"] + "/rotate")
        rpc(one, "ping", status=401)
        two = connect(s, replacement)
        assert rpc(two, "ping") == {}
        web.call(API + "/" + issued["id"], "DELETE")
        rpc(two, "ping", status=401)
        assert web.get(API)["clients"] == []
