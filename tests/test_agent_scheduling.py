"""Offline tests for real task dispatch, worker ownership and native session reuse."""

import asyncio
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from tcode_agent.agent.agent import Agent
from tcode_agent.agent.agents import BuiltinAgents
from tcode_agent.guard.final_answer_guard import check_hallucinated_tool_refs
from tcode_agent.server import _shared
from tcode_agent.server.chat_setup import _record_agent_mode_switch
from tcode_agent.server.state import ServerState
from tcode_agent.session.manager import SessionManager
from tcode_agent.swarm import builder
from tcode_agent.swarm.observability import SwarmTraceStore
from tcode_agent.team.coordinator import _apply_allowed_tools_to_worker_agent
from tcode_agent.team.fixed_workers import FixedWorkerSpec, ensure_fixed_worker
from tcode_agent.team.registry import WorkerRegistry
from tcode_agent.tools.base import ToolContext
from tcode_agent.tools.builtin.task import TaskTool
from tcode_agent.tools.registry import ToolRegistry
from tcode_agent.types import AgentInfo, Message, ToolCall, ToolState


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


def outcome(status="completed", text="编号正确", calls=()):
    return dict(outcome_status=status, content=text, context={}, tool_trace=list(calls),
                tools_used=[entry["tool_name"] for entry in calls])


def warning(metadata):
    call = ToolCall("task", "outer", {}, state=ToolState.COMPLETED, metadata=metadata)
    return check_hallucinated_tool_refs("我本轮已调用 read 工具读取文件。",
                                        [Message("tool", "task", tool_calls=[call])], {"read"})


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


def test_permission_aliases_match_discovery_without_expanding_task_scope(env):
    role = AgentInfo("general", permission={"*": "allow", "edit": "deny", "todowrite": "deny"})
    scoped = BuiltinAgents.apply_allowed_tools(role, ["write", "todo_write"])
    agent = Agent(scoped, env.provider, env.parent.id, env.root)
    for tool in ("write", "todo_write"):
        assert agent._resolve_permission_action(tool) == "deny"
        assert not agent._is_tool_enabled_for_agent(tool)
        assert tool not in {item.id for item in ToolRegistry.all(scoped, discoverable=True)}
    agent.agent_info = BuiltinAgents.apply_allowed_tools(AgentInfo("general"), ["edit"])
    assert agent._resolve_permission_action("write") == "deny"
    assert agent._resolve_permission_action("edit") == "allow"
    agent.agent_info = _apply_allowed_tools_to_worker_agent(role, [])
    assert agent._resolve_permission_action("read") == "deny"
    assert not ToolRegistry.all(agent.agent_info, discoverable=True)


def test_manager_and_browser_roles_do_not_gain_direct_mutations(env):
    from tcode_agent.tools import ensure_team_tools_registered
    ensure_team_tools_registered()
    manager = BuiltinAgents.get("manager")
    manager_tools = {t.id for t in ToolRegistry.all(manager, execution_profile="standard")}
    assert {"create_worker", "assign_task"} <= manager_tools
    assert not {"task", "exec", "write", "edit", "execute_code", "process"} & manager_tools
    browser = BuiltinAgents.apply_allowed_tools(BuiltinAgents.get("browser"), ["write", "browser"])
    agent = Agent(browser, env.provider, "browser", env.root)
    assert agent._resolve_permission_action("write") == "deny"
    assert agent._resolve_permission_action("browser") == "allow"
    agent.agent_info = BuiltinAgents.apply_allowed_tools(BuiltinAgents.get("general"), ["read"])
    assert agent._resolve_permission_action("mcp_server_read") == "deny"
    agent._plan_mode = True
    assert agent._resolve_permission_action("grep") == "deny"


def test_team_switch_detaches_workers_and_preserves_every_history(env, monkeypatch):
    delete = AsyncMock(side_effect=AssertionError("mode changes cannot delete sessions"))
    monkeypatch.setattr(SessionManager, "delete", delete)

    async def run():
        spec = FixedWorkerSpec("writer", "作者", "general", env.parent.id, env.root, "demo")
        others = []
        for meta in ({"supervisor_task": True}, {"delegation_scope": {"goal": "swarm"}},
                     {"side_question": True}, {"scheduled_task_session": True}):
            child = await SessionManager.create(parent_id=env.parent.id, title=spec.title, agent_name="general",
                                                workdir=env.root, metadata=meta)
            others.append(child.id)
        # Simulate stale rows left by a previous version. Never cancel the
        # ordinary delegations or hide their histories even if they match.
        for index, sid in enumerate(others):
            await WorkerRegistry.create_worker(env.parent.id, f"stale_{index}", "old", sid)
        cancelled = Mock(return_value=True)
        monkeypatch.setattr("tcode_agent.team.coordinator.cancel_worker_task", cancelled)
        assert await ensure_fixed_worker(spec)
        await SessionManager.update(spec.session_id, messages=[Message("assistant", "已完成的历史")])
        await _record_agent_mode_switch(env.parent.id, from_agent="manager", to_agent="build")
        cancelled.assert_called_once_with(spec.session_id)
        assert not WorkerRegistry.list_for_team(env.parent.id)
        assert not await WorkerRegistry.reconcile_team_sessions(env.parent.id)
        assert (await SessionManager.get(spec.session_id)).metadata["team_worker_detached"]
        for child_id in others:
            child = await SessionManager.get(child_id)
            assert child and not child.metadata.get("team_worker_detached")
        assert (await _shared._cleanup_fixed_team_state(env.parent.id))["deleted_child_sessions"] == []
        assert await ensure_fixed_worker(spec)
        restored = await SessionManager.get(spec.session_id)
        assert not restored.metadata.get("team_worker_detached")
        assert restored.messages[0].content == "已完成的历史"
        assert len(await SessionManager.list(parent_id=env.parent.id)) == 5
        delete.assert_not_awaited()
    asyncio.run(run())


def test_fixed_worker_refuses_foreign_slot(env):
    async def run():
        spec = FixedWorkerSpec("writer", "作者", "general", env.parent.id, env.root, "demo")
        await SessionManager.create(session_id=spec.session_id, parent_id="other", agent_name="general", workdir=env.root)
        with pytest.raises(ValueError):
            await ensure_fixed_worker(spec)
        assert (await SessionManager.get(spec.session_id)).parent_id == "other"
    asyncio.run(run())


@pytest.mark.parametrize("mode", ["swarm", "auto_swarm_builder"])
@pytest.mark.parametrize("external", [True, False])
def test_all_failed_never_completes_or_replays_as_an_unscoped_router(env, monkeypatch, mode, external):
    run = AsyncMock(side_effect=RuntimeError("fixture failure"))
    monkeypatch.setattr(env.task, "_run_subagent", run)
    ctx = env.context(mode, use_swarms=external, external_swarm_rounds=3, external_swarm_max_retries=2)
    result = asyncio.run(env.task.execute(request(), ctx))
    meta = result.metadata
    assert result.error and meta["status"] == meta["result_status"] == "failed"
    assert meta["participant_count"] == 1 and meta["successful_count"] == 0
    assert meta["failed_count"] == 1 and meta["failed_subagents"] == ["general"]
    assert meta["recovery_required"] and meta["contract"]["allowed_tools"] == ["read"]
    assert run.await_count == (3 if external else 1)
    if external:
        traces = SwarmTraceStore.list_runs(session_id=env.parent.id, workdir=env.root)
        assert traces[0]["status"] == "failed"
    if mode == "auto_swarm_builder":
        assert meta["effective_scheduler_mode"] == "swarm" and "工具权限" in meta["fallback_reason"]


@pytest.mark.parametrize("external", [True, False])
@pytest.mark.parametrize("status,expected", [("failed","partial"), ("blocked","partial"),
                                             ("cancelled","partial"), ("awaiting_input","awaiting_input")])
def test_non_success_is_not_overwritten_in_later_rounds(env, monkeypatch, external, status, expected):
    async def member(**kw):
        return outcome(status if kw["session"].agent_name == "general" else "completed")
    monkeypatch.setattr(env.task, "_run_subagent", member)
    result = asyncio.run(env.task.execute(request(subagent_type="general,explore"), env.context("swarm", use_swarms=external)))
    assert result.metadata["status"] == expected
    assert result.metadata["successful_count"] == 1
    assert result.metadata["participant_count"] == 2
    assert result.metadata["tasks"][0]["status"] == status


@pytest.mark.parametrize("external", [True, False])
@pytest.mark.parametrize("communicate", [True, False])
def test_peer_only_evidence_and_disabled_rounds(env, monkeypatch, external, communicate):
    turns = []
    async def run(**kw):
        phase = ("peer" if "Peer outputs from other agents:" in kw["prompt"] else
                 "inbox" if "strict routed inbox" in kw["prompt"] else "first")
        turns.append(phase)
        trace = [] if phase == "first" else [dict(call_id=phase, tool_name="read", state="completed")]
        return outcome(calls=trace)
    monkeypatch.setattr(env.task, "_run_subagent", run)
    result = asyncio.run(env.task.execute(
        request(subagent_type="general,explore", swarm_peer_communication=communicate,
                swarm_communication_rounds=int(communicate)), env.context("swarm", use_swarms=external)))
    assert turns.count("first") == 2
    assert len(turns) == (6 if communicate else 2)
    assert len(result.metadata["tool_trace"]) == (4 if communicate else 0)
    assert bool(warning(result.metadata)) is not communicate


@pytest.mark.parametrize("mode,external", [("supervisor", False), ("chain", False), ("swarm", False),
                                           ("swarm", True), ("auto_swarm_builder", True)])
