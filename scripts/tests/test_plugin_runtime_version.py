import json
from types import SimpleNamespace

import pytest

from tcode_agent.plugins import isolation, manager
from tcode_agent.plugins.manifest import PLUGIN_API_VERSION, PluginManifestApiVersionError


@pytest.mark.parametrize(
    ("trust", "accepted", "rejected", "mode"),
    [
        ("isolated", "==3.12.14", ">=3.13", "isolated-worker"),
        ("trusted", "==3.13.11", "<3.13", "trusted-worker"),
    ],
)
def test_frozen_plugin_checks_the_python_version_of_its_execution_mode(
    tmp_path, monkeypatch, trust, accepted, rejected, mode,
):
    root = tmp_path / "plugin"
    root.mkdir()
    (root / "plugin.py").write_text("raise AssertionError('plugin imported during admission')\n")
    manifest = {
        "name": "version-fixture",
        "version": "1.0.0",
        "apiVersion": PLUGIN_API_VERSION,
        "sdk": ">=1.0.0,<2.0.0",
        "python": accepted,
        "runtime": "python",
        "entry": "plugin.py:Plugin",
        "provides": ["fixture.version@1"],
        "requires": [],
        "optional": [],
        "permissions": [],
        "scope": "workspace",
        "configSchema": None,
        "requestedTrust": trust,
        "desktopRuntime": "trusted-worker",
    }
    monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1")
    monkeypatch.setenv("TCODE_PLUGIN_TRUSTED_ALLOWLIST", manifest["name"])
    monkeypatch.setattr(isolation, "sys", SimpleNamespace(frozen=True))
    monkeypatch.setattr(isolation, "platform", SimpleNamespace(python_version=lambda: "3.13.11"))
    monkeypatch.setattr(isolation, "isolation_backend", lambda: "macos-sandbox-exec")
    monkeypatch.setattr(manager, "isolation_backend", isolation.isolation_backend)
    monkeypatch.setattr(isolation, "native_python_version", lambda executable: "3.12.14")

    plugins = manager.PluginManager(str(tmp_path))
    config = {"name": manifest["name"], "path": str(root)}
    (root / "plugin.json").write_text(json.dumps(manifest))
    assert plugins._prepare_plugin(config).execution_mode == mode

    (root / "plugin.json").write_text(json.dumps({**manifest, "python": rejected}))
    with pytest.raises(PluginManifestApiVersionError, match="does not include runtime"):
        plugins._prepare_plugin(config)
