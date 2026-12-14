import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from tcode_agent.server import desktop_api
from tcode_agent.server.desktop_blender import start_optional_blender
from tcode_agent.server.desktop_config import prepare_services


PROJECT = Path(__file__).resolve().parents[2]


def test_fresh_desktop_creates_config_without_starting_optional_bridge(tmp_path, monkeypatch):
    monkeypatch.setattr("tcode_agent.runtime.sandbox.macos_native.probe", lambda: True)
    source = tmp_path / "config" / "desktop-mcp.json"
    with patch.dict(os.environ, {"TCODE_CONFIG_ROOT": str(source.parent)}, clear=True):
        assert start_optional_blender(PROJECT, tmp_path) is None
        assert not source.exists()
        prepare_services(PROJECT, tmp_path)
        stored = json.loads(source.read_text())
        assert stored["$desktop"]["managed_job_protocol"] is False
        assert stored["job-protocol-mcp"]["enabled"] is False
        assert json.loads(Path(os.environ["TCODE_MCP_CONFIG"]).read_text()) == {}


def test_managed_blender_is_projected_without_rewriting_saved_services(tmp_path, monkeypatch):
    monkeypatch.setattr("tcode_agent.runtime.sandbox.macos_native.probe", lambda: True)
    source = tmp_path / "settings" / "custom-desktop-mcp.json"
    source.parent.mkdir()
    source.write_text(json.dumps({
        "blender-mcp": {"url": "http://127.0.0.1:10131/mcp", "enabled": True},
        "research": {"url": "https://research.example.test/mcp"},
    }))
    original = source.read_bytes()
    with patch.dict(os.environ, {"TCODE_DESKTOP_MCP_CONFIG": str(source)}, clear=True):
        prepare_services(PROJECT, tmp_path)
        effective = Path(os.environ["TCODE_MCP_CONFIG"])
        assert set(json.loads(effective.read_text())) == {"research"}
        os.environ["TCODE_DESKTOP_BLENDER_MCP_URL"] = "http://127.0.0.1:10132/mcp"
        prepare_services(PROJECT, tmp_path)
        services = json.loads(effective.read_text())
        assert services["research"]["url"] == "https://research.example.test/mcp"
        assert services["blender-mcp"]["url"] == os.environ["TCODE_DESKTOP_BLENDER_MCP_URL"]
        assert source.read_bytes() == original


def test_partial_desktop_mcp_save_preserves_other_settings(tmp_path, monkeypatch):
    source = tmp_path / "desktop-mcp.json"
    source.write_text(json.dumps({
        "$desktop": {
            "artifact_services": {
                "one": {"url": "https://one.example.test"},
                "two": {"url": "https://two.example.test"},
            },
            "artifact_default_service_id": "one",
            "artifact_target_services": {"jobs": "one"},
        },
        "job-protocol-mcp": {
            "url": "https://jobs.example.test/mcp",
            "headers": {"X-Example": "fixture"},
            "timeout": 7200,
        },
        "research": {"url": "https://research.example.test/mcp"},
    }))
    monkeypatch.setenv("TCODE_DESKTOP_MCP_CONFIG", str(source))
    user = SimpleNamespace(role="owner")
    monkeypatch.setattr(desktop_api, "require_current_user", lambda _: user)
    app = FastAPI()
    app.include_router(desktop_api.desktop_router("fixture"))
    with TestClient(app) as client:
        endpoint = "/api/desktop/services/config"
        assert client.put(endpoint, json={"transport": "sse"}).json()["restart_required"]
        assert client.put(endpoint, json={"artifact_default_service_id": "two"}).status_code == 200
        response = client.get(endpoint).json()
        assert response["job_protocol_enabled"] is True
        assert response["job_protocol_url"] == "https://jobs.example.test/mcp"
        assert response["transport"] == "sse"
        assert response["artifact_service_url"] == "https://two.example.test"
        assert response["artifact_target_services"] == {"jobs": "one"}
        after = json.loads(source.read_text())
        assert after["job-protocol-mcp"]["headers"] == {"X-Example": "fixture"}
        assert after["job-protocol-mcp"]["timeout"] == 7200
        assert after["research"]["url"] == "https://research.example.test/mcp"

        saved = source.read_bytes()
        assert client.put(endpoint, json={"job_protocol_enabled": "false"}).status_code == 400
        user.role = "member"
        assert client.put(endpoint, json={"transport": "streamable-http"}).status_code == 403
        assert source.read_bytes() == saved