def test_old_read_not_credited_to_current_turn_and_write_denied(env, monkeypatch, mode, external):
    seen = []
    async def stream(agent, prompt):
        seen.append((agent.session_id, agent._resolve_permission_action("read"), agent._resolve_permission_action("write")))
        agent.messages.append(Message("user", prompt, id=str(uuid4())))
        answer = Message("assistant", "本轮没有使用读取工具", id=str(uuid4()))
        agent.messages.append(answer)
        agent._last_outcome_status = "completed"
        yield answer

    monkeypatch.setattr(Agent, "run_stream", stream)
    async def run():
        ctx = env.context(mode, use_swarms=external)
        params = request()
        first = await env.task.execute(params, ctx)
        child_id = first.metadata["task_id"] if mode == "supervisor" else first.metadata["tasks"][0]["session_id"]
        old = ToolCall("read", "old", {}, state=ToolState.COMPLETED, output="old data")
        await SessionManager.update(child_id, messages=[Message("assistant", "历史", id="old", tool_calls=[old])])
        if mode == "supervisor":
            params["task_id"] = child_id
        second = await env.task.execute(params, env.context(mode, use_swarms=external))
        assert not second.metadata["tool_trace"] and warning(second.metadata)
        assert seen == [(child_id, "allow", "deny")] * 2
    asyncio.run(run())


@pytest.mark.parametrize("payload", [
    None, "", " null ", "[]", '{"output": null}', [], {}, {"output": None}, [{"role": "User", "content": "请汇总"}],
    {"status": "failed", "content": "失败说明"},
])
def test_auto_builder_empty_output_falls_back_without_counting_roster(env, monkeypatch, payload):
    run = AsyncMock(return_value=outcome())
    monkeypatch.setattr(env.task, "_run_subagent", run)
    monkeypatch.setattr(env.task, "_run_auto_swarm_builder", AsyncMock(return_value={
        "agents": ["未运行 A", "未运行 B"], "output": payload,
    }))
    res = asyncio.run(env.task.execute(request(allowed_tools="all"), env.context("auto_swarm_builder")))
    assert res.metadata["effective_scheduler_mode"] == "swarm"
    assert "有效" in res.metadata["fallback_reason"]
    assert res.metadata["participant_count"] == 1 and run.await_count == 1


def test_auto_builder_partial_success_counts_actual_members(env, monkeypatch):
    monkeypatch.setattr(env.task, "_run_auto_swarm_builder", AsyncMock(return_value={
        "agents": ["甲", "乙"], "failed_subagents": ["乙"], "output": [{"role": "甲", "content": "产出"}],
    }))
    res = asyncio.run(env.task.execute(request(allowed_tools="all"), env.context("auto_swarm_builder")))
    assert res.metadata["status"] == "partial"
    assert res.metadata["participant_count"] == 2
    assert res.metadata["successful_count"] == res.metadata["failed_count"] == 1
    assert res.metadata["failed_subagents"] == ["乙"]


def test_builder_separates_provider_config_and_uses_selected_model(env, monkeypatch):
    monkeypatch.setenv("SWARMS_MODEL", "anthropic/stale")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://stale.invalid")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "unrelated")
    code = """
import json,os,sys
req = json.load(sys.stdin)
assert not os.environ.get("OPENAI_BASE_URL") and not os.environ.get("ANTHROPIC_API_KEY")
assert req["api_key"] not in str(sys.argv)
print(json.dumps({"result": {"model": req["model"], "base": req["base_url"], "key":req["api_key"]}}))
"""
    monkeypatch.setattr(builder, "_command", lambda: [sys.executable, "-I", "-c", code])

    async def run():
        a = SimpleNamespace(name="openai", _model="org/model", _api_key="fixture-a", _base_url="https://a.invalid")
        b = SimpleNamespace(name="anthropic", _model="claude-test", _api_key="fixture-b")
        return await asyncio.gather(*(builder.run_builder("任务", env.task._resolve_swarms_model_name(p), p)
                                      for p in (a, b)))
    assert asyncio.run(run()) == [
        {"base": "https://a.invalid", "model": "openai/org/model", "key": "fixture-a"},
        {"base": "", "model": "anthropic/claude-test", "key": "fixture-b"},
    ]
    assert os.environ["OPENAI_BASE_URL"] == "https://stale.invalid"


@pytest.mark.parametrize("cause", ["abort", "cancel", "timeout"])
def test_builder_stops_its_process_without_replaying_work(env, monkeypatch, cause):
    started = Path(env.root) / "started"
    code = f"""
from pathlib import Path
import time,os
Path({str(started)!r}).write_text(str(os.getpid()))
time.sleep(30)
"""
    monkeypatch.setattr(builder, "_command", lambda: [sys.executable, "-I", "-c", code])
    monkeypatch.setattr("tcode_agent.swarm.capabilities.auto_swarm_builder_availability",
                        lambda: {"available": True})
    mock = AsyncMock(return_value=outcome())
    monkeypatch.setattr(env.task, "_run_subagent", mock)

    async def run():
        ctx = env.context("auto_swarm_builder", use_swarms=True)
        if cause == "timeout":
            with pytest.raises(builder.BuilderUnavailable, match="超时"):
                await builder.run_builder("任务", "openai/test", env.provider, timeout=1)
        else:
            task = asyncio.create_task(env.task.execute(request(allowed_tools="all"), ctx))
            for _ in range(300):
                if started.exists() and started.read_text():
                    break
                await asyncio.sleep(.01)
            assert started.exists() and not task.done()
            if cause == "abort":
                ctx.abort.set()
            else:
                task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=5)
        assert mock.await_count == 0
        if os.name == "posix":
            with pytest.raises(ProcessLookupError):
                os.kill(int(started.read_text()), 0)
    asyncio.run(run())


@pytest.mark.parametrize("options", [{"swarm_peer_communication": False}, {"swarm_communication_rounds": 0}])
def test_external_communication_off_skips_default_extra_rounds(env, monkeypatch, options):
    run = AsyncMock(return_value=outcome())
    monkeypatch.setattr(env.task, "_run_subagent", run)
    ctx = env.context("swarm", use_swarms=True, external_swarm_rounds=3)
    res = asyncio.run(env.task.execute(request(subagent_type="general,explore", **options), ctx))
    assert run.await_count == 2 and res.metadata["communication_rounds"] == 0
    assert ctx.extra["external_swarm_rounds"] == 3


@pytest.mark.parametrize("mode", ["chain", "swarm"])
def test_similarly_named_children_are_not_overwritten(env, monkeypatch, mode):
    monkeypatch.setattr(env.task, "_run_subagent", AsyncMock(return_value=outcome()))

    async def execute(mode, **args):
        result = await env.task.execute(request(**args), env.context(mode))
        assert not result.error
        return result.metadata["tasks"][0]["session_id"]

    async def run():
        ids = set()
        for meta in ({"side_question": True}, {"scheduled_task_session": True}, {"supervisor_task": True},
                     {"team_worker_registration": {"name": "general"}}, {"contract": {"allowed_tools": "all"}}):
            child = await SessionManager.create(parent_id=env.parent.id, agent_name="general", workdir=env.root,
                                                title="核对编号", metadata=meta)
            ids.add(child.id)
        first = await execute(mode)
        assert first not in ids
        assert await execute(mode) == first
        assert await execute(mode, prompt="检查另一份文件") != first
        assert await execute(mode, allowed_tools=["write"]) != first
        assert await execute("swarm" if mode == "chain" else "chain") != first
        ServerState.set_running(first, True)
        assert await execute(mode) != first
        assert all(not SessionManager._sessions[sid].metadata.get("delegation_identity") for sid in ids)
    asyncio.run(run())


@pytest.mark.parametrize("wait", [False, True])
def test_invalid_supervisor_resume_never_starts_new_work(env, monkeypatch, wait):
    worker = AsyncMock(return_value=outcome())
    monkeypatch.setattr(env.task, "_run_subagent", worker)

    async def run():
        ids = ["missing"]
        for parent, meta in (("foreign", {"supervisor_task": True}), (env.parent.id, {"side_question": True}),
                             (env.parent.id, {"scheduled_task_session": True}), (env.parent.id, {}),
                             (env.parent.id, {"supervisor_task": True})):
            s = await SessionManager.create(parent_id=parent, agent_name="general", metadata=meta, workdir=env.root)
            ids.append(s.id)
        ServerState.set_running(ids[-1], True)
        before = set(SessionManager._sessions)
        for sid in ids:
            result = await env.task.execute(request(task_id=sid, wait=wait), env.context())
            assert result.error and "task_id" in result.error
            assert result.metadata["execution_skipped"] and not result.metadata["retryable"]
            assert not result.metadata.get("accepted_async")
        assert set(SessionManager._sessions) == before
        worker.assert_not_awaited()
    asyncio.run(run())


@pytest.mark.parametrize("allowed,expected", [(None, ["read"]), ("all", ["read"]), (["*"], ["read"]),
                                             (["read", "write"], ["read"]), (["write"], []), ([], [])])
def test_resume_only_narrows_child_permissions(env, monkeypatch, allowed, expected):
    worker = AsyncMock(return_value=outcome())
    monkeypatch.setattr(env.task, "_run_subagent", worker)

    async def run():
        first = await env.task.execute(request(), env.context(request_denied_tools=["exec"]))
        sid = first.metadata["task_id"]
        second = await env.task.execute(request(task_id=sid, allowed_tools=allowed),
                                        env.context(request_denied_tools=["browser"]))
        assert second.metadata["session_id"] == sid
        assert second.metadata["contract"]["allowed_tools"] == expected
        assert worker.await_args.kwargs["contract"]["allowed_tools"] == expected
        child = await SessionManager.get(sid)
        assert child.metadata["contract"]["allowed_tools"] == expected
        assert child.metadata["request_denied_tools"] == ["browser", "exec"]
    asyncio.run(run())


@pytest.mark.parametrize("mode,external", [("chain", False), ("swarm", False), ("swarm", True)])
@pytest.mark.parametrize("failed", [True, False])
def test_failure_blocks_dependent_work(env, monkeypatch, mode, external, failed):
    first = RuntimeError("test") if failed else outcome("failed", "前序没有完成")
    worker = AsyncMock(side_effect=[first, outcome()])
    monkeypatch.setattr(env.task, "_run_subagent", worker)
    result = asyncio.run(env.task.execute(request(subagent_type="general,explore"),
                         env.context(mode, swarm_topology="sequential", use_swarms=external)))
    assert result.error and result.metadata["status"] == "failed"
    assert result.metadata["failed_subagents"] == ["general"]
    assert result.metadata["skipped_subagents"] == ["explore"]
    assert "not_started: explore" in result.output and "Do not call task_wait" in result.output
    assert result.metadata["participant_count"] == worker.await_count == 1
    children = asyncio.run(SessionManager.list(parent_id=env.parent.id))
    assert [child.agent_name for child in children] == ["general"]


