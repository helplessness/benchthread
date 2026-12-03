import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tcode_agent.harness.prompt_builder import AgentPromptBuilder
from tcode_agent.task.outcome_planner import OutcomeContractPlanner as Planner
from tcode_agent.tools.builtin.goal_checkpoint import goal_checkpoint_active
from tcode_agent.types import Message


@pytest.mark.parametrize("request_text", ["你好，请只回复收到", "什么是测试？", "How to compare two numbers?",
                                          "您好，如何比较两个数字？", "Hi. How to compare two numbers?"])
def test_simple_question_does_not_call_the_planner(monkeypatch, request_text):
    provider = SimpleNamespace(chat=AsyncMock())
    monkeypatch.setenv("TCODE_OUTCOME_INTENT_PLANNER_ENABLED", "1")
    assert asyncio.run(Planner.plan_turn(request_text, provider=provider)).level == "V0"
    provider.chat.assert_not_awaited()


@pytest.mark.parametrize("request_text", [
    "你好，请排查任务失败的原因", "什么是重试？然后比较这两份记录。", "Hi, please investigate the discrepancy.",
    "你好 请排查任务失败原因", "Hi. Please investigate the discrepancy.", "您好帮我测试这段程序",
    "如何比较两个数字 然后帮我运行检查",
])
def test_greeting_does_not_hide_a_separate_task(request_text):
    assert Planner._host_minimum_level(request_text) == "V2"


def test_unknown_follow_up_after_greeting_is_not_assumed_to_be_small_talk():
    assert not Planner._clearly_simple_chat("Hi could you print the current local time?")


def test_only_the_original_normal_turn_sees_bounded_advisory_criteria():
    text = "根据现有记录比较两个方案"
    plan = Planner._compile_agent_decision(text, minimum_level="V2", decision={
        "requires_tool_evidence": True, "success_criteria": ["核对影响选择的约束", "长" * 1500],
    })
    builder = AgentPromptBuilder(SimpleNamespace(_active_outcome_plan=plan))
    msg = Message(role="user", content=text)
    hint = builder._turn_acceptance_hint(msg)
    assert "核对影响选择的约束" in hint and "长" * 321 not in hint and "observed execution" not in hint
    assert msg.content == text and not msg.metadata
    assert not builder._turn_acceptance_hint(Message(role="user", content="换一个目标"))
    assert not builder._turn_acceptance_hint(Message(role="user", content=text, metadata={"internal": True}))
    assert not builder._turn_acceptance_hint(Message(role="user", content=text, metadata={"guidance_handoff": {}}))
    token = goal_checkpoint_active.set(True)
    try:
        assert not builder._turn_acceptance_hint(msg)
    finally:
        goal_checkpoint_active.reset(token)


@pytest.mark.parametrize("text,kwargs,source", [
    ("你好", {}, "fallback"),
    ("比较两个方案", {"verification_enabled": False}, "user_preference"),
    ("比较两个方案", {}, "host_fallback"),
    ("按指定格式回答", {"supplied": {"success_criteria": ["原始契约"]}}, "explicit"),
    ("继续异步任务 job-example。", {}, "automatic"),
])
def test_other_contract_paths_keep_their_existing_context(monkeypatch, text, kwargs, source):
    monkeypatch.setenv("TCODE_OUTCOME_INTENT_PLANNER_ENABLED", "0")
    plan = asyncio.run(Planner.plan_turn(text, **kwargs))
    assert plan.source == source
    builder = AgentPromptBuilder(SimpleNamespace(_active_outcome_plan=plan))
    assert not builder._turn_acceptance_hint(Message(role="user", content=text))


@pytest.mark.parametrize("value", [None, "not an array", [None, {"not": "a condition"}]])
def test_malformed_planner_output_never_becomes_character_or_object_criteria(value):
    plan = Planner._compile_agent_decision("比较方案", minimum_level="V2", decision={"success_criteria": value})
    assert len(plan.contract.success_criteria) == 1
    assert "final deliverable" in plan.contract.success_criteria[0].description


def test_actual_provider_sees_hint_once_but_history_and_async_snapshot_do_not(tmp_path, monkeypatch):
    from tcode_agent.agent.agent import Agent
    from tcode_agent.providers.base import ChatResponse
    from tcode_agent.types import AgentInfo

    monkeypatch.chdir(tmp_path)
    for key in ("TCODE_WORKDIR", "TCODE_CONFIG_ROOT"):
        monkeypatch.setenv(key, str(tmp_path))
    text = "比较两段记录，说明差别。"
    criterion = "明确导致结论不同的观察。"
    agent = Agent(AgentInfo(name="build"), SimpleNamespace(name="fixture"), "projection-check", str(tmp_path))
    agent.messages = [Message(role="user", content="前一个问题", id="first"),
                      Message(role="assistant", content="答复", id="prior"),
                      Message(role="user", content=text, id="second")]
    agent._active_outcome_plan = Planner._compile_agent_decision(text, minimum_level="V2",
        decision={"success_criteria":[criterion]})
    model = AsyncMock(return_value=ChatResponse(content="答复", finish_reason="stop"))
    monkeypatch.setattr(agent._prompt_builder, "_provider_chat", model)
    asyncio.run(agent._call_llm([]))
    model.assert_awaited_once()
    sent = model.call_args.kwargs["messages"]
    assert [(m.role, m.content) for m in sent[-1:]] == [("user", text)]
    assert sent[-2].role == "user" and criterion in sent[-2].content
    assert sum(criterion in m.content for m in sent) == 1
    assert not any(criterion in m.content for m in agent.messages)
    assert not any(criterion in m["content"] for m in agent._async_submission_context["messages"])
