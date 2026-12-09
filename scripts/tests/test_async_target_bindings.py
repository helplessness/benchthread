import json
import sqlite3
from threading import get_ident
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tcode_agent.plugins import async_targets
from tcode_agent.plugins.registry import PluginRegistry
from tcode_agent.server import plugin_async_targets_api


def test_existing_bindings_gain_index_and_stay_owner_scoped(tmp_path, monkeypatch):
    root = tmp_path / ".tcode"
    root.mkdir()
    server = "plugin-echo"
    alice = "lab/alice"
    bob = "lab/bob"
    state = {"origin": "mcp-config", "server": server, "active": True}
    rows = [
        (alice, "broken", "bad", "{"),
        (bob, "mcp-config", "echo", json.dumps({
            **state, "version": "bob-v1", "declaration": {"name": "bob"},
        })),
        (alice, "mcp-config", "echo", json.dumps({
            **state, "version": "alice-v1", "declaration": {"name": "alice"},
        })),
        (alice, "mcp-config", "paused", json.dumps({
            **state, "server": "plugin-paused", "active": False, "version": "paused-v1",
        })),
        *(
            (alice, "mcp-config", f"other-{i}", json.dumps({**state, "server": f"plugin-other-{i}"}))
            for i in range(60)
        ),
    ]
    with sqlite3.connect(root / "plugin-async-targets.sqlite") as db:
        db.execute("CREATE TABLE bindings (owner TEXT, plugin TEXT, target TEXT, data TEXT, PRIMARY KEY(owner,plugin,target))")
        db.executemany("INSERT INTO bindings VALUES (?, ?, ?, ?)", rows)

    load = Mock(wraps=json.loads)
    monkeypatch.setattr(async_targets.json, "loads", load)
    assert async_targets.find_target(tmp_path, server, alice) == {"name": "alice"}
    assert load.call_count == 1
    assert async_targets.find_target(tmp_path, server, bob) == {"name": "bob"}
    assert async_targets.find_target(tmp_path, server, "lab/unknown") is None
    assert async_targets.find_target(tmp_path, server) == {"name": "bob"}
    assert async_targets.approved_target_version(tmp_path, alice, server) == "alice-v1"
    assert async_targets.registered_target_version(tmp_path, bob, server) == "bob-v1"
    assert async_targets.registered_target_version(tmp_path, alice, "plugin-paused") == "paused-v1"
    assert async_targets.approved_target_version(tmp_path, alice, "plugin-paused") == ""
    with pytest.raises(ValueError, match="已停用"):
        async_targets.find_target(tmp_path, "plugin-paused", alice)

    with async_targets.store(tmp_path) as db:
        plan = db.execute(
            f"EXPLAIN QUERY PLAN SELECT data FROM bindings WHERE ({async_targets._SERVER_KEY})=? AND owner=?",
            (server, alice),
        ).fetchall()
        assert any("idx_async_bindings_server_owner" in row[-1] and "owner=?" in row[-1] for row in plan)
        assert db.execute("SELECT COUNT(*) FROM bindings").fetchone()[0] == len(rows)


def test_plugin_binding_preserves_dynamic_rules_and_registration_checks(tmp_path, monkeypatch):
    owner = "lab/alice"
    server = "plugin-fixture"
    plugin = object()
    default_rules = {"X-Project": {"variable": "project"}}
    bound_rules = {"X-Experiment": {"variable": "experiment"}}
    declaration = {"id": "echo", "dynamic_headers": default_rules}
    monkeypatch.setattr(PluginRegistry, "get", lambda name: plugin if name == "fixture" else None)
    monkeypatch.setattr(async_targets, "plugin_targets", lambda loaded: [declaration] if loaded is plugin else [])
    state = {
        "server": server, "active": True, "version": "registered-v2",
        "config": {"dynamic_headers": bound_rules},
    }
    async_targets.save_binding(tmp_path, owner, "fixture", "echo", state)
    assert async_targets.find_target(tmp_path, server, owner) == {**declaration, "dynamic_headers": bound_rules}
    assert async_targets.approved_target_version(tmp_path, owner, server) == "registered-v2"

    monkeypatch.setattr(PluginRegistry, "get", lambda _: None)
    with pytest.raises(ValueError, match="已停用"):
        async_targets.find_target(tmp_path, server, owner)
    assert async_targets.approved_target_version(tmp_path, owner, server) == ""


def test_target_list_batches_only_declared_bindings_for_each_owner(tmp_path, monkeypatch):
    plugin = SimpleNamespace(name="fixture", manifest={"asyncTargets": ["definitions.json"]})
    declarations = [
        {"id": name, "connection": {}, "execution": {"mode": "remote-job"}, "tools": [{"name": "report"}]}
        for name in ("second", "first", "unconfigured")
    ]
    owner = "lab/alice"
    async_targets.save_binding(str(tmp_path), owner, "fixture", "first", {
        "active": True, "version": "alice-v1", "server": "plugin-alice",
        "config": {"compute_url": "https://approved.example.invalid/mcp"},
        "draft_config": {"compute_url": "https://draft.example.invalid/mcp"},
    })
    async_targets.save_binding(str(tmp_path), "lab/bob", "fixture", "first", {
        "active": False, "server": "plugin-bob",
        "config": {"compute_url": "https://bob.example.invalid/mcp"},
    })
    async_targets.save_binding(str(tmp_path), owner, "removed-plugin", "retired", {"active": True})

    loop_threads = []

    async def scope(request):
        loop_threads.append(get_ident())
        return str(tmp_path), request.headers["x-fixture-owner"]

    opens = []
    original_store = async_targets.store
    def store(workdir):
        assert get_ident() != loop_threads[-1]
        opens.append(workdir)
        return original_store(workdir)

    monkeypatch.setattr(plugin_async_targets_api, "scope", scope)
    monkeypatch.setattr(PluginRegistry, "list_all", lambda: [plugin])
    monkeypatch.setattr(async_targets, "plugin_targets", lambda _: declarations)
    monkeypatch.setattr(async_targets, "registry_token", lambda: "")
    monkeypatch.setattr(async_targets, "gateway_url", lambda: "http://127.0.0.1:30871")
    monkeypatch.setattr(async_targets, "store", store)
    app = FastAPI()
    app.include_router(plugin_async_targets_api.router)

    with TestClient(app) as client:
        def read_targets(account):
            response = client.get("/api/plugins/async-targets", headers={"x-fixture-owner": account})
            return response.raise_for_status().json()["targets"]

        alice = read_targets(owner)
        bob = read_targets("lab/bob")
        assert opens == [str(tmp_path), str(tmp_path)]
        assert [row["target"] for row in alice] == ["second", "first", "unconfigured"]
        assert [row["target"] for row in bob] == ["second", "first", "unconfigured"]
        assert alice[1]["active"] and alice[1]["has_draft"] and alice[1]["version"] == "alice-v1"
        assert alice[1]["url"] == "https://draft.example.invalid/mcp"
        assert bob[1]["server"] == "plugin-bob" and not bob[1]["has_draft"]
        assert bob[1]["url"] == "https://bob.example.invalid/mcp"
        assert alice[2]["server"] != bob[2]["server"]

        declarations.clear()
        assert read_targets(owner) == []
        assert len(opens) == 2