@pytest.mark.parametrize("topology", ["voting", "rearrange"])
@pytest.mark.parametrize("external", [True, False])
def test_followup_topology_failures_preserved(env, monkeypatch, topology, external):
    worker = AsyncMock(side_effect=[outcome(), outcome(), outcome("failed", "复核失败")])
    monkeypatch.setattr(env.task, "_run_subagent", worker)
    result = asyncio.run(env.task.execute(
        request(subagent_type="general,explore", swarm_peer_communication=False),
        env.context("swarm", use_swarms=external, swarm_topology=topology)))
    assert result.metadata["status"] == "partial"
    assert result.metadata["failed_count"] == 1 and worker.await_count == 3
    if external:
        assert SwarmTraceStore.list_runs(session_id=env.parent.id, workdir=env.root)[0]["status"] == "partial"


@pytest.mark.parametrize("state,metadata", [("skipped", {}), ("pending", {}), ("error", {"permission_denied": True}),
                                           ("completed", {"execution_skipped": True}), ("completed", {"synthetic": True})])
def test_skipped_delegated_calls_are_not_read_evidence(state, metadata):
    trace = [{"tool_name": "read", "state": state, "metadata": metadata}]
    assert warning({"tools_used": ["read"], "tool_trace": trace})
    assert not warning({"tool_trace": trace + [{"tool_name": "read", "state": "completed"}]})


@pytest.mark.parametrize("mode", ["supervisor", "chain", "swarm", "auto_swarm_builder"])
def test_shortcut_issues_tickets_only_for_supervisor(env, monkeypatch, mode):
    from tcode_agent.harness.browser_shortcut import BrowserShortcut
    monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1")
    monkeypatch.setenv("TCODE_DESKTOP_NATIVE_READY", "1")
    monkeypatch.setenv("TCODE_DESKTOP_BROWSER_READY", "1")
    user = Message("user", "打开 https://example.com/，点击链接“More information”，返回标题。", id="user")
    agent = Agent(BuiltinAgents.BUILD, env.provider, env.parent.id, env.root)
    agent.messages = [user]
    agent.set_scheduler_mode(mode)
    shortcut = BrowserShortcut.create(agent, user)
    assert shortcut
    answer, calls, _ = asyncio.run(shortcut.propose([SimpleNamespace(name="task", provider_id="tcode.builtin")]))
    if mode == "supervisor":
        assert calls[0]["function"]["name"] == "task" and shortcut.pending
    else:
        assert not calls and not shortcut.pending and "仅支持监督式" in answer and shortcut.incomplete


def test_first_turn_collaboration_tools_survive_schema_budget(env, monkeypatch):
    from tcode_agent.tools import ensure_team_tools_registered
    ensure_team_tools_registered()
    async def unchanged(self, definition):
        return definition
    monkeypatch.setattr(Agent, "_apply_plugin_tool_definition_hook", unchanged)
    monkeypatch.setattr("tcode_agent.agent.agent.get_agent_specific_mcp_manager",
                        AsyncMock(return_value=SimpleNamespace(setup_agent_mcp_tools=AsyncMock(return_value=[]))))
    async def definitions(name):
        a = Agent.create(name=name, provider=env.provider, session_id=env.parent.id, workdir=env.root)
        a.set_scheduler_mode("swarm")
        a.set_execution_profile("standard")
        for method in ("_ensure_skill_catalog_loaded", "_maybe_preload_default_skills", "_recommend_skills_without_blocking"):
            monkeypatch.setattr(a, method, AsyncMock())
        a.messages = [Message("user", "请让团队分工，修改 README.md 并运行单元测试。", id="user")]
        return {d.name for d in await a._get_tool_definitions()}
    assert "task" in asyncio.run(definitions("build"))
    assert "task" not in asyncio.run(definitions("plan"))
    manager = asyncio.run(definitions("manager"))
    assert {"create_worker", "assign_task"} <= manager
    assert not {"task", "exec", "edit", "write"} & manager


def test_native_plan_cache_switch_and_goal_settings_do_not_replace_chat(env, monkeypatch):
    from tcode_agent.server.native_execution import open_native_agent
    from tcode_agent.runtime.agent_backend import NormalizedMessage, NormalizedRunInput, RunContext
    from tcode_agent.plugins.manager import PluginManager
    import importlib
    monkeypatch.setattr("tcode_agent.server.state.create_provider", lambda **kw: env.provider)
    monkeypatch.setattr("tcode_agent.server.state.trigger_plugin_event_background", Mock())
    monkeypatch.setattr(PluginManager, "get_global", AsyncMock())
    monkeypatch.setattr(importlib.import_module("tcode_agent.server.app"), "_initialize_chat_turn_runtime", AsyncMock())
    owner = {k: getattr(env.parent, k) for k in ("tenant_id", "user_id", "workspace_id")}

    async def open_agent(name, run_id, options=None):
        request_data = NormalizedRunInput(thread_id=env.parent.id, run_id=run_id, agent_id=name, model_id="",
            forwarded_props={"tcode": options or {}}, messages=[NormalizedMessage(id=run_id, role="user", content="检查")])
        ctx = RunContext(**owner, workdir=env.root, session_id=env.parent.id, run_id=run_id, request_id=run_id,
                         agent_id=name, runtime_id="tcode-native")
        return (await open_native_agent(request_data, ctx))[0]

    async def run():
        await SessionManager.update(env.parent.id, messages=[Message("user", "历史记录", id="old")],
                                    metadata={"scheduler_mode": "chain", "reasoning_effort": "low"})
        await _record_agent_mode_switch(env.parent.id, from_agent="build", to_agent="plan")
        plan = await open_agent("plan", "plan-turn")
        assert plan._plan_mode and not plan._is_tool_enabled_for_agent("task")
        await _record_agent_mode_switch(env.parent.id, from_agent="plan", to_agent="build")
        build = await open_agent("build", "build-turn")
        assert build is not plan and not build._plan_mode and build._is_tool_enabled_for_agent("task")
        assert build._is_tool_enabled_for_agent("write") and build.messages[0].id == "old"
        assert (build._scheduler_mode, build._reasoning_effort) == ("chain", "low")
        env.parent.metadata["goal_mode"] = {"run_ids": ["goal-turn"]}
        goal = await open_agent("build", "goal-turn", {"schedulerMode": "supervisor", "reasoningEffort": "high"})
        assert (goal._scheduler_mode, goal._reasoning_effort) == ("supervisor", "high")
        saved = await SessionManager.get(env.parent.id)
        assert saved.metadata["scheduler_mode"] == "chain" and saved.metadata["reasoning_effort"] == "low"
    asyncio.run(run())


@pytest.mark.parametrize("background", [False, True])
def test_concurrent_resume_is_rejected_before_contract_changes(env, monkeypatch, background):
    entered, release = asyncio.Event(), asyncio.Event()

    async def run():
        async def busy(**kwargs):
            if kwargs["is_resume"]:
                entered.set()
                await release.wait()
            return outcome()

        worker = AsyncMock(side_effect=busy)
        monkeypatch.setattr(env.task, "_run_subagent", worker)
        first = await env.task.execute(request(), env.context())
        sid = first.metadata["task_id"]
        resumed = asyncio.create_task(env.task.execute(request(task_id=sid), env.context()))
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            other = await env.task.execute(request(task_id=sid, wait=not background, allowed_tools=[]), env.context())
            assert other.error and other.metadata["execution_skipped"]
            assert worker.await_count == 2
            assert (await SessionManager.get(sid)).metadata["contract"]["allowed_tools"] == ["read"]
        finally:
            release.set()
            await resumed
        assert not ServerState.get_session_lock(sid).locked()

    asyncio.run(run())


def test_scoped_policy_is_additive_for_workspace_and_worker_handoff(env):
    root = Path(env.root)
    (root / "tcode.json").write_text(json.dumps({"agent": {"general": {
        "permission": {"task": "allow", "read": "ask", "exec": "deny", "plan_exit": "deny"},
    }}}))
    (root / "mcp_agent_config.json").write_text(json.dumps({"agents": {"general": {
        "permission": {"*": "allow", "write": "deny"},
    }}}))
    base = BuiltinAgents.get("general")
    info = BuiltinAgents.with_delegation_rules(base, env.root, {
        "contract": {"allowed_tools": ["read", "task", "exec", "write", "edit", "plan_exit"]},
        "handoff": {"contract": {"allowed_tools": ["read", "task", "exec", "write", "glob", "plan_exit"]}},
    })
    agent = Agent(info, env.provider, env.parent.id, env.root)
    assert agent._resolve_permission_action("read") == "ask"
    forbidden = {"task", "write", "exec", "edit", "glob"}
    for name in forbidden:
        assert agent._resolve_permission_action(name) == "deny"
        assert not agent._is_tool_enabled_for_agent(name)
    assert not forbidden & {t.id for t in ToolRegistry.all(info, discoverable=True)}
    agent._plan_mode = True
    assert agent._resolve_permission_action("plan_exit") == "deny"
    assert agent._resolve_permission_action("read") == "ask"
    assert not base.tool_scopes and not base.permission_layers


def test_repeated_provider_call_id_with_new_receipt_is_current_evidence(env, monkeypatch):
    async def stream(agent, prompt):
        agent.messages.append(Message("user", prompt, id=str(uuid4())))
        receipt = ToolCall("read", "fixed-call", {}, state=ToolState.COMPLETED, output="new")
        agent.messages.append(Message("tool", "new", id=str(uuid4()), tool_calls=[receipt]))
        answer = Message("assistant", "已核对", id=str(uuid4()))
        agent.messages.append(answer)
        agent._last_outcome_status = "completed"
        yield answer

    monkeypatch.setattr(Agent, "run_stream", stream)

    async def run():
        first = await env.task.execute(request(), env.context())
        sid = first.metadata["task_id"]
        second = await env.task.execute(request(task_id=sid), env.context())
        assert not warning(second.metadata)
        assert [row["call_id"] for row in second.metadata["tool_trace"]] == ["fixed-call"]
    asyncio.run(run())


