import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException

from scripts.tcode_agent_runner import _run_job_protocol_direct
from tcode_agent.mcp.manager_auto import MCPManager
from tcode_agent.runtime import async_watcher
from tcode_agent.runtime.job_input import decode_json_object
from tcode_agent.runtime.job_receipt import decode_job_receipt
from tcode_agent.server import _shared


def test_job_receipt_preserves_structured_plain_text_and_legacy_formats():
    receipt = {"job_id": "fixture", "status": "completed", "result": {"value": 1}}
    blocks = [{"type": "text", "text": "note"}, {"type": "text", "text": json.dumps(receipt)}]
    assert decode_job_receipt({"structuredContent": {}, "content": blocks}) == {}
    assert decode_job_receipt(receipt) == receipt
    assert decode_job_receipt({"content": blocks}) == receipt
    assert decode_job_receipt({"result": {"data": receipt}}, legacy_wrappers=True) == receipt
    assert decode_job_receipt({"data": receipt}, legacy_wrappers=True) == receipt
    for value in ("{broken}", '[1, 2]', "note {\"x\": 1}"):
        assert decode_json_object(value) == value
    assert decode_json_object(" {\"x\": 1} ") == {"x": 1}


def test_strict_job_object_accepts_unicode_padding_and_rejects_extra_content():
    padding = "\u2003\x1c\r\n" * 4096
    object_text = '{"job_id": "fixture", "detail": "}"}'
    assert decode_json_object(padding + object_text + padding) == {"job_id": "fixture", "detail": "}"}
    for text in (padding + "log", object_text + padding + "note", object_text + " {}", "{\u2003}"):
        assert decode_json_object(text) is text


@pytest.mark.parametrize("step", ["submit_job", "get_job_status", "collect_job_result"])
def test_direct_job_runner_stops_at_mcp_error_even_with_receipt_fields(tmp_path, monkeypatch, step):
    receipt = {"job_id": "fixture", "process_id": "process-fixture", "status": "completed"}
    calls = []

    async def call(server, tool, args):
        calls.append(tool)
        return {"isError": tool == step, "structuredContent": receipt}

    monkeypatch.setattr(MCPManager, "is_initialized", lambda: True)
    monkeypatch.setattr(MCPManager, "call_tool", call)
    monkeypatch.setattr(MCPManager, "close", AsyncMock())
    with pytest.raises(RuntimeError, match="MCP 工具错误"):
        asyncio.run(_run_job_protocol_direct(str(tmp_path), 'submit_job.input: {"timeout_seconds": 0}'))
    sequence = ["submit_job", "get_job_status", "collect_job_result"]
    assert calls == sequence[:sequence.index(step) + 1]


def test_resubmission_rejects_error_before_accepting_a_new_job_id(tmp_path, monkeypatch):
    lookup = AsyncMock(return_value=(
        {"submission": {"target_server": "fixture", "target_tool": "echo"}},
        {"workdir": str(tmp_path)},
    ))
    monkeypatch.setattr(_shared, "_load_job_workspace", lookup)
    monkeypatch.setattr(_shared, "_find_related_symphony_issue", lambda workspace: None)
    monkeypatch.setattr(_shared, "_normalize_lifecycle_status", lambda *args: "failed")
    monkeypatch.setattr(_shared, "_snapshot_job_state", lambda **kwargs: "")
    monkeypatch.setattr(_shared, "_build_resubmission_input", lambda **kwargs: {})
    monkeypatch.setattr(MCPManager, "initialize", AsyncMock())
    monkeypatch.setattr(MCPManager, "call_tool", AsyncMock(return_value={
        "isError": True, "structuredContent": {"job_id": "failed-call-id"},
    }))

    with pytest.raises(HTTPException) as error:
        asyncio.run(_shared._submit_job_action(job_id="old", action="retry"))
    assert error.value.status_code == 502
    lookup.assert_awaited_once_with("old")


@pytest.mark.parametrize("structured_available", [False, True])
def test_archived_collection_parses_text_only_when_needed(monkeypatch, structured_available):
    receipt = {"job_id": "fixture", "status": "completed", "artifacts": ["fixture.json"]}
    raw = {
        "structuredContent": receipt if structured_available else {"missing": "job_id"},
        "content": [{"type": "text", "text": "legacy note\n" + json.dumps(receipt)}],
    }
    text = Mock(wraps=async_watcher._content_text)
    monkeypatch.setattr(async_watcher, "_content_text", text)
    collected, result, artifacts = async_watcher._result_payload_for_summary(
        reg={}, issue={}, result_output=json.dumps(raw),
    )
    assert result == collected == receipt
    assert artifacts == ["fixture.json"]
    assert text.call_count == (0 if structured_available else 1)
