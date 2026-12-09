import hashlib
import json
from types import SimpleNamespace

import pytest

from tcode_agent.mcp import dynamic_headers
from tcode_agent.mcp.manager_auto import MCPManager
from tcode_agent.plugins.async_targets import save_binding


class Uncopyable:
    def __deepcopy__(self, memo):
        pytest.fail("fingerprinting copied a business argument")


def test_fingerprint_does_not_copy_business_arguments(monkeypatch):
    rules = {"X-Project-ID": {"variable": "project", "description": "项目编号"}}
    monkeypatch.setattr(MCPManager, "_server_configs", {"fixture": {"dynamic_headers": rules}})
    business = {"source": Uncopyable()}
    assert dynamic_headers.fingerprint_arguments("unconfigured", business) is business

    values = {"project": "fixture-7"}
    supplied = {"input": {dynamic_headers.CONTEXT: values, "data": Uncopyable()}}
    _, snapshot = dynamic_headers.snapshot("fixture", {"input": {dynamic_headers.CONTEXT: values}})
    digest = hashlib.sha256(json.dumps(snapshot, sort_keys=True, ensure_ascii=False).encode()).hexdigest()

    result = dynamic_headers.fingerprint_arguments("fixture", business, values_from=supplied)
    assert result == {"arguments": business, "call_context": "sha256://" + digest}
    assert result["arguments"] is business
    assert supplied["input"][dynamic_headers.CONTEXT] is values
    assert snapshot["values"] == values and snapshot["values"] is not values

    for call in (
        {"input": {"data": Uncopyable()}},
        {"input": {dynamic_headers.CONTEXT: {"project": "invalid\r\nvalue"}}},
        {dynamic_headers.CONTEXT: values, "input": {dynamic_headers.CONTEXT: values}},
    ):
        with pytest.raises(ValueError):
            dynamic_headers.fingerprint_arguments("fixture", business, values_from=call)


def test_split_preserves_aliases_and_leaves_original_untouched():
    wrapper = {dynamic_headers.CONTEXT: {"project": "fixture"}, "item": {"name": "result"}}
    arguments = {dynamic_headers.CONTEXT: None, "input": wrapper, "payload": wrapper}
    business, values = dynamic_headers.split(arguments)
    assert values == {"project": "fixture"}
    assert dynamic_headers.CONTEXT not in business
    assert business["input"] == {"item": {"name": "result"}}
    assert business["input"] is business["payload"]
    assert business["input"]["item"] is not wrapper["item"]
    assert wrapper[dynamic_headers.CONTEXT] == {"project": "fixture"}


def test_plugin_snapshot_uses_the_current_owners_recorded_version(tmp_path, monkeypatch):
    server = "plugin-fixture"
    rules = {"X-Project": {"variable": "project", "description": "项目编号"}}
    state = {
        "origin": "mcp-config", "server": server, "active": True,
        "declaration": {"dynamic_headers": rules},
    }
    monkeypatch.setattr(MCPManager, "_server_configs", {})
    save_binding(tmp_path, "lab/bob", "mcp-config", "fixture", {**state, "version": "bob-v1"})
    save_binding(tmp_path, "lab/alice", "mcp-config", "fixture", {**state, "version": "alice-v2"})
    context = SimpleNamespace(extra={
        "control_workdir": str(tmp_path), "tenant_id": "lab", "user_id": "alice", "workspace_id": "ws",
    })
    business, frozen = dynamic_headers.snapshot(
        server, {"text": "echo", dynamic_headers.CONTEXT: {"project": "fixture-7"}}, context,
    )
    assert business == {"text": "echo"}
    assert frozen["values"] == {"project": "fixture-7"}
    assert frozen["target_version"] == "alice-v2"
