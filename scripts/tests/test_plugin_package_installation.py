import hashlib
import json
import shutil
import stat
import zipfile
from collections import Counter
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tcode_agent.plugin_sdk import cli, package
from tcode_agent.plugin_sdk.community import CommunityRegistry
from tcode_agent.plugin_sdk.testing import contract_test_plugin, validate_plugin_package
from tcode_agent.plugins import package_install
from tcode_agent.plugins.manifest import PluginManifestSchemaError


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "fixture"
    assert cli.main(["create", "fixture", "--path", str(root)]) == 0
    (root / "sample.txt").write_text("original", encoding="utf-8")
    return root


def test_static_contract_reads_manifest_and_entry_once(project, monkeypatch):
    entry = project / "plugin.py"
    entry.write_text(
        "from tcode_agent.plugin_sdk import PluginContext\n"
        "from .tcode_agent import local_helper\n"
        "from tcode_agent.plugin_sdk_extra import private_helper\n"
        "raise AssertionError('the entry must stay static')\n",
        encoding="utf-8",
    )
    reads = []
    read_text = Path.read_text

    def record_read(path, *args, **kwargs):
        reads.append(path.name)
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", record_read)
    diagnostics = contract_test_plugin(project)
    assert [(item.code, item.message) for item in diagnostics] == [
        ("import.private_runtime", "line 3: tcode_agent.plugin_sdk_extra"),
    ]
    assert reads.count("plugin.json") == 1
    assert reads.count("plugin.py") == 1
    assert "plugin-async-targets-v1.schema.json" not in reads

    entry.write_text("return 1\n", encoding="utf-8")
    diagnostics = contract_test_plugin(project)
    assert len(diagnostics) == 1
    assert diagnostics[0].code == "entry.compile"
    assert "'return' outside function" in diagnostics[0].message


def test_static_contract_reports_invalid_manifest_and_target_paths_once(project):
    manifest = project / "plugin.json"
    document = json.loads(manifest.read_text(encoding="utf-8"))
    for invalid_manifest in ("{", "[]"):
        manifest.write_text(invalid_manifest, encoding="utf-8")
        diagnostics = contract_test_plugin(project)
        assert [item.code for item in diagnostics] == ["package.invalid"]
        assert validate_plugin_package(project) == [diagnostics[0].message]

    document["asyncTargets"] = ["missing.json", 4, "invalid-target.json"]
    document["workflows"] = ["missing-workflow.json"]
    manifest.write_text(json.dumps(document), encoding="utf-8")
    (project / "invalid-target.json").write_text("{}", encoding="utf-8")
    errors = validate_plugin_package(project)
    assert errors.count("asyncTargets[0]: path does not exist: missing.json") == 1
    assert errors.count("workflows[0]: path does not exist: missing-workflow.json") == 1
    assert any(error.startswith("asyncTargets.1:") for error in errors)
    assert any(error.startswith("asyncTargets: 'version' is a required property") for error in errors)


def test_cli_installs_the_same_signed_snapshot_it_verified(project, tmp_path, monkeypatch):
    manifest_path = project / "plugin.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest_path.write_text(json.dumps({**manifest, "requestedTrust": "trusted"}), encoding="utf-8")
    original = Path(package.pack_plugin(project, tmp_path / "original.tcode-plugin").path)
    private = tmp_path / "key.pem"
    package.generate_signing_key(private, tmp_path / "key.pub")
    registry = CommunityRegistry(tmp_path / "registry.json")
    release = registry.publish(original, signer="fixture", private_key_path=private)
    registry.review("fixture", release.version, status="verified", reviewer="fixture-reviewer")
    valid, errors = registry.verify_release(replace(release, version="1.0.0"))
    assert not valid and "package identity does not match registry release" in errors

    (project / "sample.txt").write_text("updated", encoding="utf-8")
    replacement = Path(package.pack_plugin(project, tmp_path / "replacement.tcode-plugin").path)
    verify = CommunityRegistry.verify_release
    opened = []
    path_open = Path.open

    def count_open(path, mode="r", *args, **kwargs):
        if path == original and mode == "rb":
            opened.append(path)
        return path_open(path, mode, *args, **kwargs)

    def verify_then_save_edit(self, item, **kwargs):
        result = verify(self, item, **kwargs)
        shutil.copyfile(replacement, original)
        return result

    monkeypatch.setattr(Path, "open", count_open)
    monkeypatch.setattr(CommunityRegistry, "verify_release", verify_then_save_edit)
    target = tmp_path / "installed"
    arguments = ["install", "fixture", release.version, "--registry", str(registry.path), "--plugin-home"]
    assert cli.main([*arguments, str(target)]) == 0
    assert opened == [original]
    assert (target / "fixture/sample.txt").read_text(encoding="utf-8") == "original"
    assert (target / "fixture/plugin.json").read_bytes() == manifest_path.read_bytes()
    assert registry.load()["installations"][0]["enabled"] is False
    second_target = tmp_path / "second"
    assert cli.main([*arguments, str(second_target)]) == 1
    assert not second_target.exists()


