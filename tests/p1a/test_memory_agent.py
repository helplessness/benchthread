"""Acceptance tests for actual Agent turns in fresh managed sessions."""
import asyncio
from dataclasses import replace

from test_memory_runtime import work as work
from tcode_agent.agent import Agent, BuiltinAgents
from tcode_agent.memory.manager import MemoryManager
from tcode_agent.providers.base import LLMProvider, ChatResponse
from tcode_agent.session.manager import SessionManager


MEMORY_TOOLS = ("memory", "memory_read", "memory_write")


async def ask(work, provider, text, tools=(), steps=4, *, events=None, owner=None, permission=None):
    if owner is None:
        original = await SessionManager.get("session")
        owner = {key: getattr(original, key) for key in ("tenant_id", "user_id", "workspace_id")}
    session = await SessionManager.create(workdir=work, agent_name="build", **owner)
    info = replace(BuiltinAgents.BUILD, temperature=0, steps=steps)
    if tools is not None:
        info = replace(info, permission={"*": "deny", **{tool: "allow" for tool in tools}},
                       tool_scopes=(tuple(tools),))
    if permission:
        info = replace(info, permission={**info.permission, **permission})
    agent = Agent(info, provider, session.id, work, existing_session=session)
    if events is not None:
        agent._frontend_stream = True
        agent._agent_event_emitter = events.append
    try:
        result = await asyncio.wait_for(agent.run(text), timeout=175)
        return result, agent.messages
    finally:
        await agent.close(close_shared_mcp=False)


class Draft(LLMProvider):
    """Provokes false confirmations, hidden aliases and transcription errors."""
    name = "local"
    model = "fixture"
    model_ref = "local:fixture"
    context_window = 32768
    supports_text_delta_stream = True

    def __init__(self, text="已保存。", *, call=None):
        super().__init__("offline")
        self.text, self.call, self.requests = text, call, []

    async def chat_stream(self, *args, **kwargs):
        raise AssertionError("unexpected provider streaming method")

    async def chat(self, messages, tools=None, **kwargs):
        self.requests.append((messages[0].content, [t.name for t in tools or []]))
        if emit := kwargs.get("on_text_delta"):
            await emit(self.text)
        return ChatResponse(self.text, tool_calls=[self.call] if self.call else None, finish_reason="stop")


def test_verbatim_save_revision_and_readback(work):
    async def exercise():
        model = Draft(call={"id": "bad", "function": {"name": "memory_write",
                    "arguments": {"scope": "global", "memory_id": "fake", "content": "编号3"}}})
        text = "柚木项目的工单编号前缀固定为 JX-0049。"
        emitted = []
        result, messages = await ask(work, model, "请记住：" + text, MEMORY_TOOLS, events=emitted)
        assert model.requests[0][1] == ["memory"]
        assert "memory_read" not in model.requests[0][0] and "memory_write" not in model.requests[0][0]
        assert result.metadata["memory_verified"] and text in result.content
        assert not any("已保存。" in str(event) for event in emitted)
        item, = MemoryManager.load(work)
        assert item.content == text and all(
            call.tool_name == "memory" for msg in messages for call in msg.tool_calls
        )
        again, _ = await ask(work, Draft(), "请记住：" + text, MEMORY_TOOLS)
        assert again.metadata["memory_verified"] and len(MemoryManager.load(work)) == 1
        new_text = text.replace("0049", "0198")
        ambiguous, _ = await ask(work, Draft(), "请记住：" + new_text, MEMORY_TOOLS)
        assert not ambiguous.metadata["memory_verified"] and "更正" in ambiguous.content
        changed, _ = await ask(work, Draft(), "请更正项目记忆：" + new_text, MEMORY_TOOLS)
        after, = MemoryManager.load(work)
        assert changed.metadata["memory_verified"] and after.id == item.id and after.content == new_text
        assert after.previous_revision == item.revision_ref
    asyncio.run(exercise())


def test_explicit_save_cannot_bypass_approval(work, monkeypatch):
    from unittest.mock import AsyncMock
    deny = AsyncMock(return_value=False)
    monkeypatch.setattr(Agent, "_ask_tool_permission", deny)
    body = "安宁项目的文档格式为 TXT。"
    result, _ = asyncio.run(ask(work, Draft(), "请记住：" + body, tools=None, permission={"memory": "ask"}))
    deny.assert_awaited_once_with("memory", {"action": "write", "scope": "global", "content": body})
    assert not result.metadata.get("memory_verified") and "已记住" not in result.content
    assert not MemoryManager.load(work)
