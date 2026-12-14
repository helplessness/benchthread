"""Opening a side chat on a restored task must leave its model and plugin scope intact."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tcode_agent.plugins import api as plugin_api
from tcode_agent.server import auth, catalog_api, state, subagents_api, workdirs
from tcode_agent.server.state import ServerState
from tcode_agent.session.manager import Session, SessionManager
from tcode_agent.types import Message


@pytest.fixture
def restored(tmp_path, monkeypatch):
    root = str(tmp_path.resolve())
    monkeypatch.setenv("TCODE_WORKDIR", root)
    monkeypatch.setenv("TCODE_WORKSPACE_STATE_DB", str(tmp_path / "workspaces.sqlite3"))
    monkeypatch.setenv("TCODE_USER_WORKDIRS_ROOT", str(tmp_path / "workdirs"))
    monkeypatch.setenv("TCODE_DEFAULT_TENANT_ID", "tenant")
    monkeypatch.setenv("TCODE_DEFAULT_USER_ID", "owner")
    monkeypatch.setenv("TCODE_DEFAULT_WORKSPACE_ID", "workspace-1")
    monkeypatch.setattr(ServerState, "_workdir", root)
    monkeypatch.setattr(ServerState, "sessions", {})
    monkeypatch.setattr(state, "trigger_plugin_event_background", lambda *args: None)
    monkeypatch.setattr(state, "ConfigManager", SimpleNamespace(load=lambda _: None, get_default_agent=lambda: "build"))
    monkeypatch.setattr(auth, "auth_required", lambda: False)
    workdirs.set_workspace_state(root, workdirs.resolve_workspace_context(), "purged")
    folder = workdirs.resolve_user_workdir_path(root, "ws1")
    folder.mkdir(parents=True)
    parent = Session("restored", workdir=str(folder), workspace_id="ws1",
                     tenant_id="tenant", user_id="owner", messages=[Message(id="reply", role="assistant", content="ok")])
    monkeypatch.setattr(SessionManager, "_loaded", True)
    monkeypatch.setattr(SessionManager, "_sessions", {parent.id: parent})
    monkeypatch.setattr(SessionManager, "create", AsyncMock(side_effect=lambda session_id, **kw: Session(session_id, **kw)))
    monkeypatch.setattr(SessionManager, "update", AsyncMock())
    child = SimpleNamespace(isolated=True, execution_workdir=str(folder / "side"), resource_context={}, to_dict=lambda: {})
    monkeypatch.setattr(subagents_api.AgentWorkspaceManager, "create", lambda **kw: child)
    monkeypatch.setattr(catalog_api, "native_model_ids", lambda wd: ["test/local"] if wd == parent.workdir else [])
    monkeypatch.setattr(catalog_api, "runtime_registry", SimpleNamespace(probes=AsyncMock(return_value=[])))
    monkeypatch.setattr(catalog_api, "agent_backend_registry", SimpleNamespace(get=lambda _: None, list=lambda: []))
    monkeypatch.setattr(catalog_api, "_load_tcode_config", lambda _: {})
    manager = SimpleNamespace(workdir=parent.workdir, _load_configured_plugins=lambda: [])
    monkeypatch.setattr(plugin_api, "_get_plugin_manager", AsyncMock(return_value=manager))
    app = FastAPI()
    for router in (subagents_api.router, catalog_api.router, plugin_api.router):
        app.include_router(router)
    with TestClient(app) as client:
        yield client, parent


@pytest.mark.parametrize("cached", [False, True])
def test_side_chat_does_not_create_or_mutate_parent_runtime(restored, cached):
    client, parent = restored
    if cached:
        ServerState.sessions[parent.id] = dict(workdir=parent.workdir, workspace_id="ws1",
                                               tenant_id="tenant", user_id="owner", agent_name="build", model="test/local")
    before = dict(ServerState.sessions.get(parent.id, {}))
    response = client.post("/api/subagents/side-question", json={
        "parent_session_id": parent.id, "create_only": True, "source_message_id": "reply",
    })
    assert response.status_code == 200, response.text
    assert ServerState.sessions[response.json()["session_id"]]["workspace_id"] == parent.workspace_id
    params = {"session_id": parent.id}
    runtimes = client.get("/api/chat/runtimes", params=params)
    assert runtimes.status_code == 200, runtimes.text
    assert runtimes.json()["runtimes"][0]["models"] == ["test/local"]
    assert client.get("/api/models", params=params).json()["config_workdir"] == parent.workdir
    assert client.get("/api/plugins/panels", params={**params, "workdir": parent.workdir}).status_code == 200
    assert ServerState.sessions.get(parent.id, {}) == before


def test_unbound_runtime_root_does_not_override_real_workspace_or_revive_it(restored):
    client, parent = restored
    ServerState.get_or_create_session(parent.id)
    params = {"session_id": parent.id, "workspace_id": "ws1"}
    assert client.get("/api/models", params=params).json()["config_workdir"] == parent.workdir
    workdirs.set_workspace_state(ServerState.get_workdir(), workdirs.resolve_workspace_context(workspace_id="ws1"), "purged")
    params["workspace_id"] = "another"
    assert client.get("/api/chat/runtimes", params=params).status_code == 410
    assert client.get("/api/models", params=params).status_code == 410


def test_missing_parent_folder_never_falls_back_to_another_active_workspace(restored):
    client, parent = restored
    Path(parent.workdir).rmdir()
    other = workdirs.resolve_user_workdir_path(ServerState.get_workdir(), "other")
    other.mkdir()
    params = {"session_id": parent.id, "workspace_id": "other"}
    assert client.get("/api/models", params=params).status_code == 404
    assert client.get("/api/chat/runtimes", params=params).status_code == 404
    assert not Path(parent.workdir).exists()


def test_bound_runtime_keeps_its_execution_directory(restored):
    client, parent = restored
    execution = Path(parent.workdir) / "isolated"
    execution.mkdir()
    ServerState.sessions[parent.id] = {
        "workdir": str(execution), "workspace_id": parent.workspace_id,
        "tenant_id": parent.tenant_id, "user_id": parent.user_id,
    }
    response = client.get("/api/models", params={"session_id": parent.id})
    assert response.json()["config_workdir"] == str(execution)
