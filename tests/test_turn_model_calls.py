import asyncio
import gzip
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from tcode_agent.harness.prompt_builder import AgentPromptBuilder
from tcode_agent.providers.base import ChatMessage
from tcode_agent.providers.openai import OpenAIProvider
from tcode_agent.runtime.model_calls import (
    observe_http_attempt, observe_model_response, observe_provider_call, turn_model_calls,
)
from tcode_agent.server import sessions_api
from tcode_agent.session.events import SessionEventStore
from tcode_agent.session.manager import SessionManager


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_real_sdk_retry_and_turn_ownership(tmp_path, monkeypatch):
    monkeypatch.setenv("TCODE_WORKDIR", str(tmp_path))
    monkeypatch.setattr(SessionManager, "_sessions", {})
    monkeypatch.setattr(SessionManager, "_loaded", True)
    monkeypatch.setattr("tcode_agent.server.workspace_scope.current_user_from_request",
                        lambda _: SimpleNamespace(tenant_id="team", user_id="alice"))
    owner = dict(tenant_id="team", user_id="alice", workspace_id="desk")
    session = await SessionManager.create(workdir=str(tmp_path), **owner)
    first = session.add_message("user", "first")
    second = session.add_message("user", "second")
    await SessionManager.update(session.id, messages=session.messages, **owner)
    requests = []

    def respond(request):
        requests.append(request.headers.get("x-stainless-retry-count"))
        if len(requests) == 1:
            return httpx.Response(429, json={"error": {"message": "busy"}}, headers={"retry-after-ms": "10"})
        return httpx.Response(200, json={"id": "demo", "model": "reported",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": "private-response"}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        provider = OpenAIProvider(api_key="fake-test-secret", model="requested", http_client=http, max_retries=1,
                                  api_mode="chat_completions", base_url="https://test.invalid")
        engine = SimpleNamespace(_active_guidance_turn_id=f"turn-{first.id}")
        builder = AgentPromptBuilder(SimpleNamespace(session_id=session.id, provider=provider, _engine=engine))
        for _ in range(2):
            await builder._provider_chat(messages=[ChatMessage(role="user", content="private-prompt")])
        engine._active_guidance_turn_id = f"turn-{second.id}"
        await builder._provider_chat(messages=[ChatMessage(role="user", content="next")])
    assert requests == ["0", "1", "0", "0"]

    app = FastAPI()
    app.include_router(sessions_api.router)
    path = f"/api/sessions/{session.id}/model-calls"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client:
        params = {"user_message_id": first.id, "workspace_id": "desk"}
        response = await client.get(path, params=params)
        assert response.status_code == 200
        calls = response.json()["calls"]
        assert [call["retry_count"] for call in calls] == [1, 0]
        assert [call["http_requests"] for call in calls] == [2, 1]
        assert all(0 <= call["first_response_ms"] <= call["elapsed_ms"] for call in calls)
        assert calls[0]["requested_model"] == "requested" and calls[0]["reported_model"] == "reported"
        assert all(item not in response.text for item in ("private-", "fake-test-secret", "test.invalid"))
        assert len((await client.get(path, params={**params, "user_message_id": second.id})).json()["calls"]) == 1
        assert (await client.get(path, params={**params, "user_message_id": "other"})).json()["calls"] == []
        assert (await client.get(path, params={**params, "workspace_id": "elsewhere"})).status_code == 404
        SessionEventStore.compact(session.id, snapshot={}, owner=owner)
        assert (await client.get(path, params=params)).json()["calls"] == calls
        monkeypatch.setattr("tcode_agent.server.workspace_scope.current_user_from_request",
                            lambda _: SimpleNamespace(tenant_id="team", user_id="bob"))
        assert (await client.get(path, params={**params, "user_id": "alice"})).status_code == 404


@pytest.mark.anyio
async def test_parallel_observations_do_not_share_retries_or_guess_unknowns():
    async def run(index):
        with observe_provider_call() as seen:
            observe_http_attempt(0)
            await asyncio.sleep(0)
            observe_http_attempt(index)
            if index is not None:
                observe_model_response()
                first = seen.first_response_ms
                await asyncio.sleep(0.003)
                observe_model_response()
                assert seen.first_response_ms == first
            return seen.metrics()
    a, b, c = await asyncio.gather(run(1), run(0), run(None))
    assert a["retry_count"] == 1 and b["retry_count"] == 0
    assert "retry_count" not in c and "first_response_ms" not in c


def test_archived_turn_reads_once_and_survives_search_page_limit(tmp_path, monkeypatch):
    monkeypatch.setenv("TCODE_WORKDIR", str(tmp_path))
    owner = dict(tenant_id="t", user_id="u", workspace_id="desk")
    events = [dict(event_type="model.call", payload=dict(
        session_id="long", call_id=str(i), turn_id="turn-message", elapsed_ms=i, status=status,
    )) for i in range(105) for status in ("requested", "completed")]
    SessionEventStore.append_batch(session_id="long", events=events, owner=owner)
    SessionEventStore.compact("long", snapshot={}, owner=owner)
    opened = []
    original = gzip.open

    def track(path, *args, **kwargs):
        opened.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(gzip, "open", track)
    result = turn_model_calls("long", "message", owner)
    assert [call["elapsed_ms"] for call in result] == list(range(105))
    assert len(opened) == 1
    assert not turn_model_calls("long", "message", {**owner, "user_id": "other"})


@pytest.mark.anyio
async def test_cancelled_and_unlinked_calls_do_not_leak_across_turns(monkeypatch):
    async def cancel():
        raise asyncio.CancelledError()

    owner = dict(tenant_id="t", user_id="u", workspace_id="w")
    events = []

    async def record(payload):
        events.append(dict(session_id="s", owner=owner, event_type="model.call", payload=payload))

    builder = AgentPromptBuilder(SimpleNamespace(session_id="s", provider=SimpleNamespace(chat=cancel),
        _engine=SimpleNamespace(_active_guidance_turn_id="turn-one")))
    monkeypatch.setattr(builder, "_record_model_call", record)
    monkeypatch.setattr(SessionEventStore, "list_by_type", lambda *_: events)
    with pytest.raises(asyncio.CancelledError):
        await builder._provider_chat()
    await record(dict(session_id="s", call_id="legacy", status="completed"))
    assert len(events) == 3
    [only] = turn_model_calls("s", "one", owner)
    assert only["status"] == "failed" and only["error_type"] == "CancelledError"
    assert only["first_response_ms"] is None and only["retry_count"] is None
    assert not turn_model_calls("s", "one", {**owner, "workspace_id": "other"})
    assert not turn_model_calls("s", "two", owner)
