import asyncio
import json
import os
import stat
from types import SimpleNamespace

import pytest

from tcode_agent.config.effective import redact_config_value
from tcode_agent.config.manager import ConfigManager
from tcode_agent.config.task_snapshot import TaskConfigSnapshotStore, _json_fingerprint
from tcode_agent.plugins import api
from tcode_agent.plugins.manager import PluginManager
from tcode_agent.plugins.manifest import PLUGIN_API_VERSION


@pytest.fixture
def snapshot_workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("TCODE_CONFIG_ROOT", str(tmp_path))
    monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1")
    monkeypatch.setenv("TCODE_CONFIG_SNAPSHOT_TTL_DAYS", "0")
    TaskConfigSnapshotStore.clear_memory()
    yield tmp_path
    TaskConfigSnapshotStore.clear_memory()
    ConfigManager.reload(str(tmp_path), emit=False)


def test_durable_snapshot_retains_runtime_values_and_redacts_credentials(snapshot_workspace):
    root = snapshot_workspace
    config_file = root / "tcode.json"
    note = "Full operational prompt. " * 80
    rules = [f"fixture-category-{index:03d}" for index in range(120)]
    token = "fixture-only-credential"
    config = {
        "agent": {"build": {"prompt": note, "max_tokens": 2048, "optional_value": None}},
        "provider": {"fixture": {"options": {"baseURL": "https://one.example.test/v1", "apiKey": token}}},
        "permission": {"fixture": rules},
    }
    config_file.write_text(json.dumps(config))
    (root / "plugins.json").write_text(json.dumps({
        "auto_discover": False, "plugins": [{"name": "fixture", "config": {"options": rules}}],
    }))
    ConfigManager.reload(str(root), emit=False)
    snapshot = TaskConfigSnapshotStore.capture(str(root), task_id="fixture-task")
    path = TaskConfigSnapshotStore._path(snapshot.snapshot_id, str(root))
    stored = path.read_text()
    assert token not in stored
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    durable = json.loads(stored)["runtime_config"]
    assert durable["permission"]["fixture"] == rules
    assert durable["agent"]["build"]["prompt"] == note
    assert len(snapshot.to_dict()["runtime_config"]["permission"]["fixture"]) == 100
    assert len(snapshot.to_dict()["runtime_config"]["agent"]["build"]["prompt"]) < len(note)

    config["provider"]["fixture"]["options"]["apiKey"] = "rotated-fixture-key"
    config["agent"]["build"]["max_tokens"] = 8192
    config_file.write_text(json.dumps(config))
    ConfigManager.reload(str(root), emit=False)
    TaskConfigSnapshotStore.clear_memory()
    recovered = TaskConfigSnapshotStore.get(snapshot.snapshot_id, str(root)).runtime_config
    assert recovered["agent"]["build"] == {"prompt": note, "max_tokens": 2048, "optional_value": None}
    assert recovered["provider"]["fixture"]["options"]["apiKey"] == "rotated-fixture-key"
    assert recovered["__task_snapshot_plugins__"]["configured"][0]["config"]["options"] == rules
    assert recovered["permission"]["fixture"] == rules

    config["provider"]["fixture"]["options"]["baseURL"] = "https://two.example.test/v1"
    config_file.write_text(json.dumps(config))
    ConfigManager.reload(str(root), emit=False)
    TaskConfigSnapshotStore.clear_memory()
    recovered = TaskConfigSnapshotStore.get(snapshot.snapshot_id, str(root)).runtime_config
    assert recovered["provider"]["fixture"]["options"] == {"baseURL": "https://one.example.test/v1"}


def test_legacy_snapshot_loads_but_workspace_scope_applies_to_cache_and_disk(snapshot_workspace):
    root = snapshot_workspace
    config = {"model": "fixture/model", "tool": {"apiKey": "fixture-only-key"}}
    (root / "tcode.json").write_text(json.dumps(config))
    ConfigManager.reload(str(root), emit=False)
    snapshot = TaskConfigSnapshotStore.capture(str(root), task_id="fixture-task")
    other = root / "other"
    other.mkdir()
    with pytest.raises(ValueError, match="another workspace"):
        TaskConfigSnapshotStore.get(snapshot.snapshot_id, str(other))

    path = TaskConfigSnapshotStore._path(snapshot.snapshot_id, str(root))
    legacy = snapshot.to_dict()
    redacted = redact_config_value("config", snapshot.runtime_config, max_depth=8)
    legacy["runtime_config"] = redacted
    legacy["config_fingerprint"] = _json_fingerprint({"effective": legacy["effective_config"], "runtime_config": redacted})
    path.write_text(json.dumps(legacy))
    other_path = TaskConfigSnapshotStore._path(snapshot.snapshot_id, str(other))
    other_path.parent.mkdir(parents=True)
    other_path.write_bytes(path.read_bytes())
    TaskConfigSnapshotStore.clear_memory()
    with pytest.raises(ValueError, match="another workspace"):
        TaskConfigSnapshotStore.get(snapshot.snapshot_id, str(other))
    recovered = TaskConfigSnapshotStore.get(snapshot.snapshot_id, str(root)).runtime_config
    assert recovered["model"] == "fixture/model"
    assert recovered["tool"]["apiKey"] == "fixture-only-key"