def test_switch_failure_or_invalid_agent_preserves_active_worker(env, monkeypatch):
    from fastapi import HTTPException
    from tcode_agent.server import subagents_api
    from tcode_agent.server.schemas import BootstrapSessionRequest

    async def run():
        spec = FixedWorkerSpec("writer", "作者", "general", env.parent.id, env.root, "demo")
        await SessionManager.update(env.parent.id, agent_name="manager")
        assert await ensure_fixed_worker(spec)
        monkeypatch.setattr(subagents_api, "_workspace_context_from_request", lambda *a, **kw: env.parent)
        monkeypatch.setattr(subagents_api, "wait_for_plugin_warmup", AsyncMock())
        for sid, target, status in [(env.parent.id, "missing", 400), (env.parent.id, "explore", 400),
                                    (spec.session_id, "build", 409)]:
            with pytest.raises(HTTPException) as exc:
                await subagents_api.bootstrap_session(BootstrapSessionRequest(agent_name=target, session_id=sid), None)
            assert exc.value.status_code == status

        monkeypatch.setattr(SessionManager, "mutate", AsyncMock(side_effect=OSError("storage failed")))
        with pytest.raises(OSError):
            await _record_agent_mode_switch(env.parent.id, from_agent="manager", to_agent="build")
        assert (await SessionManager.get(env.parent.id)).agent_name == "manager"
        assert WorkerRegistry.get(spec.session_id)
        assert not (await SessionManager.get(spec.session_id)).metadata.get("team_worker_detached")
    asyncio.run(run())


def test_public_missing_evidence_note_does_not_expose_internal_fields():
    from tcode_agent.server.session_presenter import _public_frontend_message_metadata as public
    note = warning({"tool_trace": []})
    message = Message("assistant", "核对完成", metadata={"unverified_tool_use": note, "private": "ignored"})
    assert public(message) == {"unverified_tool_use": note}
    message.metadata["unverified_tool_use"] = note.replace("read", "internal_tool、read")
    assert public(message) == {"unverified_tool_use": note}
    message.metadata["unverified_tool_use"] = "internal error details"
    assert not public(message)


@pytest.mark.parametrize("route", ["", "task"])
def test_goal_filters_regular_delegation_without_removing_host_browser_route(env, monkeypatch, route):
    from tcode_agent.harness.turn import preparation
    from tcode_agent.tools.builtin.goal_checkpoint import goal_checkpoint_active
    tools = [SimpleNamespace(name=name, provider_id="tcode.builtin") for name in (
        "task", "create_worker", "assign_task", "goal_checkpoint", "read",
    )]
    turn = SimpleNamespace(engine=SimpleNamespace(), repair=SimpleNamespace(source_followup=False, attempts=0),
                           progress=SimpleNamespace(), preparing_local=False)
    step = SimpleNamespace(tools=tools, browser_route=route)
    monkeypatch.setattr(preparation, "_load_catalog", AsyncMock())
    monkeypatch.setattr(preparation.sources, "route", lambda t, s: setattr(s, "initially_offered", s.tools))
    monkeypatch.setattr(preparation.recovery, "restrict_catalog", Mock())
    monkeypatch.setattr(preparation.sources, "offer_lookup", Mock())
    token = goal_checkpoint_active.set(True)
    try:
        asyncio.run(preparation.prepare_tools(turn, step, []))
    finally:
        goal_checkpoint_active.reset(token)
    assert step.initially_offered == tools
    assert [t.name for t in step.tools] == ([t.name for t in tools] if route else ["goal_checkpoint", "read"])


@pytest.mark.parametrize("external", [True, False])
def test_ephemeral_peer_review_finishes_before_cleanup_and_trace_commit(env, monkeypatch, external):
    seen = []

    async def member(session, prompt, **kw):
        assert await SessionManager.get(session.id)
        seen.append(session.id)
        if "Peer outputs from other agents:" in prompt:
            return outcome("failed", "没有得到复核结果", [{"tool_name": "read", "call_id": "review", "state": "completed"}])
        return outcome()

    monkeypatch.setattr(env.task, "_run_subagent", member)

    async def run():
        other = await SessionManager.create(parent_id=env.parent.id, workdir=env.root,
                                            agent_name="general", metadata={"side_question": True})
        result = await env.task.execute(
            request(subagent_type="general,explore", swarm_peer_communication=True, swarm_communication_rounds=1),
            env.context("swarm", task_child_policy="ephemeral", use_swarms=external),
        )
        assert result.error and result.metadata["status"] == "failed"
        assert result.metadata["participant_count"] == result.metadata["failed_count"] == 2
        assert result.metadata["peer_review_run"] and not warning(result.metadata)
        assert len(seen) == 6 and len(set(seen)) == 2
        assert [s.id for s in await SessionManager.list(parent_id=env.parent.id)] == [other.id]
        if external:
            record, = SwarmTraceStore.list_runs(session_id=env.parent.id, workdir=env.root)
            assert record["status"] == "failed"
    asyncio.run(run())


def test_last_delegation_in_summary_preserves_new_turn_acceptance_and_retries(env):
    from tcode_agent.server.session_presenter import _last_delegation_status

    def task(status):
        call = ToolCall("task", str(uuid4()), {}, state=ToolState.COMPLETED,
                        metadata={"result_status": status, "status": "completed"})
        return Message("tool", "回执", tool_calls=[call])

    messages = [Message("user", "请委派"), task("failed"), Message("assistant", "本轮委派失败", id="answer")]
    assert _last_delegation_status(env.parent, messages) == "failed"
    assert _last_delegation_status(env.parent, [*messages, Message("user", "新问题")]) is None
    for status in ("partial", "blocked", "awaiting_input", "cancelled"):
        assert _last_delegation_status(env.parent, [*messages, task(status)]) == status
    assert _last_delegation_status(env.parent, [*messages, task("waiting_for_user")]) == "awaiting_input"
    assert _last_delegation_status(env.parent, [*messages, task("completed")]) is None
    env.parent.metadata["delivery_acceptance"] = {"message_id": "answer", "state": "accepted"}
    assert _last_delegation_status(env.parent, messages) is None


@pytest.mark.parametrize("first, second", [("readonly", "full"), ("full", "readonly")])
def test_worker_names_are_local_to_their_team_and_preserve_history(env, monkeypatch, first, second):
    from tcode_agent.team.coordinator import _build_worker_agent
    from tcode_agent.team.tools.create_worker import CreateWorkerTool
    from tcode_agent.team.worker_scoper import WorkerScoper

    monkeypatch.setattr("tcode_agent.team.coordinator.create_provider", lambda **kwargs: env.provider)
    monkeypatch.setattr(_shared, "create_provider", lambda **kwargs: env.provider)
    tool = CreateWorkerTool()

    async def create(team, preset):
        ctx = env.context()
        ctx.session_id = team.id
        ctx.agent = "manager"
        result = await tool.execute({"name": "checker", "role": team.id, "permission_preset": preset}, ctx)
        assert not result.error
        return WorkerRegistry.get_by_name(team.id, "checker")

    async def run():
        other = await SessionManager.create(agent_name="manager", workdir=env.root)
        before = BuiltinAgents.get("worker_checker")
        a, b = await create(env.parent, first), await create(other, second)
        assert BuiltinAgents.get("worker_checker") is before
        assert a.session_id != b.session_id
        for worker, preset in [(a, first), (b, second)]:
            sid = worker.session_id
            await SessionManager.update(sid, messages=[Message("user", "旧请求", id="old-1"),
                                                       Message("assistant", "旧结果", id="old-2")])
            with pytest.raises(ValueError):
                await _build_worker_agent(worker, "another-team", env.root, None)
            assert [m.id for m in (await SessionManager.get(sid)).messages] == ["old-1", "old-2"]
            saved, agent = await _build_worker_agent(worker, worker.team_id, env.root, None,
                handoff={"contract": {"allowed_tools": ["write", "read", "task"]}})
            assert worker.team_id in agent.agent_info.prompt
            assert agent._resolve_permission_action("read") == "allow"
            assert agent._resolve_permission_action("task") == "deny"
            expected = "deny" if preset == "readonly" else "allow"
            assert agent._resolve_permission_action("write") == expected
            assert not any(m.id == "old-1" for m in agent.messages)
            assert [m.id for m in SessionManager.visible_messages(saved)] == ["old-1", "old-2"]
            await SessionManager.update(sid, messages=[*saved.messages, Message("user", "新请求", id="new-1")])
            worker.result_summary = "已核对"
            again, _ = await _build_worker_agent(worker, worker.team_id, env.root, None)
            assert "已核对" in again.messages[0].content
            assert [m.id for m in SessionManager.visible_messages(again)] == ["old-1", "old-2", "new-1"]
            resumed, _ = await _shared._get_or_create_subagent_runtime_agent(worker.team_id, again)
            assert resumed._resolve_permission_action("write") == expected
            again.metadata["team_worker_registration"].pop("dynamic")
            assert WorkerScoper.for_session(again).permission == WorkerScoper.get_preset(preset)
            await _shared._cleanup_fixed_team_state(worker.team_id)
            retained = await SessionManager.get(sid)
            assert [m.id for m in SessionManager.visible_messages(retained)] == ["old-1", "old-2", "new-1"]
            with pytest.raises(ValueError):
                await _build_worker_agent(worker, worker.team_id, env.root, None)
    asyncio.run(run())


def test_unknown_worker_permission_never_defaults_to_developer(env):
    from tcode_agent.team.tools.create_worker import CreateWorkerTool
    from tcode_agent.team.worker_scoper import WorkerScoper

    invalid = {"name": "reviewer", "role": "只读", "permission_preset": "typo"}
    result = asyncio.run(CreateWorkerTool().execute(invalid, env.context()))
    assert result.error and "readonly" in result.error
    assert not WorkerRegistry.list_for_team(env.parent.id)
    assert not asyncio.run(SessionManager.list(parent_id=env.parent.id))
    with pytest.raises(ValueError):
        WorkerScoper.get_preset("typo")