def test_community_publish_reads_signing_key_once(project, tmp_path, monkeypatch):
    manifest_path = project / "plugin.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest_path.write_text(json.dumps({**manifest, "requestedTrust": "trusted"}), encoding="utf-8")
    artifact = package.pack_plugin(project, tmp_path / "fixture.tcode-plugin")
    private = tmp_path / "key.pem"
    replacement = tmp_path / "replacement.pem"
    package.generate_signing_key(private, tmp_path / "key.pub")
    package.generate_signing_key(replacement, tmp_path / "replacement.pub")
    expected_public_key = package.public_key_pem(private)
    expected_signature = package.sign_digest(artifact.sha256, private)
    reads = []
    read_bytes = Path.read_bytes

    def read_and_rotate(path):
        value = read_bytes(path)
        if path == private:
            reads.append(path)
            if replacement.exists():
                replacement.replace(path)
        return value

    monkeypatch.setattr(Path, "read_bytes", read_and_rotate)
    registry = CommunityRegistry(tmp_path / "registry.json")
    release = registry.publish(artifact.path, signer="fixture", private_key_path=private)
    assert reads == [private]
    assert (release.public_key, release.signature) == (expected_public_key, expected_signature)
    assert registry.verify_release(release) == (True, [])

    target = tmp_path / "installed"
    assert cli.main([
        "install", "fixture", release.version, "--registry", str(registry.path), "--plugin-home", str(target),
    ]) == 0
    installed = json.loads((target / "fixture/plugin.json").read_text(encoding="utf-8"))
    assert installed == {**manifest, "requestedTrust": "isolated"}


def test_unpack_cleans_partial_destination_on_copy_failure(project, tmp_path, monkeypatch):
    path = package.pack_plugin(project, tmp_path / "fixture.tcode-plugin").path
    target = tmp_path / "unpacked"

    def fail_copy(source, destination, *, length):
        destination.write(source.read(8))
        raise OSError("fixture write failure")

    monkeypatch.setattr(package.shutil, "copyfileobj", fail_copy)
    with pytest.raises(OSError, match="fixture write failure"):
        package.unpack_package(path, target)
    assert not target.exists()


def test_workspace_import_keeps_package_limits_and_disabled_registration(project, tmp_path, monkeypatch):
    manifest_path = project / "plugin.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest_path.write_text(json.dumps({**manifest, "requestedTrust": "trusted"}), encoding="utf-8")
    path = Path(package.pack_plugin(project, tmp_path / "fixture.tcode-plugin").path)
    workdir = tmp_path / "workspace"
    persist = Mock()
    manager = SimpleNamespace(
        workdir=str(workdir),
        config_path=workdir / ".tcode/plugins.json",
        _load_configured_plugins=lambda: [],
        persist_plugin_enabled_state=persist,
    )
    with monkeypatch.context() as limits:
        limits.setattr(package_install, "MAX_UNPACKED_BYTES", 50)
        with pytest.raises(ValueError, match="解压后过大"):
            package_install.install_package(manager, path)
    assert not workdir.exists()
    result = package_install.install_package(manager, path)
    assert result["status"] == "installed-disabled"
    assert result["sha256"] == package.sha256_file(path)
    installed = Path(result["path"])
    assert (installed / "sample.txt").read_text(encoding="utf-8") == "original"
    assert json.loads((installed / "plugin.json").read_text(encoding="utf-8")) == manifest
    persist.assert_called_once_with(name="fixture", path=result["path"], enabled=False, config={})


