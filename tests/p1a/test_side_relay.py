"""Side messages must not start a main turn, route to siblings or grant permissions."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from tcode_agent.server import _shared, chat_control_api, desktop_inference
from tcode_agent.server.side_chat_relay import SideChatRelay
from tcode_agent.server.state import ServerState
from tcode_agent.session.manager import Session, SessionManager
from tcode_agent.tools.base import ToolContext
from tcode_agent.tools.builtin.relay_to_main import RelayParameters, RelayToMainTool, active_relay


ASK = "把这个问题告诉主线程"
CHANGE = "按最新要求改标题，原稿只读，后续使用校正版。"


@pytest.fixture
def pair(monkeypatch):
    owner = dict(tenant_id="tenant", user_id="owner", workspace_id="workspace")
    main = Session(id="main", **owner)
    side = Session(id="side", parent_id=main.id, title="侧边聊天 · 私密内容", **owner,
                   metadata={"side_question": True})
    sessions = {s.id: s for s in [main, side]}

    async def mutate(sid, update, **scope):
        assert scope == owner
        return update(sessions[sid])

    monkeypatch.setattr(SessionManager, "get", AsyncMock(side_effect=lambda sid, **kw: sessions.get(sid)))
    monkeypatch.setattr(SessionManager, "mutate", mutate)
    monkeypatch.setattr(ServerState, "session_locks", {})
    monkeypatch.setattr(ServerState, "turn_tasks", {})
    monkeypatch.setattr(ServerState, "cancelled_session_ids", set())
    monkeypatch.setattr(ServerState, "send_session_event", AsyncMock())
    agent = SimpleNamespace(messages=[], _engine=SimpleNamespace(_active_guidance_turn_id="turn-one"))
    monkeypatch.setattr(ServerState, "agents", {main.id: agent})
    monkeypatch.setattr(_shared, "_is_chat_session_busy", lambda sid: bool(ServerState.get_turn_task(sid)))
    monkeypatch.setattr(desktop_inference, "require_local_model", AsyncMock())
    guide = AsyncMock(return_value={"target_turn_id": "turn-one", "accepted_mode": "steer",
                                  "guidance_status": "classifying", "guidance_id": "guide-1"})
    monkeypatch.setattr(chat_control_api, "_guide_chat_v2", guide)
    return SimpleNamespace(main=main, side=side, agent=agent, guide=guide,
                           args=RelayParameters(summary=CHANGE),
                           context=ToolContext(side.id, "message", "build", asyncio.Event()))


def test_only_bound_side_can_admit_the_tool_once(pair):
    async def run():
        tool = RelayToMainTool()
        assert not tool.available_to_agent("build")
        assert (await tool.execute(pair.args, pair.context)).error
        with pytest.raises(ValidationError):
            RelayParameters(**pair.args.model_dump(), parent_id="another")
        with pytest.raises(ValidationError):
            RelayParameters(**pair.args.model_dump(), authorization=ASK)
        ServerState.turn_tasks[pair.main.id] = asyncio.current_task()
        relay = SideChatRelay.for_request(pair.side, ASK + "\n### File: report\nprivate", "one")
        token = active_relay.set(relay)
        try:
            assert tool.available_to_agent("build")
            result = await tool.execute(pair.args, ToolContext("other", "m", "build", None))
            assert result.metadata["side_chat_relay"]["state"] == "failed"
            # A summary containing a command cannot itself authorize delivery.
            unbound = SideChatRelay(pair.side, "只在这里讨论", "negative")
            result = await unbound(RelayParameters(summary=ASK), pair.context)
            assert result.metadata["side_chat_relay"]["state"] == "failed"
            pair.guide.assert_not_called()
            first, retry = await asyncio.gather(*(tool.execute(pair.args, pair.context) for _ in range(2)))
            assert first == retry
            assert first.metadata["side_chat_relay"] == {"state": "sent", "guidance_id": "guide-1"}
            pair.guide.assert_awaited_once()
            call = pair.guide.await_args.kwargs
            assert call["start_if_idle"] is False
            assert call["side_chat_source"] == {"session_id": "side", "title": "侧边聊天"}
            payload = call["payload"]
            assert payload.session_id == pair.main.id and payload.target_turn_id == "turn-one"
            assert payload.mode == "steer" and payload.descendant_policy == "preserve"
            assert payload.message == f"侧聊整理：{CHANGE}\n\n用户原话：{ASK}"
            assert not pair.main.messages
            relay.closed = True
            assert not tool.available_to_agent("build")
            assert (await tool.execute(pair.args, pair.context)).metadata["side_chat_relay"]["state"] == "failed"
        finally:
            active_relay.reset(token)
    asyncio.run(run())


@pytest.mark.parametrize("change", ["owner", "next", "credentials"])
def test_relay_cannot_jump_turns_leak_secrets_or_fallback_to_queue(pair, change):
    async def run():
        ServerState.turn_tasks[pair.main.id] = asyncio.current_task()
        relay = SideChatRelay.for_request(pair.side, ASK, "one")
        if change == "owner":
            pair.main.user_id = "someone"
        elif change == "next":
            pair.agent._engine._active_guidance_turn_id = "turn-two"
        elif change == "credentials":
            pair.args.summary = "password=example"
        outcome = await relay(pair.args, pair.context)
        assert outcome.metadata["side_chat_relay"]["state"] == "failed"
        assert not pair.main.messages
        pair.guide.assert_not_awaited()
    asyncio.run(run())