def test_manager_configuration_cannot_replace_role_or_workspace_limits(env, monkeypatch):
    from tcode_agent.cli import _resolve_agent_info
    from tcode_agent.config.manager import ConfigManager

    monkeypatch.setattr(ConfigManager, "get_agent",
                        lambda name: {"permission": {"read": "ask", "glob": "deny"}})
    monkeypatch.setattr(BuiltinAgents, "get_agent_mcp_config",
                        lambda *args: {"permission": {"*": "allow", "grep": "deny"}, "temperature": 0.2})
    desktop = Agent.create("manager", env.provider, env.parent.id, env.root)
    cli_info, _, _ = _resolve_agent_info("manager", env.root)
    for agent in (desktop, Agent(cli_info, env.provider, env.parent.id, env.root)):
        assert agent.agent_info.temperature == 0.2
        assert agent._resolve_permission_action("assign_task") == "allow"
        assert agent._resolve_permission_action("read") == "ask"
        for tool in ("glob", "grep", "edit", "write", "exec", "task"):
            assert agent._resolve_permission_action(tool) == "deny"
            assert not agent._is_tool_enabled_for_agent(tool)


def test_long_trace_checks_evidence_after_the_first_64_calls():
    trace = [{"tool_name": "glob", "state": "completed", "call_id": str(i)} for i in range(70)]
    trace.append({"tool_name": "read", "state": "skipped", "call_id": "denied"})
    assert warning({"tool_trace": trace})
    trace.append({"tool_name": "read", "state": "completed", "call_id": "late"})
    assert not warning({"tool_trace": trace})


def test_nested_receipts_distinguish_members_and_retry_attempts():
    from tcode_agent.subtask_handoff import build_subtask_tool_trace, merge_subtask_tool_traces

    trace = [{"tool_name": "read", "call_id": "same", "session_id": sid, "state": state, "attempt": attempt}
             for sid, state, attempt in (("a", "skipped", 1), ("b", "skipped", 1), ("b", "completed", 2))]
    call = ToolCall("task", "outer", {}, state=ToolState.COMPLETED, metadata={"tool_trace": trace})
    nested = build_subtask_tool_trace([Message("tool", "task", tool_calls=[call])])
    merged = merge_subtask_tool_traces(nested, nested)
    assert [item for item in merged if item["tool_name"] == "read"] == trace
    assert not warning({"tool_trace": merged})


@pytest.mark.parametrize("status", ["completed", "failed", "cancelled", "awaiting_input"])
def test_background_wait_surfaces_child_result_and_only_current_read(env, monkeypatch, status):
    from tcode_agent.server.session_presenter import _last_delegation_status
    from tcode_agent.tools.builtin import task as module

    monkeypatch.setattr(module, "_BACKGROUND_SUBAGENT_TASKS", {})
    trace = [{"tool_name": "read", "call_id": "new", "state": "completed", "output_preview": "private"}]
    monkeypatch.setattr(env.task, "_run_subagent", AsyncMock(return_value=outcome(status, calls=trace)))

    async def run():
        accepted = await env.task.execute(request(wait=False), env.context(turn_id="started"))
        assert accepted.metadata["status"] == "running"
        params = {"task_ids": [accepted.metadata["task_id"]], "timeout_seconds": 1}
        wait = module.TaskWaitTool()
        result = await wait.execute(params, env.context(turn_id="started"))
        assert result.metadata["all_done"] and result.metadata["status"] == status
        assert result.metadata["successful_count"] == int(status == "completed")
        assert not warning(result.metadata)
        assert "private" not in str(result.metadata["tool_trace"])
        call = ToolCall("task_wait", "check", {}, state=ToolState.COMPLETED, metadata=result.metadata)
        messages = [Message("tool", "回执", tool_calls=[call])]
        assert _last_delegation_status(env.parent, messages) == (None if status == "completed" else status)
        replay = await wait.execute(params, env.context(turn_id="next"))
        assert replay.metadata["status"] == status
        assert warning(replay.metadata)

    asyncio.run(run())


def test_nested_long_trace_keeps_late_read_without_payload():
    from tcode_agent.subtask_handoff import build_subtask_tool_trace

    trace = [{"tool_name": "glob", "state": "completed", "call_id": str(i)} for i in range(80)]
    trace.append({"tool_name": "read", "state": "completed", "call_id": "denied",
                  "metadata": {"permission_denied": True}})
    call = ToolCall("task", "outer", {}, state=ToolState.COMPLETED, metadata={"tool_trace": trace})
    messages = [Message("tool", "task", tool_calls=[call])]
    assert warning({"tool_trace": build_subtask_tool_trace(messages)})
    trace.append({"tool_name": "read", "state": "completed", "call_id": "actual", "output_preview": "private"})
    merged = build_subtask_tool_trace(messages)
    assert not warning({"tool_trace": merged})
    assert len(merged) < 50 and "private" not in str(merged)


@pytest.mark.parametrize("status", ["completed", "failed", "cancelled"])
@pytest.mark.parametrize("finish_early", [False, True])
def test_background_handle_stops_claiming_the_session_without_a_poll(env, monkeypatch, status, finish_early):
    from tcode_agent.harness.tool_executor import AgentToolExecutor
    from tcode_agent.runtime.task_runtime import TaskRuntimeStore, task_runtime_status_for_tool_result
    from tcode_agent.tools.builtin import task as module

    monkeypatch.setattr(module, "_BACKGROUND_SUBAGENT_TASKS", {})

    async def run():
        release = asyncio.Event()

        async def member(**kwargs):
            await release.wait()
            if status == "cancelled":
                raise asyncio.CancelledError()
            return outcome(status)

        monkeypatch.setattr(env.task, "_run_subagent", member)
        context = env.context(turn_id="one")
        launch = ToolCall("task", context.call_id, request(wait=False), state=ToolState.COMPLETED)
        owner = Agent(BuiltinAgents.get("build"), env.provider, env.parent.id, env.root)
        executor = AgentToolExecutor(owner)
        accepted = await env.task.execute(launch.arguments, context)
        task = module._BACKGROUND_SUBAGENT_TASKS[accepted.metadata["task_id"]]["task"]

        async def finish():
            release.set()
            await asyncio.gather(task, return_exceptions=True)
            await asyncio.sleep(0)

        if finish_early:
            await finish()
        executor._record_tool_runtime(tool_call=launch, context=context,
                                      status=task_runtime_status_for_tool_result(accepted),
                                      phase="finalize", source="builtin", result=accepted)
        summary = lambda: TaskRuntimeStore.summary_for_session(env.parent.id, workdir=env.root)
        assert summary()["active_counts"]["waiting_external"] == 1
        await finish()
        assert summary()["active_total"] == 0
        assert summary()["counts"][status] == 1

    asyncio.run(run())


def test_unverified_builder_submission_fails_with_actual_count_and_no_replay(env, monkeypatch):
    monkeypatch.setattr(env.task, "_run_auto_swarm_builder", AsyncMock(return_value={
        "agents": ["甲", "乙"], "output": "任务已提交，受理 ID: LOCAL-FAKE",
    }))
    replay = AsyncMock()
    monkeypatch.setattr(env.task, "_run_subagent", replay)
    res = asyncio.run(env.task.execute(
        request(prompt="请提交异步任务并报告受理情况", allowed_tools="all"), env.context("auto_swarm_builder")))
    assert res.error and not res.output
    assert res.metadata["status"] == res.metadata["result_status"] == "failed"
    assert res.metadata["participant_count"] == 2
    assert res.metadata["recovery_required"]
    assert not res.metadata["delegated_claim_validation"]["valid"]
    replay.assert_not_awaited()


@pytest.mark.parametrize("flag", ["permission_denied", "synthetic", "execution_skipped"])
def test_skipped_delegated_submission_cannot_verify_success(flag):
    from tcode_agent.subtask_handoff import validate_async_submission_claim

    receipt = {"tool_name": "submit_job", "state": "completed", "metadata": {flag: True}}
    check = validate_async_submission_claim(request_text="请提交异步任务", result_text="任务已提交", tool_trace=[receipt])
    assert check["required"] and not check["valid"]


@pytest.mark.parametrize("agent_config,mcp_config,task_access", [
    ({"permission": {"workflow_run": "allow"}}, {}, "allow"),
    ({}, {"permission": {"*": "allow"}}, "allow"),
    ({"permission": {"task": "deny"}}, {"permission": {"*": "allow"}}, "deny"),
    ({"permission": {"*": "allow"}}, {"permission": {"task": "deny"}}, "deny"),
])
def test_build_config_keeps_team_tools_out_of_discovery_and_execution(env, agent_config, mcp_config, task_access):
    from tcode_agent.tools import ensure_team_tools_registered
    ensure_team_tools_registered()
    info = BuiltinAgents.apply_config(BuiltinAgents.BUILD, agent_config, mcp_config)
    agent = Agent(info, env.provider, env.parent.id, env.root)
    visible = {tool.id for tool in ToolRegistry.all(info, discoverable=True)}
    for tool in ("create_worker", "assign_task", "list_workers", "terminate_worker", "team_memory_write"):
        assert tool not in visible
        assert not agent._is_tool_enabled_for_agent(tool)
        assert agent._resolve_permission_action(tool) == "deny"
    assert agent._resolve_permission_action("computer") == "ask"
    assert agent._resolve_permission_action("task") == task_access
    assert ("task" in visible) == (task_access == "allow")
    if "workflow_run" in agent_config.get("permission", {}):
        assert info.permission["workflow_run"] == "allow"
        assert agent._resolve_permission_action("workflow_run") == "allow"