@pytest.mark.parametrize(("change", "error"), [
    ({}, ""),
    ({"id": "alpha"}, "duplicate async target ID"),
    ({"dynamic_headers": {"Authorization": {"variable": "token", "description": "Fixture"}}},
     "动态 Header 名称无效"),
    ({"tools": []}, "should be non-empty"),
])
def test_workspace_import_validates_each_async_declaration_once(project, tmp_path, monkeypatch, change, error):
    manifest_path = project / "plugin.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["asyncTargets"] = ["alpha.json", "beta.json"]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    target = {
        "connection": {"urlConfig": "fixtureUrl"},
        "execution": {"mode": "blocking"},
        "tools": [{"name": "echo", "inputSchema": {}, "output": {"contract": "json"}}],
    }
    for name, definition in (("alpha", {**target, "id": "alpha"}), ("beta", {**target, "id": "beta", **change})):
        (project / f"{name}.json").write_text(json.dumps({"version": 1, "targets": [definition]}), encoding="utf-8")
    artifact = package.pack_plugin(project, tmp_path / "async.tcode-plugin")
    workspace = tmp_path / "workspace"
    manager = SimpleNamespace(
        workdir=str(workspace),
        config_path=workspace / ".tcode/plugins.json",
        _load_configured_plugins=lambda: [],
        persist_plugin_enabled_state=Mock(),
    )
    read_text = Path.read_text
    reads = Counter()

    def record_read(path, *args, **kwargs):
        reads[path.name] += 1
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", record_read)
    if error:
        with pytest.raises(PluginManifestSchemaError, match=error):
            package_install.install_package(manager, Path(artifact.path))
        assert not (workspace / ".tcode/installed-plugins/fixture").exists()
        manager.persist_plugin_enabled_state.assert_not_called()
    else:
        result = package_install.install_package(manager, Path(artifact.path))
        assert result["status"] == "installed-disabled" and result["async_targets"]
    assert reads["plugin.json"] == 0
    assert reads["alpha.json"] == reads["beta.json"] == 1
    assert reads["plugin-async-targets-v1.schema.json"] == 1


def test_streaming_pack_matches_previous_zip_bytes(project, tmp_path, monkeypatch):
    binary = project / "多字节.bin"
    binary.write_bytes(bytes(range(256)) * 4300)
    script = project / "run.sh"
    script.write_text("#!/bin/sh\n", encoding="utf-8")
    script.chmod(0o755)
    (project / "linked.sh").symlink_to(script)
    files = sorted(path for path in project.rglob("*") if path.is_file())
    ignored = [project / "dist", project / "nested/build", project / ".tcode-pack-stale"]
    for directory in ignored:
        directory.mkdir(parents=True)
        (directory / "ignored.txt").write_text("skip", encoding="utf-8")
    (project / "linked-directory").symlink_to(tmp_path, target_is_directory=True)
    (project / "broken-link").symlink_to(project / "missing.txt")
    (project / "compiled.pyc").write_text("skip", encoding="utf-8")
    manifest = json.loads((project / "plugin.json").read_text())
    inventory = [path.relative_to(project).as_posix() for path in files]
    document = {"schema_version": 1, "name": manifest["name"], "version": manifest["version"], "files": inventory}
    entries = [
        (name, path.read_bytes(), 0o755 if path.stat().st_mode & stat.S_IXUSR else 0o644)
        for name, path in zip(inventory, files)
    ]
    entries.append(("TCODE-PACKAGE.json", json.dumps(
        document, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode(), 0o644))
    baseline = tmp_path / "old.tcode-plugin"
    with zipfile.ZipFile(baseline, "w") as archive:
        for name, data, mode in entries:
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = (stat.S_IFREG | mode) << 16
            archive.writestr(info, data)

    output = project / "fixture.tcode-plugin"
    scan = package.os.scandir

    def check_scanned_directory(path):
        if not isinstance(path, int):
            assert Path(path) not in ignored + [project / "linked-directory"]
        return scan(path)

    monkeypatch.setattr(package.os, "scandir", check_scanned_directory)
    result = package.pack_plugin(project, output)
    expected = baseline.read_bytes()
    assert output.read_bytes() == expected
    assert result.sha256 == hashlib.sha256(expected).hexdigest()
    assert package.pack_plugin(project, output) == result
    assert output.read_bytes() == expected


def test_pack_failure_leaves_existing_archive_usable(project, tmp_path, monkeypatch):
    output = tmp_path / "fixture.tcode-plugin"
    original = package.pack_plugin(project, output)

    def fail_copy(source, destination, *, length):
        destination.write(source.read(8))
        raise OSError("fixture pack failure")

    monkeypatch.setattr(package.shutil, "copyfileobj", fail_copy)
    with pytest.raises(OSError, match="fixture pack failure"):
        package.pack_plugin(project, output)
    assert package.inspect_package(output)["sha256"] == original.sha256
    assert not list(tmp_path.glob(".tcode-pack-*"))

    manifest = project / "plugin.json"
    manifest_bytes = manifest.read_bytes()
    with pytest.raises(ValueError, match="cannot replace plugin.json"):
        package.pack_plugin(project, manifest)
    assert manifest.read_bytes() == manifest_bytes
