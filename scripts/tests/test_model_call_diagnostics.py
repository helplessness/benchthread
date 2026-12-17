import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tcode_agent.harness import prompt_builder
from tcode_agent.providers.base import ChatResponse, ProviderConnectionError


@pytest.mark.parametrize("fails", [False, True])
def test_provider_call_records_local_counts_and_duration_without_transcript(monkeypatch, fails):
    ticks = iter((1_500_000, 18_500_000))
    monkeypatch.setattr(prompt_builder, "monotonic_ns", lambda: next(ticks))
    private = "not-for-diagnostics"
    response = ChatResponse(content=private, usage={
        "prompt_tokens": 900, "completion_tokens": 12, "total_tokens": 912,
        "unexpected_provider_field": private,
    })
    failure = ProviderConnectionError(private)
    chat = AsyncMock(return_value=response, side_effect=failure if fails else None)
    builder = prompt_builder.AgentPromptBuilder(SimpleNamespace(provider=SimpleNamespace(chat=chat)))
    builder._record_model_call = AsyncMock()

    if fails:
        with pytest.raises(ProviderConnectionError) as raised:
            asyncio.run(builder._provider_chat(messages=[private]))
        assert raised.value is failure
    else:
        assert asyncio.run(builder._provider_chat(messages=[private])) is response

    request, terminal = [call.args[0] for call in builder._record_model_call.await_args_list]
    assert request["call_id"] == terminal["call_id"]
    assert request["status"] == "requested" and "elapsed_ms" not in request
    assert terminal["elapsed_ms"] == 17 and private not in repr(terminal)
    if fails:
        assert terminal["status"] == "failed"
        assert terminal["error_type"] == "ProviderConnectionError" and "usage" not in terminal
    else:
        assert terminal["status"] == "completed"
        assert terminal["usage"] == {"prompt_tokens": 900, "completion_tokens": 12, "total_tokens": 912}
    chat.assert_awaited_once()


def test_background_model_calls_are_bounded_to_their_workspace(tmp_path, monkeypatch):
    from tcode_agent.runtime.model_calls import background_call_scope, background_model_calls
    from tcode_agent.session.manager import SessionManager

    monkeypatch.setattr(SessionManager, "get", AsyncMock(return_value=None))
    response = ChatResponse(content="private output", usage={"total_tokens": 12})

    async def run(job_id):
        provider = SimpleNamespace(chat=AsyncMock(return_value=response))
        agent = SimpleNamespace(provider=provider, session_id="transient-" + job_id)
        builder = prompt_builder.AgentPromptBuilder(agent)
        with background_model_calls(tmp_path / job_id, job_id):
            child = asyncio.create_task(builder._provider_chat(messages=["private input"]))
        assert background_call_scope() is None
        assert await child is response

    async def exercise():
        await asyncio.gather(run("one"), run("two"))

    asyncio.run(exercise())
    for job_id in ("one", "two"):
        raw = (tmp_path / job_id / "model_calls.jsonl").read_text(encoding="utf-8")
        assert "private" not in raw
        records = [json.loads(x) for x in raw.splitlines()]
        assert [r["status"] for r in records] == ["requested", "completed"]
        assert {r["job_id"] for r in records} == {job_id}
        assert records[1]["usage"]["total_tokens"] == 12