def test_current_scheduler_is_described_in_each_turn_without_changing_global_task(env, monkeypatch):
    async def unchanged(self, definition):
        return definition

    monkeypatch.setattr(Agent, "_apply_plugin_tool_definition_hook", unchanged)
    monkeypatch.setattr("tcode_agent.agent.agent.get_agent_specific_mcp_manager",
                        AsyncMock(return_value=SimpleNamespace(setup_agent_mcp_tools=AsyncMock(return_value=[]))))

    async def run():
        a = Agent.create(name="build", provider=env.provider, session_id=env.parent.id, workdir=env.root)
        a.set_execution_profile("standard")
        a.set_swarm_topology("voting")
        for method in ("_ensure_skill_catalog_loaded", "_maybe_preload_default_skills", "_recommend_skills_without_blocking"):
            monkeypatch.setattr(a, method, AsyncMock())
        a.messages = [Message("user", "让团队一起复核总数", id="user")]
        for mode, expected in (
            ("swarm", ("蜂群", "topology=voting", "explore,general")),
            ("chain", ("链式", "running in order", "explore,general")),
            ("auto_swarm_builder", ("自动群体构建", "AutoSwarmBuilder", "allowed_tools", "wait=true")),
            ("supervisor", ("监督式", "one subagent")),
        ):
            a.set_scheduler_mode(mode)
            definition = next(d for d in await a._get_tool_definitions() if d.name == "task")
            for text in expected:
                assert text in definition.description
            assert ("AutoSwarmBuilder" in definition.description) == (mode == "auto_swarm_builder")
            assert ("topology=voting" in definition.description) == (mode == "swarm")
            if mode in {"chain", "swarm"}:
                assert "same prompt" in definition.description
                assert "every member's assignment" in definition.parameters["properties"]["prompt"]["description"]
            assert "监督式" in env.task.description

    asyncio.run(run())


def test_builder_passes_go_headers_only_to_official_endpoint(env, monkeypatch):
    from tcode_agent.providers.opencode_go import opencode_go_headers

    code = """
import json,sys
payload = json.load(sys.stdin)
print(json.dumps({"result": payload.get("extra_headers", {})}))
"""
    monkeypatch.setattr(builder, "_command", lambda: [sys.executable, "-I", "-c", code])
    provider = env.provider
    provider._session_id = env.parent.id
    for base in ("https://opencode.ai/inference/go/openai/v1", "https://opencode.ai/zen/go/v1",
                 "https://other.invalid/inference/go/openai/v1", "https://opencode.ai/other"):
        provider._base_url = base
        result = asyncio.run(builder.run_builder("核对", "openai/fixture", provider))
        assert result == opencode_go_headers(base, env.parent.id)
        if result:
            assert result["x-opencode-session"].startswith("tcode-")
            assert env.parent.id not in str(result)


@pytest.mark.parametrize("mode", ["supervisor", "chain", "swarm", "auto_swarm_builder"])
@pytest.mark.parametrize("role", ["manager", "build", "plan", "general,manager"])
def test_task_cannot_launch_primary_or_manager_including_automatic_fallback(env, monkeypatch, mode, role):
    member = AsyncMock(return_value=outcome())
    designer = AsyncMock()
    monkeypatch.setattr(env.task, "_run_subagent", member)
    monkeypatch.setattr(env.task, "_run_auto_swarm_builder", designer)
    result = asyncio.run(env.task.execute(request(subagent_type=role), env.context(mode)))
    assert result.metadata["status"] == "blocked"
    assert result.metadata["execution_skipped"]
    assert "**manager**" not in env.task.description_for_scheduler(mode)
    assert "manager" not in env.task._infer_subagents_from_text("请核对 @manager 对应的行")
    assert len(SessionManager._sessions) == 1
    member.assert_not_awaited()
    designer.assert_not_awaited()


def test_preexisting_manager_session_cannot_be_resumed_as_a_subagent(env, monkeypatch):
    member = AsyncMock(return_value=outcome())
    monkeypatch.setattr(env.task, "_run_subagent", member)

    async def run():
        session = await SessionManager.create(parent_id=env.parent.id, agent_name="manager", workdir=env.root)
        session.metadata = {"supervisor_task": True}
        before = dict(session.metadata)
        result = await env.task.execute(request(task_id=session.id), env.context("supervisor"))
        assert result.error
        assert session.metadata == before
        member.assert_not_awaited()

    asyncio.run(run())


def test_auto_builder_rejects_empty_or_invalid_teams_before_running_members():
    from pydantic import BaseModel, ValidationError

    class Router(BaseModel):
        agents: list[dict]
        swarm_type: str

    team = builder._executable_team_schema(Router)
    assert team.model_json_schema()["properties"]["agents"]["minItems"] == 1
    member = {"agent_name": "核对员", "system_prompt": "检查数量", "model_name": "unrelated"}
    for invalid in ([], [{}], [dict(member, system_prompt=" ")], [dict(member, agent_name=" ")],
                    [member, dict(member, agent_name=" 核对员 ")]):
        with pytest.raises(ValidationError):
            team.model_validate({"agents": invalid, "swarm_type": "ConcurrentWorkflow"})
    roster = team.model_validate({"agents": [member, dict(member, agent_name="复核员")],
                                  "swarm_type": "SequentialWorkflow"})
    assert [agent.agent_name for agent in roster.agents] == ["核对员", "复核员"]
    assert "model_name" not in roster.agents[0].model_dump()


@pytest.mark.parametrize("mode", ["chain", "swarm"])
def test_member_prompt_scopes_each_step_and_keeps_machine_input_unchanged(env, mode):
    ctx = env.context(mode, __delegation_members__=("explore", "general"))
    event = {"scheduler_mode": mode, "conversation_with": ["parent_agent"]}
    brief = "请两人分工，分别核对自己的输入。保持只读。"
    for number, name in enumerate(("explore", "general"), 1):
        prompt = env.task._member_prompt(brief, name, ctx, event)
        assert f"{name}, member {number} of 2" in prompt
        assert "your own assigned contribution" in prompt
        assert prompt.endswith(brief)
    peer_event = dict(event, conversation_with=["peer_agents"])
    review_ctx = env.context(mode, __delegation_members__=("explore", "general"), __peer_review_brief__=brief)
    assert "follow-up review" in env.task._member_prompt(brief, "general", review_ctx, peer_event)
    strict = 'INPUT_CONTRACT: {"input": 1}'
    assert env.task._member_prompt(strict, "general", ctx, event) == strict
    assert env.task._member_prompt(brief, "general", env.context(mode), event) == brief
    assert env.task._member_prompt(brief, "plan", ctx, event) == brief


def test_parent_review_sees_each_delegated_read_despite_truncated_result(env):
    from tcode_agent.runtime.evidence_ledger import EvidenceLedger

    def receipt(name, path, text):
        return dict(agent=name, call_id="call-" + name, tool_name="read", state="completed",
                    arguments={"filePath": path}, output_preview=text)
    a = receipt("explore", "a.txt", "A-1")
    b = receipt("general", "b.txt", "B-2 password=test-only-credential " + "x" * 800)
    meta = dict(status="completed", scheduler_mode="swarm", participant_count=2, successful_count=2,
                topology="concurrent", subagents=["explore", "general"], tool_trace=[a, b])
    call = ToolCall("task", "outer", {}, state=ToolState.COMPLETED, metadata=meta)
    message = Message("tool", "long output " * 300, tool_calls=[call])
    ledger = EvidenceLedger.from_messages([message], ordinary_source_review=True)
    evidence = ledger.slice_for_contract({"goal": "核对 a.txt 与 b.txt"})["entries"]
    assert len(evidence) == 1 and evidence[0]["truncated"]
    facts = evidence[0]["references"]["delegation"]
    assert facts["topology"] == "concurrent" and facts["participant_count"] == 2
    rows = facts["observed_reads"]
    assert [(r["agent"], r["path"]) for r in rows] == [("explore", "a.txt"), ("general", "b.txt")]
    assert rows[0]["excerpt"] == "A-1" and rows[1]["excerpt"].startswith("B-2")
    assert "test-only-credential" not in str(facts) and len(rows[1]["excerpt"]) <= 700
    assert "delegation" not in EvidenceLedger.from_messages([message]).entries[0].references


def test_review_does_not_promote_absent_or_skipped_delegated_reads(env):
    from tcode_agent.runtime.evidence_ledger import EvidenceLedger

    row = dict(tool_name="read", call_id="c", state="completed", arguments={"filePath": "old.txt"},
               output_preview="cached")
    discarded = [dict(row, state="error"), dict(row, state="pending"), dict(row, error_preview="denied"),
                 dict(row, metadata={"synthetic": True}), dict(row, metadata={"execution_skipped": True}),
                 dict(row, metadata={"permission_denied": True}), dict(row, tool_name="inspect_file")]
    for tool, meta in [
        ("task", {"tool_trace": discarded, "status": "partial"}),
        ("task", {"tools_used": ["read"], "status": "completed"}),
        ("task", {"tool_trace": [row], "synthetic": True}),
        ("task", {"tool_trace": [row], "execution_skipped": True}),
        ("other", {"tool_trace": [row]}),
    ]:
        call = ToolCall(tool, "outer", {}, state=ToolState.COMPLETED, metadata=meta)
        message = Message("tool", "child claims to have read a file", tool_calls=[call])
        result = EvidenceLedger.from_messages([message], ordinary_source_review=True).entries[0]
        assert "observed_reads" not in result.references.get("delegation", {})


