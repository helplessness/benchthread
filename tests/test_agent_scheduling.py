"""Offline tests for real task dispatch, worker ownership and native session reuse."""

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest

from tcode_agent.agent.agent import Agent
from tcode_agent.server.state import ServerState
from tcode_agent.session.manager import SessionManager
from tcode_agent.team.coordinator import _apply_allowed_tools_to_worker_agent
from tcode_agent.team.registry import WorkerRegistry
from tcode_agent.tools.base import ToolContext
from tcode_agent.tools.builtin.task import TaskTool
from tcode_agent.tools.registry import ToolRegistry
from tcode_agent.types import AgentInfo


def test_builder_proxy_policy_is_scoped_to_its_desktop_model(monkeypatch):
    from tcode_agent.swarm import builder

    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid")
    monkeypatch.setenv("NO_PROXY", "prior.example")
    monkeypatch.delenv("no_proxy", raising=False)
    children = []

    async def capture_child(*args, env, **kwargs):
        children.append(env)
        raise builder.BuilderUnavailable("captured")

    monkeypatch.setattr(builder.asyncio, "create_subprocess_exec", capture_child)
    for base, desktop, site, excluded in (
        ("http://127.0.0.1:8888/v1", True, False, "127.0.0.1"),
        ("http://[::1]/v1", True, False, "::1"),
        ("http://localhost/v1", True, False, "localhost"),
        ("http://localhost.example.com/v1", True, False, ""),
        ("http://127.0.0.1/v1", False, False, ""),
        ("http://127.0.0.1/v1", True, True, ""),
    ):
        monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1" if desktop else "0")
        monkeypatch.setenv("TCODE_SITE_ORIGIN", "https://site.example" if site else "")
        provider = SimpleNamespace(_base_url=base, _api_key="test")
        with pytest.raises(builder.BuilderUnavailable, match="captured"):
            asyncio.run(builder.run_builder("local review", "openai/fixture", provider))
        child = children.pop()
        assert child["HTTP_PROXY"] == "http://proxy.invalid"
        assert child["NO_PROXY"].split(",") == ["prior.example"] + ([excluded] if excluded else []), base
        if excluded:
            assert child["no_proxy"] == child["NO_PROXY"]
        assert builder.os.getenv("NO_PROXY") == "prior.example" and "no_proxy" not in builder.os.environ


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TCODE_WORKDIR", str(tmp_path))
    monkeypatch.setenv("TCODE_AUTO_MEMORY_ENABLED", "0")
    monkeypatch.setenv("TCODE_SWARM_PEER_SYNC", "1")
    monkeypatch.setenv("TCODE_USE_SWARMS", "1")
    monkeypatch.setattr(ServerState, "_workdir", str(tmp_path))
    for field in ("agents", "providers", "sessions", "_running", "turn_tasks", "session_locks"):
        monkeypatch.setattr(ServerState, field, {})
    monkeypatch.setattr(SessionManager, "_sessions", {})
    monkeypatch.setattr(SessionManager, "_loaded", False)
    monkeypatch.setattr(SessionManager, "_lock", None)
    monkeypatch.setattr(WorkerRegistry, "_workers", {})
    monkeypatch.setattr(WorkerRegistry, "_lock", None)
    provider = SimpleNamespace(name="openai", _model="fixture", _base_url="http://localhost.invalid", _api_key="test")
    monkeypatch.setattr("tcode_agent.tools.builtin.task.clone_provider", lambda _: provider)
    task = TaskTool()
    parent = asyncio.run(SessionManager.create(agent_name="build", workdir=str(tmp_path)))

    def context(mode="supervisor", **options):
        return ToolContext(session_id=parent.id, message_id=str(uuid4()), call_id=str(uuid4()),
                           agent="build", abort=asyncio.Event(), extra={
                               "workdir": str(tmp_path), "provider": provider, "scheduler_mode": mode,
                               "external_swarm_rounds": 1, "external_swarm_max_retries": 0,
                               "use_swarms": False, **options,
                           })

    return SimpleNamespace(task=task, context=context, parent=parent, provider=provider, root=str(tmp_path))


def request(**options):
    return dict({"description": "核对编号", "prompt": "检查编号", "subagent_type": "general",
                 "allowed_tools": ["read"]}, **options)


@pytest.mark.parametrize("apply", [TaskTool()._apply_allowed_tools_to_agent, _apply_allowed_tools_to_worker_agent])
def test_role_denials_and_approvals_survive_task_scope(env, apply):
    info = AgentInfo("role", permission={"*": "allow", "task": "deny", "exec": "ask",
                     "write": {"*": "deny", "out/*": "ask"}, "mcp_private_*": "deny"})
    scoped = apply(info, ["task", "exec", "write", "mcp_*"])
    agent = Agent(scoped, env.provider, env.parent.id, env.root)
    assert agent._resolve_permission_action("task") == "deny"
    assert agent._resolve_permission_action("exec") == "ask"
    assert agent._resolve_permission_action("write", ["out/file"]) == "ask"
    assert agent._resolve_permission_action("write", ["other"]) == "deny"
    assert agent._resolve_permission_action("mcp_private_tool") == "deny"
    assert agent._resolve_permission_action("mcp_public_tool") == "allow"
    assert not agent._is_tool_enabled_for_agent("read")
    assert "read" not in {tool.id for tool in ToolRegistry.all(scoped, discoverable=True)}
    assert info.permission == scoped.permission and not info.tool_scopes
    assert apply(scoped, "all") is scoped
    agent._always_allowed_tools = {"task"}
    assert not asyncio.run(agent._ask_permission_from_context("task", []))
