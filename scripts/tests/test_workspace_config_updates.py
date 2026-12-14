import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from tcode_agent.config.manager import ConfigManager
from tcode_agent.learning.manager import LearningManager
from tcode_agent.server import config_runtime_api
from tcode_agent.server.chat_setup import _persist_model_selection_for_workdir


def test_default_model_selection_only_updates_the_instance_file(tmp_path, monkeypatch):
    monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1")
    monkeypatch.delenv("TCODE_DESKTOP_TEST_INSTANCE", raising=False)
    root = tmp_path / "instance"
    root.mkdir()
    monkeypatch.setenv("TCODE_CONFIG_ROOT", str(root))
    parent = tmp_path / "tcode.json"
    parent.write_text('{"provider":{"file":{"models":{"small":{},"large":{}}}}}')
    primary = root / "tcode.json"
    primary.write_text('{"model":"file/small","retained":{"mode":"review"}}')
    original = parent.read_bytes()

    assert _persist_model_selection_for_workdir("file/large", workdir=str(root), prefer_local=False) == "file/large"
    assert json.loads(primary.read_text()) == {"model": "file/large", "retained": {"mode": "review"}}
    assert parent.read_bytes() == original

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    local = workspace / "tcode.json"
    local.write_text('{"model":"file/small",')
    with pytest.raises(HTTPException) as result:
        _persist_model_selection_for_workdir("file/large", workdir=str(workspace), prefer_local=True)
    assert result.value.status_code == 409
    assert local.read_text() == '{"model":"file/small",'


def test_learning_is_an_owned_workspace_override_under_a_fixed_config_root(tmp_path, monkeypatch):
    monkeypatch.delenv("TCODE_LEARNING_ENABLED", raising=False)
    monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1")
    root = tmp_path / "instance"
    workspace = tmp_path / "mine"
    other = tmp_path / "other"
    for path in (root, workspace, other):
        path.mkdir()
    monkeypatch.setenv("TCODE_CONFIG_ROOT", str(root))
    primary = root / "tcode.json"
    primary.write_text('{"learning":{"enabled":true,"reflection":{"ttl_days":21}},"permission":{"bash":"deny"}}')
    original = primary.read_bytes()
    local = workspace / "tcode.json"
    local.write_text('{"learning":{"reflection":{"ttl_days":1}},"permission":{"bash":"allow"}}')
    monkeypatch.setattr(config_runtime_api, "require_current_user", lambda _: SimpleNamespace(tenant_id="tenant", user_id="owner"))

    async def session(session_id, *, tenant_id, user_id, workspace_id):
        if (session_id, tenant_id, user_id, workspace_id) == ("unbound", "tenant", "owner", "mine"):
            return SimpleNamespace(workdir="")
        if (session_id, tenant_id, user_id, workspace_id) == ("chat", "tenant", "owner", "mine"):
            return SimpleNamespace(workdir=str(workspace))

    monkeypatch.setattr(config_runtime_api.SessionManager, "get", session)
    app = FastAPI()
    app.include_router(config_runtime_api.router)
    params = {"session_id": "chat", "workspace_id": "mine"}
    with TestClient(app) as client:
        assert client.get("/api/config/learning", params=params).json()["enabled"] is True
        assert client.put("/api/config/learning", params={**params, "session_id": "unbound"},
                          json={"enabled": False}).status_code == 409
        assert client.put("/api/config/learning", params={**params, "workspace_id": "other"},
                          json={"enabled": False}).status_code == 404
        response = client.put("/api/config/learning", params=params, json={"enabled": False})
        assert response.json() == {"success": True, "enabled": False, "editable": True}
        snapshot = client.get("/api/config/effective", params=params).json()["config"]

    entry = next(row for row in snapshot["entries"] if row["key"] == "learning.enabled")
    assert entry["value"] is False and entry["source"] == str(local.resolve())
    assert not LearningManager._config(str(workspace)).enabled
    assert ConfigManager.get_config_copy()["learning"]["reflection"]["ttl_days"] == 21
    assert ConfigManager.get_permission("bash") == "deny"
    assert json.loads(local.read_text())["learning"] == {"enabled": False, "reflection": {"ttl_days": 1}}
    assert primary.read_bytes() == original
    assert LearningManager._config(str(other)).enabled
    assert not (other / "tcode.json").exists()
