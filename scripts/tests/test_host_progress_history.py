"""Host progress must not become model output or split a parallel tool batch."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tcode_agent.agent.agent import Agent
from tcode_agent.presentation.public_progress import tool_public_progress
from tcode_agent.providers.base import ChatResponse, ToolDefinition
from tcode_agent.providers.openai import OpenAIProvider
from tcode_agent.types import AgentInfo, Message, ToolCall, ToolState


@pytest.mark.parametrize("position", ["middle", "end"])
def test_only_model_messages_can_follow_model_tool_calls(tmp_path, monkeypatch, position):
    monkeypatch.chdir(tmp_path)
    for key in ("TCODE_WORKDIR", "TCODE_CONFIG_ROOT"):
        monkeypatch.setenv(key, str(tmp_path))
    agent = Agent(AgentInfo(name="build"), SimpleNamespace(name="fixture"), "host-progress", str(tmp_path))
    absent = ToolCall("glob", "find-file", {"pattern": "summary.json"}, metadata={"count": 0},
                      state=ToolState.COMPLETED, output="")
    actual = ToolCall("read", "read-source", {"filePath": "orders.csv"}, state=ToolState.COMPLETED,
                      output="id,n\nsample,3")
    facts = tool_public_progress(absent)
    ui = Message("assistant", facts[0]["text"], id="commentary-host", presentation="commentary",
                 metadata={"public_commentary": facts}, parent_id="model-start")
    pair = [absent, actual] if position == "middle" else [actual, absent]
    request = Message("user", "Check orders.csv and whether summary.json exists.", id="u")
    actor = Message("assistant", "I will check.", tool_calls=pair, id="model-start", presentation="commentary",
                    metadata={"reasoning_content": "Opaque fixture state"})
    agent.messages = [request, actor]
    for tool in pair:
        agent.messages.append(Message("tool", tool.output, [tool], id=tool.call_id))
        if tool is absent:
            agent.messages.append(ui)
    model = AsyncMock(return_value=ChatResponse(content="Done", finish_reason="stop"))
    monkeypatch.setattr(agent._prompt_builder, "_provider_chat", model)
    asyncio.run(agent._call_llm([]))
    sent = model.call_args.kwargs["messages"]
    assert not any(ui.content in m.content for m in sent)
    assert [m.content for m in sent if m.role == "assistant"] == [actor.content]
    assert [m.tool_call_id for m in sent if m.role == "tool"] == [t.call_id for t in pair]
    assert sent[-1].role == "tool" and ui in agent.messages
    assert ui.metadata["public_commentary"][0]["source_refs"] == [absent.call_id]
    provider = OpenAIProvider(api_key="fixture", model="deepseek-v4-flash", base_url="https://example.invalid/v1")
    payload = provider._request_kwargs(messages=sent, tools=[ToolDefinition(t.tool_name, "", {}) for t in pair],
                                       model=None, temperature=None, max_tokens=None, extra={})
    assert "thinking" not in payload.get("extra_body", {})
    assert [m["reasoning_content"] for m in payload["messages"] if m["role"] == "assistant"] == ["Opaque fixture state"]
