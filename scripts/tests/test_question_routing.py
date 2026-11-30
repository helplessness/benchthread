from types import SimpleNamespace

import pytest

from tcode_agent.context.tool_router import ToolDefinitionRouter


def routed(names, goal, budget=8000):
    tools = [SimpleNamespace(name=name) for name in names.split()]
    result = ToolDefinitionRouter(enabled=True, minimum_tools=1, budget_tokens=budget).route(
        tools, messages=[], goal=goal)
    return [tool.name for tool in result.tools], result.reason


@pytest.mark.parametrize("goal", ["帮我查文献，比较这两个结构", "修改这个 Python 文件", "打开浏览器搜索文献"])
def test_execution_keeps_admitted_question_even_under_budget_pressure(goal):
    assert "question" in routed("read question grep inspect_file websearch", goal, 1)[0]
    assert "question" not in routed("read grep inspect_file websearch", goal)[0]


def test_question_does_not_enable_tools_for_text_or_hide_unknown_catalog():
    assert not routed("read question grep", "不要调用任何工具，解释这句话")[0]
    names, reason = routed("thirdparty_x question", "修改这个 Python 文件")
    assert names == ["thirdparty_x", "question"] and reason == "no_safe_match_keeps_full_catalog"


@pytest.mark.parametrize("model", ["gpt-5", "claude", "gemini", "deepseek"])
def test_material_choices_policy_is_in_each_assembled_prompt(model, monkeypatch):
    from tcode_agent.agent.agent import Agent
    agent = object.__new__(Agent)
    agent.provider = SimpleNamespace(model=model)
    agent._execution_profile = agent._active_structure_context = None
    monkeypatch.setattr(agent, "_build_skill_recommendation_prompt", lambda: "")
    prompt = agent._get_system_prompt()
    assert prompt.count("先从已有对话、附件和获准读取的资料查明事实") == 1
    assert "提问不代替人工审核或结果验收" in prompt
def test_cold_session_summary_exposes_only_live_owned_question_ids(monkeypatch):
    import asyncio
    from tcode_agent.server import sessions_api as api
    from tcode_agent.session.manager import Session
    state = api.ServerState
    owner = dict(tenant_id="t", user_id="u", workspace_id="lab")
    session = Session(id="cold", **owner)
    monkeypatch.setattr(api, "serialize_session_summary", lambda *args, **kw: {})
    monkeypatch.setattr(state, "sessions", {"cold":owner.copy()})
    monkeypatch.setattr(state, "question_requests", {})
    monkeypatch.setattr(state, "question_futures", {})
    monkeypatch.setattr(state, "permission_futures", {})
    monkeypatch.setattr(state, "permission_requests", {})
    async def verify():
        event = {"request_id":"p1","session_id":"cold","tool_name":"read","arguments":{"path":"example"}}
        permission = state.create_permission_future("cold","p1",event)
        summary = api._serialize_session_summary(session)
        assert summary["pending_permission_id"] == "p1" and "arguments" not in str(summary)
        assert state.pending_permission_request("cold") == event
        f = state.create_question_future("cold","q1",{"question":"test"})
        assert api._serialize_session_summary(session)["pending_question_ids"] == ["q1"]
        state.sessions["cold"]["user_id"] = "other"
        assert not api._serialize_session_summary(session).get("pending_permission_id")
        assert not api._serialize_session_summary(session).get("pending_question_ids")
        state.sessions["cold"]["user_id"] = "u"
        assert state.resolve_permission_future("cold","p1","once") and permission.result()=="once"
        assert not state.pending_permission_request("cold") and not api._serialize_session_summary(session)["pending_permission_id"]
        expired = state.create_permission_future("cold","p1",event)
        expired.cancel()
        assert not state.pending_permission_request("cold") and not state.resolve_permission_future("cold","p1","once")
        f.cancel()
        assert not api._serialize_session_summary(session)["pending_question_ids"]
    asyncio.run(verify())
