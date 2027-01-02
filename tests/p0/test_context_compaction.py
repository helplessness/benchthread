"""Live context, visible transcript and session usage have different lifetimes."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from tcode_agent.context.builder import ModelContextBuilder, ModelContextPolicy
from tcode_agent.context.engine import get_default_context_engine
from tcode_agent.providers.base import ChatResponse
from tcode_agent.server import sessions_api as api
from tcode_agent.server.session_presenter import serialize_runtime_messages
from tcode_agent.session import SessionEventStore as Events, SessionManager as Manager
from tcode_agent.session.compaction import SessionCompaction
from tcode_agent.session.event_archive import EventArchiveStore
from tcode_agent.session.usage import session_own_usage
from tcode_agent.session.usage_activity import build_usage_activity
from tcode_agent.types import Message, Usage


@pytest.fixture
def model(station, monkeypatch):
    station.mkdir()
    monkeypatch.chdir(station)
    monkeypatch.setattr(Manager, "_sessions", {})
    monkeypatch.setattr(Manager, "_lock", None)
    monkeypatch.setattr(Manager, "_loaded", False)
    monkeypatch.setattr(SessionCompaction, "_emit_lifecycle", AsyncMock())
    monkeypatch.setattr("tcode_agent.session.compaction.LearningManager.flush_before_compaction", Mock())
    provider = SimpleNamespace(
        context_window=6000, model_ref="local:test",
        chat=AsyncMock(return_value=ChatResponse("保留进度", usage={"input_tokens": 20, "output_tokens": 5})),
    )
    monkeypatch.setattr("tcode_agent.providers.create_provider", lambda **_: provider)
    return provider


def owner():
    return api._session_owner_kwargs(api._workspace_context_from_request(), include_workspace=True)


async def seed(station, count=12):
    work = station / "project"
    work.mkdir()
    session = await Manager.create(session_id="trial", title="测试", workdir=str(work), **owner())
    history = [
        Message("assistant", f"原始回复{i} " + "x" * 4000, id=f"m{i}", usage=Usage(10, 2, 12))
        if i % 2 else Message("user", f"保留约束{i}。", id=f"m{i}")
        for i in range(count)
    ]
    await Manager.update(session.id, messages=history)
    return await Manager.get(session.id)


def pairs(messages):
    return [(m.id, m.content) for m in messages]


def test_repeated_compaction_keeps_transcript_directives_and_usage(station, model):
    async def run():
        session = await seed(station)
        expected = pairs(session.messages)
        phase = AsyncMock()
        engine = get_default_context_engine()
        for cycle in range(1, 4):
            result = await engine.maybe_compact(session=session, provider=model, on_start=phase)
            assert result.status == "success" and result.tokens_saved > 0
            assert result.receipt["trigger"] == "pressure"
            assert phase.await_count == cycle
            Manager.clear_projection_cache()
            session = await Manager.get("trial")
            visible = Manager.visible_messages(session)
            assert pairs(visible) == expected
            assert [m["message_id"] for m in serialize_runtime_messages(session)] == [m.id for m in visible]
            assert session.compaction_count == session.metadata["context_generation"] == cycle
            assert sum(1 for m in session.messages if m.summary) == 1
            assert len(session.metadata["context_compactions"]) == cycle
            assert session_own_usage(session)["total_tokens"] == 72 + 25 * cycle
            day = datetime.now(timezone.utc).date().isoformat()
            activity = build_usage_activity([Events.path_for("trial")], 0, today=day)
            assert sum(d["total_tokens"] for d in activity["days"]) == 72 + 25 * cycle
            for activation in (1, 100000):
                assembly = ModelContextBuilder(ModelContextPolicy(activation_tokens=activation)).build(session.messages)
                assert "保留约束0" in assembly.checkpoint_context and "保留约束10" in assembly.checkpoint_context
                assert any(m.summary for m in assembly.messages)
            if cycle == 3:
                break
            for role, content in (("user", "补充要求"), ("assistant", "新内容" * 1800)):
                msg = Message(role, content, id=f"{role}-{cycle}")
                expected.append((msg.id, msg.content))
                await Manager.update("trial", messages=[*session.messages, msg])
                session = await Manager.get("trial")
                line = Events.path_for("trial").read_bytes().splitlines()[-1]
                payload = json.loads(line)["payload"]
                assert "display_messages" not in payload and "display_messages" not in payload["fields"]
                if role == "user":
                    assert len(line) < 4000
        assert "保留进度" in model.chat.await_args.kwargs["messages"][0].content
        assert "保留约束0" in model.chat.await_args.kwargs["messages"][0].content
        assert EventArchiveStore.original_session_messages("trial", owner={**owner(), "user_id": "other"}) == []
        history = EventArchiveStore.original_session_messages("trial", owner=owner())
        assert [(item["id"], item["content"]) for item in history] == expected
    asyncio.run(run())
