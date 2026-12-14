import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from tcode_agent.server import sessions_api
from tcode_agent.session.manager import Session, SessionManager
from tcode_agent.types import Message


@pytest.fixture
def predictions(monkeypatch):
    session = Session(id="chat", tenant_id="tenant", user_id="owner", workspace_id="workspace", messages=[
        Message(role="user", content="只分析，暂时不要改。\n\n### File: notes.txt\n\nattachment contents", id="user"),
        Message(role="tool", content="tool output", id="tool"),
        Message(role="assistant", content="private context", id="private", metadata={"internal": True}),
        Message(role="assistant", content="可以先分析改动范围。", id="reply",
                metadata={"completed_at": 123, "source_runtime_id": "tcode-native"}),
    ])

    async def owned_session(session_id, **owner):
        if owner == {"tenant_id": "tenant", "user_id": "owner"} and session_id == session.id:
            return session

    monkeypatch.setattr(SessionManager, "get", owned_session)
    monkeypatch.setattr(sessions_api.harness_api, "harness_projection_for_session", lambda _: {"runtime_id": "tcode-native"})
    monkeypatch.setattr(sessions_api.ServerState, "sessions", {"chat": {"tenant_id": "tenant", "user_id": "owner"}})
    source = SimpleNamespace(chat=AsyncMock(), close=AsyncMock())
    monkeypatch.setattr(sessions_api.ServerState, "agents", {"chat": SimpleNamespace(provider=source)})
    cloned = SimpleNamespace(chat=AsyncMock(), close=AsyncMock())
    monkeypatch.setattr(sessions_api, "clone_provider", Mock(return_value=cloned))
    app = FastAPI()
    app.include_router(sessions_api.router)

    def request(message_id="reply", user="owner"):
        return TestClient(app).post(
            "/api/sessions/chat/composer-prediction", json={"message_id": message_id},
            headers={"x-tcode-tenant-id": "tenant", "x-tcode-user-id": user},
        )

    return session, source, cloned, request


def test_prediction_uses_only_conversation_text_and_a_separate_toolless_model_call(predictions):
    session, source, cloned, request = predictions
    original_messages = list(session.messages)
    cloned.chat.return_value = SimpleNamespace(content='{"suggestion":"先列一下最小改动范围。"}')
    response = request()
    assert response.status_code == 200
    assert response.json() == {"suggestion": "先列一下最小改动范围。"}
    messages, = cloned.chat.call_args.args
    assert json.loads(messages[1].content) == [
        {"role": "user", "content": "只分析，暂时不要改。"},
        {"role": "assistant", "content": "可以先分析改动范围。"},
    ]
    assert cloned.chat.call_args.kwargs["tools"] is None
    cloned.close.assert_awaited_once()
    source.chat.assert_not_called()
    source.close.assert_not_called()
    assert session.messages == original_messages


def test_prediction_skips_unauthorized_and_stale_replies(predictions):
    session, _, cloned, request = predictions
    assert request(user="another-user").status_code == 404
    assert request(message_id="private").json() == {"suggestion": None}
    session.messages.append(Message(role="user", content="换个话题", id="new"))
    assert request().json() == {"suggestion": None}
    cloned.chat.assert_not_called()


@pytest.mark.parametrize("content", [
    '{"suggestion": null}', 'not JSON', '{"suggestion":"/compact"}', '{"suggestion":"分两\\n行"}',
])
def test_invalid_or_absent_prediction_leaves_the_composer_empty(predictions, content):
    _, _, cloned, request = predictions
    cloned.chat.return_value = SimpleNamespace(content=content)
    assert request().json() == {"suggestion": None}
    cloned.close.assert_awaited_once()
