import json
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from scripts.dshlib.sdk_readiness import plugin_sdk_public_contract, plugin_sdk_v1_readiness_document
from tcode_agent.plugins import api


def test_reference_scan_excludes_unofficial_packages_and_entries_outside_package(tmp_path):
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    (plugins / "outside.py").write_text("from tcode_agent.private import private_name\n")
    for name, entry in (
        ("example_plugin", "../outside.py"),
        ("enzyme_entity_discovery_demo", "plugin.py"),
        ("third_party", "plugin.py"),
    ):
        package = plugins / name
        package.mkdir()
        (package / "plugin.json").write_text(json.dumps({
            "name": name, "entry": entry + ":Plugin", "contributes": ["tools"],
        }))
        (package / "plugin.py").write_text(
            "from tcode_agent.plugin_sdk_extra import not_an_sdk_export\n"
            "raise AssertionError('static scan must not import the plugin')\n"
        )

    report = plugin_sdk_v1_readiness_document(tmp_path)
    packages = {item["name"]: item for item in report["reference_plugins"]["packages"]}
    assert set(packages) == {"example_plugin", "enzyme_entity_discovery_demo"}
    assert packages["example_plugin"]["package_errors"] == ["entry:path-escapes-package"]
    assert packages["example_plugin"]["private_runtime_imports"] == []
    assert packages["enzyme_entity_discovery_demo"]["private_runtime_imports"] == [
        "line 1: tcode_agent.plugin_sdk_extra",
    ]
    assert report["reference_plugins"]["qualified_names"] == []
    assert not report["ready_to_freeze_v1"]


def test_repository_evidence_and_public_contract_are_current():
    root = Path(__file__).resolve().parents[2]
    contracts = root / "tcode_agent/plugins/contracts"
    readiness = plugin_sdk_v1_readiness_document(root)
    assert json.loads((contracts / "plugin_sdk_v1_readiness.json").read_text()) == readiness
    public_contract = contracts / "plugin_api_v1.json"
    assert json.loads(public_contract.read_text()) == plugin_sdk_public_contract(public_contract, readiness)
    for gate in readiness["gates"]:
        assert all((root / path).is_file() for path in gate["evidence"])
    assert readiness["ready_to_freeze_v1"] == (not readiness["required_blockers"])
    assert "final_cleanup_execution" not in readiness


def test_readiness_api_works_with_packaged_snapshot_only(tmp_path, monkeypatch):
    contracts = tmp_path / "contracts"
    contracts.mkdir()
    snapshot = contracts / "plugin_sdk_v1_readiness.json"
    fixture = {"schema_version": 1, "status": "blocked"}
    snapshot.write_text(json.dumps(fixture))
    monkeypatch.setattr(api, "__file__", str(tmp_path / "api.py"))
    app = FastAPI()
    app.include_router(api.router)
    app.dependency_overrides[api._authorize_plugin_request] = lambda: None

    with TestClient(app) as client:
        path = "/api/plugins/sdk-readiness"
        assert client.get(path).json() == {"success": True, "readiness": fixture}
        snapshot.unlink()
        assert client.get(path).status_code == 503