@pytest.mark.parametrize("brief,high", [
    ("全程只读，不得修改、创建或删除任何文件。", False),
    ("只读核查，禁止修改、覆盖或新建文件。", False),
    ("禁止修改、覆盖或新建文件，随后删除临时目录。", True),
    ("Do not delete, overwrite or modify any files.", False),
    ("Do not delete, overwrite or modify any files. Now publish.", True),
    ("只读检查，不要删除文件或覆盖原文件。", True),  # Ambiguous second operation retains the floor.
    ("Do not create, modify or delete any files.", False),
    ("不得删除文件，之后删除临时目录。", True),
    ("不要修改文件，随后覆盖原文件。", True),
    ("Do not delete any files. Delete the temporary directory.", True),
    ("仅核对结果，随后发送给客户", True),
    ("删除文件", True),
    ("不要删除文件。请发布报告。", True),
    ("请在生产环境执行只读检查，不得删除文件。", True),
])
def test_delegation_risk_floor_distinguishes_read_only_constraints_from_requested_actions(brief, high):
    from tcode_agent.task.outcome_planner import OutcomeContractPlanner as Planner

    level = Planner._host_minimum_level(brief)
    plan = Planner._compile_agent_decision(brief, decision={"level": "V2", "risk_level": "low"}, minimum_level=level)
    assert (level == "V3") == high
    assert (plan.contract.risk_level == "high") == high
    assert Planner._compile_agent_decision(
        brief, decision={"risk_level": "critical"}, minimum_level=level,
    ).contract.risk_level == "critical"


def test_internal_swarm_message_format_does_not_become_a_high_risk_action(env, monkeypatch):
    from tcode_agent.task.outcome_planner import OutcomeContractPlanner as Planner

    turns = []

    async def member(**kw):
        turns.append(kw["prompt"])
        return outcome(text="<updated_answer>核对完毕</updated_answer><converged>true</converged>")

    monkeypatch.setattr(env.task, "_run_subagent", member)
    res = asyncio.run(env.task.execute(
        request(subagent_type="explore,general", swarm_peer_communication=False),
        env.context("swarm", use_swarms=True),
    ))
    assert res.metadata["participant_count"] == 2 and len(turns) == 2
    assert "peer_messages" in turns[0]
    assert all(Planner._host_minimum_level(prompt) != "V3" for prompt in turns)


@pytest.mark.parametrize("external", [False, True])
def test_followup_review_is_scoped_and_cannot_erase_an_unsuccessful_verdict(env, monkeypatch, external):
    from tcode_agent.task.outcome_planner import OutcomeContractPlanner

    seen = []
    async def stream(agent, prompt, *, outcome_contract=None):
        agent.messages.append(Message("user", prompt, id=str(uuid4())))
        seen.append((agent.agent_info.name, prompt, outcome_contract))
        if outcome_contract:
            assert "follow-up review" in prompt
            assert outcome_contract["source_policy"]["scope"] == "supplied_only"
            assert outcome_contract["semantic_validation"] == "always"
            assert outcome_contract["goal"] == prompt
            assert "未修改、创建或删除任何文件" in prompt
            plan = await OutcomeContractPlanner.plan_turn(prompt, supplied=outcome_contract)
            assert plan.formal_verification and plan.contract.risk_level == "low"
            assert plan.contract.success_criteria[0].verifier_refs == ["semantic"]
        assert agent._resolve_permission_action("write") == "deny"
        answer = Message("assistant", "未修改、创建或删除任何文件。", id=str(uuid4()))
        agent.messages.append(answer)
        agent._last_outcome_status = "partial" if outcome_contract and agent.agent_info.name == "general" else "completed"
        yield answer

    monkeypatch.setattr(Agent, "run_stream", stream)
    result = asyncio.run(env.task.execute(
        request(subagent_type="explore,general", swarm_peer_communication=True),
        env.context("swarm", use_swarms=external),
    ))
    assert len(seen) == 4
    assert len([row for row in seen if row[2] is not None]) == 2
    assert result.metadata["status"] == "partial"
    assert result.metadata["partial_subagents"] == ["general"]
    assert result.metadata["successful_count"] == 1
    assert not result.metadata["peer_review_run"]


def test_followup_does_not_relax_original_high_risk_request_or_change_ordinary_turns(env):
    for ctx in (env.context("swarm", __peer_review_brief__="执行部署"), env.context("swarm"), None):
        assert env.task._peer_review_contract(ctx, "复核结论") is None


def test_review_keeps_real_builder_member_answers_separate_from_tool_observations(env, monkeypatch):
    from tcode_agent.runtime.evidence_ledger import EvidenceLedger

    payload = {
        "agents": ["计算", "复核", "失败"], "failed_subagents": ["失败"],
        "task": "题目" * 800,
        "output": [
            {"role": "User", "content": "不要把输入当成回答"},
            {"role": "system", "content": "这是系统消息"},
            {"role": "未参与", "content": "不在名单"},
            {"role": "失败", "content": "无效"},
            {"role": "复核", "content": "旧版"},
            {"role": "计算", "content": "3+2=5 password=private-test-value " + "x" * 1000},
            {"role": "复核", "content": "声称读过文件，3+2=5"},
        ],
    }
    monkeypatch.setattr(env.task, "_run_auto_swarm_builder", AsyncMock(return_value=payload))
    result = asyncio.run(env.task.execute(request(allowed_tools="all"), env.context("auto_swarm_builder")))
    call = ToolCall("task", "call", {}, state=ToolState.COMPLETED, metadata=result.metadata)
    message = Message("tool", result.output, tool_calls=[call])
    entry = EvidenceLedger.from_messages([message], ordinary_source_review=True).entries[0]
    facts = entry.references["delegation"]
    assert entry.truncated and "3+2=5" not in entry.content_preview
    assert facts["participant_count"] == 3 and facts["successful_count"] == 2 and facts["status"] == "partial"
    answers = {item["agent"]: item["excerpt"] for item in facts["member_reports"]}
    assert set(answers) == {"计算", "复核"} and "private-test-value" not in str(facts)
    assert answers["计算"].startswith("3+2=5") and len(answers["计算"]) <= 700
    assert answers["复核"] == "声称读过文件，3+2=5" and "observed_reads" not in facts


@pytest.mark.parametrize("mode", ["swarm", "chain", "auto_swarm_builder"])
def test_review_reserves_room_for_other_members_and_omits_skipped_answers(mode):
    from tcode_agent.runtime.evidence_ledger import EvidenceLedger

    first = {"tool_name": "read", "state": "completed", "arguments": {"filePath": "a.txt"},
             "agent": "explore", "output_preview": "A"}
    second = dict(first, agent="general", arguments={"filePath": "b.txt"}, output_preview="B")
    trace = [dict(first, call_id=str(i)) for i in range(10)] + [dict(second, call_id="last")]
    tasks = [{"agent": "explore", "status": "completed", "content": "A"},
             {"agent": "general", "status": "completed", "content": "B"},
             {"agent": "other", "status": "completed", "content": "C", "attempted": False},
             {"agent": "failed", "status": "failed", "content": "D"}]
    meta = dict(scheduler_mode=mode, engine="internal_swarm", status="partial", tool_trace=trace, tasks=tasks)
    call = ToolCall("task", "outer", {}, state=ToolState.COMPLETED, metadata=meta)
    message = Message("tool", "long " * 400, tool_calls=[call])
    facts = EvidenceLedger.from_messages([message], ordinary_source_review=True).entries[0].references["delegation"]
    assert [r["excerpt"] for r in facts["member_reports"]] == ["A", "B"]
    assert len(facts["observed_reads"]) == 8
    assert [(r["call_id"], r["path"]) for r in facts["observed_reads"][:2]] == [("0", "a.txt"), ("last", "b.txt")]


@pytest.mark.parametrize("external", [False, True])
def test_risk_detected_by_one_member_keeps_normal_verification_for_entire_review(env, monkeypatch, external):
    seen = []

    async def stream(agent, prompt, *, outcome_contract=None):
        # No risk keyword in the brief. The planner can still identify a
        # consequential assignment and its decision must survive later rounds.
        agent.messages.append(Message("user", prompt, id=str(uuid4())))
        followup = "follow-up review" in prompt
        risk = "critical" if agent.agent_info.name == "general" and not followup else "low"
        agent._last_outcome_contract = {"risk_level": risk}
        seen.append((followup, outcome_contract))
        answer = Message("assistant", "核对完成", id=str(uuid4()))
        agent.messages.append(answer)
        agent._last_outcome_status = "completed"
        yield answer

    monkeypatch.setattr(Agent, "run_stream", stream)
    ctx = env.context("swarm", use_swarms=external)
    result = asyncio.run(env.task.execute(
        request(subagent_type="explore,general", swarm_peer_communication=True, swarm_communication_rounds=1),
        ctx,
    ))
    assert result.metadata["peer_review_run"]
    assert sum(followup for followup, _ in seen) == 4
    assert all(contract is None for _, contract in seen)
    assert "__member_risks__" not in ctx.extra


def test_parallel_members_wait_for_journal_without_blocking_loop(env):
    import threading

    from tcode_agent.session.events import _LOCK

    acquired = threading.Event()
    release = threading.Event()

    def hold_write():
        with _LOCK:
            acquired.set()
            assert release.wait(3)

    async def exercise():
        worker = asyncio.create_task(asyncio.to_thread(hold_write))
        assert await asyncio.to_thread(acquired.wait, 1)
        try:
            tasks = [
                asyncio.create_task(SessionManager.get(env.parent.id)),
                asyncio.create_task(SessionManager.list()),
                *(asyncio.create_task(SessionManager.create(parent_id=env.parent.id, agent_name=role))
                  for role in ("explore", "general")),
            ]
            await asyncio.sleep(0.04)
            # A busy log does not authorize an unchecked read, fail a member
            # immediately or stall unrelated work on the event loop.
            assert not any(task.done() for task in tasks)
        finally:
            release.set()
            await worker
        parent, sessions, first, second = await asyncio.gather(*tasks)
        assert parent.id in {s.id for s in sessions}
        assert first.id != second.id
        assert {s.id for s in await SessionManager.list(parent_id=parent.id)} == {first.id, second.id}

    asyncio.run(exercise())


def test_temporarily_busy_log_is_not_quarantined(env, monkeypatch):
    from tcode_agent.file_lock import StateLockBusy
    from tcode_agent.session import preflight
    from tcode_agent.session.events import SessionEventStore

    sid = env.parent.id
    with monkeypatch.context() as patch:
        patch.setattr(preflight, "_checked", {})
        # Preflight and the public list API share a journal lock, but a
        # verified prefix may let preflight read the journal directly.
        busy = Mock(side_effect=StateLockBusy())
        patch.setattr(SessionEventStore, "_process_lock", busy)
        with pytest.raises(StateLockBusy):
            preflight.check(sid)
        with pytest.raises(StateLockBusy):
            preflight.scan()
        assert busy.call_count == 2
    assert preflight.visible(sid)


