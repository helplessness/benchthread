"""SDK authoring and workspace imports must agree before the first install."""
import json
import zipfile
from pathlib import Path

import pytest

from tcode_agent.plugin_sdk.cli import main
from tcode_agent.plugin_sdk.package import PACKAGE_METADATA, open_package, pack_plugin
from tcode_agent.plugin_sdk.testing import validate_plugin_package
from tcode_agent.plugins.manager import PluginManager
from tcode_agent.plugins.manifest import load_manifest
from tcode_agent.plugins.package_install import delete_package, install_package


def test_workspace_name_contract_and_isolated_install(tmp_path):
    for name in ("a", "2", "lab-review", "lab_review", "7" * 64, "a" * 64):
        source = tmp_path / "projects" / name
        assert main(["create", name, "--path", str(source)]) == 0
        assert not validate_plugin_package(source)
        package = tmp_path / f"{name}.tcode-plugin"
        assert main(["pack", str(source), "--output", str(package)]) == 0
        manager = PluginManager(str(tmp_path / "workspace"))
        installed = install_package(manager, package)
        assert installed["status"] == "installed-disabled" and installed["name"] == name
        target = Path(installed["path"])
        assert target.name == name and load_manifest(target).name == name
        assert manager._load_configured_plugins()[-1]["enabled"] is False
        with pytest.raises(FileExistsError):
            install_package(manager, package)
        # Preserve the user's exported report and excerpt outside the install tree.
        results = Path(manager.workdir) / "results" / name
        results.mkdir(parents=True)
        report = results / "report.md"
        excerpt = results / "excerpt.txt"
        report.write_text(f"# {name}\nR-12: 87 → 76\n", encoding="utf-8")
        excerpt.write_text("R-12: 87 → 76", encoding="utf-8")
        saved = {p: p.read_bytes() for p in (report, excerpt)}
        assert delete_package(manager, name)["results_preserved"]
        assert not target.exists() and source.exists()
        assert all(p.read_bytes() == content for p, content in saved.items())


def test_legacy_manifests_are_readable_but_cannot_create_incompatible_packages(tmp_path):
    root = tmp_path / "source"
    assert main(["create", "old", "--path", str(root)]) == 0
    manifest = root / "plugin.json"
    original = json.loads(manifest.read_text())
    manager = PluginManager(str(tmp_path / "workspace"))
    for name in ("lab.review", "a" * 65, "Lab", " lab", ".a", "-a", "_a", "a/b", "a\n"):
        assert main(["create", "--path", str(tmp_path / "bad"), "--", name]) == 1
        assert not (tmp_path / "bad").exists()
        manifest.write_text(json.dumps({**original, "name": name}))
        assert any("工作区插件名称" in message for message in validate_plugin_package(root))
        with pytest.raises(ValueError, match="工作区插件名称"):
            pack_plugin(root)
        if name not in ("lab.review", "a" * 65):
            continue
        assert load_manifest(root).name == name
        package = tmp_path / "legacy.tcode-plugin"
        with zipfile.ZipFile(package, "w") as z:
            z.write(manifest, "plugin.json")
            z.writestr(PACKAGE_METADATA, json.dumps({"name": name, "version": original["version"],
                                                     "schema_version": 1, "files": ["plugin.json"]}))
        with open_package(package) as old:
            assert old.info["name"] == name
        with pytest.raises(ValueError, match="旧标识"):
            install_package(manager, package)
    assert not manager.config_path.exists()


def test_workspace_package_does_not_replace_other_sources_or_failed_imports(tmp_path, monkeypatch):
    manager = PluginManager(str(tmp_path / "workspace"))
    source = tmp_path / "source"
    assert main(["create", "review", "--path", str(source)]) == 0
    package = Path(pack_plugin(source).path)
    manager.persist_plugin_enabled_state(name="review", path=str(source), enabled=False, config={})
    before = manager.config_path.read_bytes()
    with pytest.raises(FileExistsError):
        install_package(manager, package)
    assert manager.config_path.read_bytes() == before
    manager = PluginManager(str(tmp_path / "second"))
    def fail(**_):
        raise OSError("disk full")
    monkeypatch.setattr(manager, "persist_plugin_enabled_state", fail)
    with pytest.raises(OSError, match="disk full"):
        install_package(manager, package)
    assert not (manager.config_path.parent / "installed-plugins" / "review").exists()
    assert (source / "plugin.py").is_file()
