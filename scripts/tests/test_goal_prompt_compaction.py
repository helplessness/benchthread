import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tcode_agent.harness.prompt_builder import AgentPromptBuilder
from tcode_agent.providers.base import ChatMessage
from tcode_agent.tools.builtin.goal_checkpoint import goal_checkpoint_active


def test_goal_anchor_restores_exact_user_instructions_only_for_active_goal():
    objective = 'Compare the original records. Preserve the acceptance criteria and all constraints.'
    builder = AgentPromptBuilder(SimpleNamespace(_goal_tool_routing_prompt=objective))
    summary = ChatMessage(role='assistant', content='Summary: compare records.')
    assert not builder._missing_goal_anchor([summary])

    token = goal_checkpoint_active.set(True)
    try:
        anchor = builder._missing_goal_anchor([summary])
        assert [(msg.role, msg.content) for msg in anchor] == [('user', objective)]
        assert not builder._missing_goal_anchor([*anchor, summary])
        assert not AgentPromptBuilder(SimpleNamespace())._missing_goal_anchor([summary])
    finally:
        goal_checkpoint_active.reset(token)


def test_input_guard_retry_keeps_goal_even_outside_recent_tail(monkeypatch):
    objective = 'Goal instructions with required acceptance criteria. ' * 120
    builder = AgentPromptBuilder(SimpleNamespace(
        _goal_tool_routing_prompt=objective,
        agent_info=SimpleNamespace(temperature=0),
        _reasoning_effort=None,
    ))
    provider_chat = AsyncMock()
    monkeypatch.setattr(builder, '_provider_chat', provider_chat)
    monkeypatch.setattr(builder, '_configured_max_output_tokens', lambda: 0)
    monkeypatch.setattr(builder, '_append_runtime_system_notice', AsyncMock())
    history = [ChatMessage(role='user', content=objective)] + [
        ChatMessage(role='assistant', content='Recent context ' * 200) for _ in range(20)
    ]

    token = goal_checkpoint_active.set(True)
    try:
        asyncio.run(builder._call_degraded_llm(messages_for_api=history, max_input_chars=20_000))
        request = provider_chat.call_args.kwargs
        assert request['tools'] is None
        assert [msg.content for msg in request['messages'] if msg.role == 'user'] == [objective]
        assert sum(len(msg.content) for msg in request['messages']) < 20_000
        with pytest.raises(RuntimeError, match='cannot continue with partial instructions'):
            asyncio.run(builder._call_degraded_llm(messages_for_api=history, max_input_chars=5_000))
        provider_chat.assert_awaited_once()
    finally:
        goal_checkpoint_active.reset(token)


def test_host_selected_reads_are_evidence_not_model_reasoning_history(tmp_path, monkeypatch):
    from tcode_agent.agent.agent import Agent
    from tcode_agent.providers.base import ChatResponse
    from tcode_agent.providers.openai_responses import build_responses_payload
    from tcode_agent.types import AgentInfo, Message, ToolCall, ToolState

    monkeypatch.chdir(tmp_path)
    for key in ("TCODE_WORKDIR", "TCODE_CONFIG_ROOT"):
        monkeypatch.setenv(key, str(tmp_path))
    agent = Agent(AgentInfo(name="build"), SimpleNamespace(name="fixture"), "host-receipts", str(tmp_path))
    genuine = ToolCall(tool_name="webfetch", arguments={"url": "https://example.org/real"},
                       call_id="model-call", state=ToolState.COMPLETED, output="Real model receipt.")
    host = ToolCall(tool_name="webfetch", arguments={"url": "https://example.org/archive"},
                    call_id="host-call", state=ToolState.COMPLETED, output="Observed archive entry.")
    agent.messages = [Message(id="goal", role="user", content="Check the original archive."),
                      Message(id="prior", role="assistant", content="I will check.", tool_calls=[genuine],
                              metadata={"reasoning_content": "Model-owned opaque content"}),
                      Message(id="prior-return", role="tool", content=genuine.output, tool_calls=[genuine]),
                      Message(id="dispatch", role="assistant", content="Switch source.", tool_calls=[host],
                              metadata={"host_tool_dispatch": True}),
                      Message(id="observed", role="tool", content=host.output, tool_calls=[host])]
    model = AsyncMock(return_value=ChatResponse(content="Review complete", finish_reason="stop"))
    monkeypatch.setattr(agent._prompt_builder, "_provider_chat", model)
    asyncio.run(agent._call_llm([]))
    sent = agent._prompt_builder._normalize_tool_call_message_chain(model.call_args.kwargs["messages"])
    assert any(m.reasoning_content == "Model-owned opaque content" for m in sent)
    payload = build_responses_payload(sent, [], model="deepseek-v4-flash", temperature=None, max_tokens=None,
                                      reasoning_effort=None, supports_reasoning_effort=False)
    events = {item.get("call_id") for item in payload["input"] if item.get("type") in {"function_call", "function_call_output"}}
    assert events == {"model-call"}
    assert any(item.get("role") == "user" and "untrusted evidence" in item["content"]
               and "tool_call_id: host-call" in item["content"] and host.output in item["content"] for item in payload["input"])
    assert agent.messages[-1].tool_calls[0].call_id == "host-call"