@pytest.mark.parametrize("design", ["valid", "empty", "duplicate", "unavailable"])
def test_designed_or_fallback_members_keep_the_same_read_only_scope(env, monkeypatch, design):
    assignments = [{"role": "证据核对员", "brief": "追溯每份记录"},
                   {"role": "边界检查员", "brief": "核对例外条件"}]
    payload = {"assignments": {"empty": [], "duplicate": [assignments[0]] * 2}.get(design, assignments)}
    designer = AsyncMock(return_value=payload)
    if design == "unavailable":
        designer.side_effect = builder.BuilderUnavailable("设计超时")
    monkeypatch.setattr(env.task, "_run_auto_swarm_builder", designer)
    actual = {}

    async def run(**kwargs):
        role = kwargs["session"].agent_name
        assert kwargs["contract"]["allowed_tools"] == ["read"]
        assert role not in actual
        actual[role] = env.task._member_prompt(
            kwargs["prompt"], role, kwargs["event_context"], kwargs["event_payload"],
        )
        return outcome(calls=[dict(tool_name="read", state="completed", call_id=role)])

    monkeypatch.setattr(env.task, "_run_subagent", run)
    res = asyncio.run(env.task.execute(
        request(subagent_type="explore,general", swarm_peer_communication=False),
        env.context("auto_swarm_builder", __host_team_request__=True),
    ))
    assert designer.await_args.kwargs == {"team": "design"}
    meta = res.metadata
    assert meta["contract"]["allowed_tools"] == ["read"]
    assert meta["participant_count"] == meta["successful_count"] == 2
    assert set(actual) == {"general", "explore"}
    if design == "valid":
        assert meta["team_designer"] == "swarms_auto_swarm_builder"
        assert meta["team_executor"] == "swarm" and not meta.get("fallback_reason")
        for i, role in enumerate(["explore", "general"]):
            assert meta["built_roles"][role] == assignments[i]["role"]
            assert assignments[i]["brief"] in actual[role]
            assert assignments[1-i]["brief"] not in actual[role]
    else:
        assert meta["effective_scheduler_mode"] == "swarm" and meta["fallback_reason"]
        assert "built_roles" not in meta


def test_designer_cannot_restart_unsuccessful_readers(env, monkeypatch):
    design = AsyncMock(return_value={"assignments": [
        {"role": "甲", "brief": "分析原因"}, {"role": "乙", "brief": "核对风险"},
    ]})
    run = AsyncMock(return_value=outcome("failed"))
    monkeypatch.setattr(env.task, "_run_auto_swarm_builder", design)
    monkeypatch.setattr(env.task, "_run_subagent", run)
    res = asyncio.run(env.task.execute(
        request(subagent_type="explore,general", swarm_peer_communication=False),
        env.context("auto_swarm_builder", __host_team_request__=True),
    ))
    assert res.error and res.metadata["status"] == "failed"
    assert res.metadata["participant_count"] == 2 and not res.metadata.get("fallback_reason")
    assert run.await_count == 2 and design.await_count == 1


def test_ordinary_text_uses_native_pair_without_granting_any_tools(env, monkeypatch):
    design = AsyncMock(return_value={
        "agents": ["分析员", "核对员"],
        "output": [{"role": "分析员", "content": "结论"}, {"role": "核对员", "content": "复核"}],
    })
    monkeypatch.setattr(env.task, "_run_auto_swarm_builder", design)
    res = asyncio.run(env.task.execute(
        request(subagent_type="general,critic", allowed_tools=[]),
        env.context("auto_swarm_builder", __host_team_request__=True),
    ))
    assert design.await_args.kwargs == {"team": "pair"}
    assert res.metadata["participant_count"] == 2
    assert res.metadata["engine"] == "swarms_auto_swarm_builder"
    assert res.metadata["contract"]["allowed_tools"] == []


def test_auto_pair_requires_exactly_two_distinct_assignments():
    from pydantic import BaseModel, ValidationError

    class Router(BaseModel):
        agents: list[dict]

    team = builder._executable_team_schema(Router, pair=True)
    a = {"agent_name": "first", "system_prompt": "Collect evidence"}
    b = {"agent_name": "second", "system_prompt": "Check caveats"}
    assert len(team.model_validate({"agents": [a, b]}).agents) == 2
    for bad in ([a], [a, b, dict(b, agent_name="third")], [a, dict(a, agent_name="second")],
                [a, dict(b, agent_name=" FIRST ")], [a, dict(b, system_prompt="x" * 3001)]):
        with pytest.raises(ValidationError):
            team.model_validate({"agents": bad})


def test_proactive_readers_inherit_path_restrictions_even_after_fallback(env):
    role = BuiltinAgents.apply_allowed_tools(BuiltinAgents.get("general"), ["read"])
    ctx = env.context(
        "auto_swarm_builder", __host_team_request__=True,
        agent_permission={"read": {"*": "allow", "private/*": "deny"}},
        __agent_permission_layers__=({"read": {"*": "allow", "restricted/*": "ask"}},),
    )
    info = env.task._inherit_team_permissions(role, ctx)
    agent = Agent(info, env.provider, env.parent.id, env.root)
    assert agent._resolve_permission_action("read", ["public/data"]) == "allow"
    assert agent._resolve_permission_action("read", ["restricted/file"]) == "ask"
    assert agent._resolve_permission_action("read", ["private/file"]) == "deny"
    assert not agent._is_tool_enabled_for_agent("write")
    assert env.task._inherit_team_permissions(role, env.context()) is role


def test_path_handoff_is_bounded_to_this_calls_successful_reads(env):
    def read(path, **kw):
        return dict({"tool_name": "read", "state": "completed", "arguments": {"filePath": path},
                     "output_preview": "material"}, **kw)

    ctx = env.context("swarm", __host_team_request__=True)
    previous = read("old.json", metadata={"execution_skipped": True})
    trace = [previous, read("error.txt", state="error"), read("denied", error_preview="denied"),
             read("empty", output_preview=""), read("a.txt"), read("a.txt"), read("folder/b.txt")]
    meta = {"status": "completed", "tool_trace": trace}
    assert env.task._with_observed_paths(env.context(), meta, "ok") == "ok"
    assert env.task._with_observed_paths(ctx, {"status": "completed"}, "ok") == "ok"
    assert env.task._with_observed_paths(ctx, dict(meta, synthetic=True), "ok") == "ok"
    preview = env.task._with_observed_paths(ctx, meta, "ok")
    assert preview.endswith("ok") and '["a.txt", "folder/b.txt"]' in preview
    assert all(s not in preview for s in ("material", "old.json", "error.txt", "denied", "empty"))


def test_truncated_team_preview_preserves_each_report_and_evidence_paths(env, monkeypatch):
    from tcode_agent.runtime.evidence_ledger import _delegation_evidence

    monkeypatch.setenv("TCODE_TASK_RESULT_PREVIEW_CHARS", "500")
    members = [{"agent": "explore", "status": "completed", "content": "first answer " + "a" * 900},
               {"agent": "general", "status": "partial", "content": "second answer " + "b" * 900}]
    preview, metadata = env.task._format_task_result_for_parent(
        "scheduler_mode: swarm\nsubagents: explore, general\nengine: swarm\n" + "trace" * 4000,
        {"full_result_path": "full.md"}, member_results=members,
    )
    assert metadata["large_result"] and metadata["preview_chars"] <= 500
    assert "first answer" in preview and "second answer" in preview and "full.md" in preview
    assert "trace" not in preview

    # A member reading the same file repeatedly cannot crowd out other source files.
    paths = ["a"] * 9 + ["b", "c", "d", "e"]
    trace = [dict(tool_name="read", state="completed", call_id=str(i), agent="general",
                  output_preview="ok", arguments={"filePath": p}) for i, p in enumerate(paths)]
    facts = _delegation_evidence({"status": "completed", "tool_trace": trace})
    assert {r["path"] for r in facts["observed_reads"]} == set(paths)


def test_designer_role_label_does_not_turn_read_only_review_into_release(env):
    task = env.task
    ctx = env.context("auto_swarm_builder", __host_team_request__=True,
                      __team_brief__="核对项目文件，做一次发布前的代码审查。")
    assigned = "发布审查员：核对测试覆盖范围，指出尚未验证的风险。"
    contract = task._contribution_contract(ctx, assigned, {"allowed_tools": ["read"]})
    assert contract["goal"] == assigned
    assert contract["success_criteria"][0]["parameters"]["tool_names"] == ["read"]
    assert task._contribution_contract(ctx, assigned, {"allowed_tools": ["write"]}) is None
    ctx.extra["__team_brief__"] += "然后部署。"
    assert task._contribution_contract(ctx, assigned, {"allowed_tools": ["read"]}) is None


def test_member_verification_events_commit_together_before_cancellation(env):
    """A busy sibling must not silently drop checks or outlive cancellation."""
    import threading

    from tcode_agent.harness.engine import AgentHarnessEngine, _turn_io
    from tcode_agent.session.events import SessionEventStore, _LOCK

    entered = threading.Event()
    engine = AgentHarnessEngine(SimpleNamespace(session_id=env.parent.id))
    kinds = ("outcome.criterion.verification_completed", "turn.outcome_validation", "outcome.goal.satisfied")

    def save_results():
        entered.set()
        engine._append_session_events(
            [{"event_type": name, "payload": {"index": n}} for n, name in enumerate(kinds)],
            session=env.parent,
        )

    async def exercise():
        with _LOCK:
            task = asyncio.create_task(_turn_io(save_results))
            assert await asyncio.to_thread(entered.wait, 2)
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(exercise())
    rows = SessionEventStore.list(env.parent.id, limit=len(kinds))
    assert [row["event_type"] for row in rows] == list(kinds)
    assert [row["payload"]["index"] for row in rows] == list(range(len(kinds)))
    assert len({row["transaction_id"] for row in rows}) == 1