def _discovered_plugin(root, name, description):
    path = root / "plugins" / name
    path.mkdir(parents=True)
    (path / "plugin.py").write_text("raise AssertionError('catalog imported a plugin')\n")
    (path / "plugin.json").write_text(json.dumps({
        "name": name, "version": "1.0.0", "apiVersion": PLUGIN_API_VERSION,
        "sdk": ">=1.0.0,<2.0.0", "python": ">=3.11", "runtime": "python",
        "entry": "plugin.py:Plugin", "provides": [], "requires": [], "optional": [],
        "permissions": [], "scope": "workspace", "configSchema": None,
        "requestedTrust": "isolated", "description": description,
    }))
    return path


def test_task_adopts_live_plugin_order_and_private_project_paths(snapshot_workspace, monkeypatch):
    project = snapshot_workspace
    private = project / ".tcode-local"
    workspace = project / "workdir"
    private.mkdir()
    (workspace / ".tcode").mkdir(parents=True)
    monkeypatch.setenv("TCODE_CONFIG_ROOT", str(private))
    monkeypatch.delenv("TCODE_PROJECT_ROOT", raising=False)
    (project / "local-plugins" / "project-plugin").mkdir(parents=True)
    (private / "tcode.json").write_text(json.dumps({
        "plugins": [{"name": "declared", "path": "./selected-manually", "enabled": False}],
    }))
    (private / "plugins.json").write_text(json.dumps({"plugins": [
        {"name": "project-plugin", "path": "./local-plugins/project-plugin"},
        {"name": "owned", "path": "./shared-duplicate"},
    ]}))
    owner_config = workspace / ".tcode" / "plugins.json"
    owner_config.write_text(json.dumps({"plugins": [{"name": "owned", "path": "./owned-plugin"}]}))
    _discovered_plugin(private, "declared", "Shadowed automatic plugin")
    discovered = _discovered_plugin(private, "automatic", "From the effective config root")
    _discovered_plugin(workspace, "automatic", "From the wrong root")

    manager = PluginManager(str(workspace))
    live = manager._load_configured_plugins()
    assert [(item["name"], item["path"], item["enabled"]) for item in live] == [
        ("owned", "./owned-plugin", True),
        ("project-plugin", "./local-plugins/project-plugin", True),
        ("declared", "./selected-manually", False),
        ("automatic", str(discovered), True),
    ]
    assert manager._resolve_plugin_root(live[1]) == (project / "local-plugins" / "project-plugin").resolve()
    assert manager._resolve_plugin_root(live[3]) == discovered.resolve()
    assert live[3]["_source_root"] == str(workspace.resolve())

    snapshot = TaskConfigSnapshotStore.capture(str(workspace), task_id="plugin-selection")
    assert snapshot.summary["plugins"] == ["owned", "project-plugin", "automatic"]
    owner_config.unlink()
    (private / "plugins.json").write_text(json.dumps({"auto_discover": False, "plugins": []}))
    assert manager._load_configured_plugins() != live
    TaskConfigSnapshotStore.clear_memory()
    restored = TaskConfigSnapshotStore.get(snapshot.snapshot_id, str(workspace))
    with ConfigManager.bind_snapshot(snapshot.snapshot_id, restored.runtime_config, workdir=str(workspace)):
        assert manager._load_configured_plugins() == live


def test_legacy_plugin_snapshot_keeps_historical_order(snapshot_workspace):
    workdir = str(snapshot_workspace)
    manager = PluginManager(workdir)
    config = {
        "plugins": [{"name": "legacy", "path": "./current-declaration"}],
        "__task_snapshot_plugins__": {
            "schema_version": 1,
            "config_root": workdir,
            "configured": [],
            "discovered": [{"name": "legacy", "path": "./old-discovery", "enabled": True}],
        },
    }
    with ConfigManager.bind_snapshot("v1-fixture", config, workdir=workdir):
        [plugin] = manager._load_configured_plugins()
        assert plugin["path"] == "./old-discovery"


def test_catalog_shows_unconfigured_plugin_without_loading_it(snapshot_workspace, monkeypatch):
    private = snapshot_workspace / "config"
    workspace = snapshot_workspace / "workspace"
    private.mkdir()
    workspace.mkdir()
    monkeypatch.setenv("TCODE_CONFIG_ROOT", str(private))
    (private / "tcode.json").write_text("{}")
    (private / "plugins.json").write_text('{"auto_discover": false}')
    candidate = _discovered_plugin(private, "candidate", "Available for explicit load")
    _discovered_plugin(workspace, "candidate", "Wrong workspace shadow")
    manager = PluginManager(str(workspace))

    assert manager._load_configured_plugins() == []
    [entry] = manager.list_available_plugins()
    assert not entry["enabled"]
    assert not entry["loaded"]
    assert entry["description"] == "Available for explicit load"

    async def get_manager(workdir=None):
        return manager

    async def load_explicitly(config):
        assert manager._resolve_plugin_root(config) == candidate.resolve()
        return SimpleNamespace(to_dict=lambda: {"name": config["name"]})

    monkeypatch.setattr(api, "_get_plugin_manager", get_manager)
    monkeypatch.setattr(manager, "load_plugin", load_explicitly)
    response = asyncio.run(api.load_plugin(api.PluginLoadRequest(name=entry["name"], path=entry["path"])))
    assert response["success"]
    [saved] = manager._load_configured_plugins()
    assert saved["enabled"]
    assert saved["path"] == str(candidate.resolve())
