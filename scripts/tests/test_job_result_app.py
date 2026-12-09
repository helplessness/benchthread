import asyncio
import json
from types import SimpleNamespace

import pytest

from tcode_agent.presentation.media import normalize_content_blocks
from tcode_agent.runtime.async_watcher import _build_continuation_payload
from tcode_agent.server import job_protocol


@pytest.mark.parametrize("broker,status,with_app,match,show", [
    ("tcode-local","completed",True,True,True),
    ("tcode-local","completed",False,True,False),
    ("other","completed",True,True,False),
    ("tcode-local","failed",True,True,False),
    ("tcode-local","completed",True,False,False),
])
def test_chat_app_requires_the_original_completed_receipt(tmp_path, broker, status, with_app, match, show):
    receipt = {"status":status,"validated":status == "completed","job_id":"job","target_result":{"text":"report"}}
    if with_app:
        receipt["result_app"] = {"tool":"get_report","server":"user-configured","uri":"ui://reports/chart"}
    payload = _build_continuation_payload(identifier="test",reg={"session_id":"s","workdir":str(tmp_path)},
        issue={"state":status,"workspace":{"job_ref":{"job_id":"job" if match else "other","broker":broker,"job_token":"secret"}}},
        result_output=json.dumps({"structuredContent":receipt}))
    blocks = normalize_content_blocks(payload["content_blocks"])
    assert bool(blocks) == show
    if show:
        assert blocks[0]["async_task"] == "test" and blocks[0]["tool_result"] == {"content":[]}
        assert "secret" not in json.dumps(blocks)


def test_result_app_budget_counts_utf8_and_stops_dumping_blocks(monkeypatch):
    uri = "ui://reports/chart"

    class Client:
        async def list_tools(self):
            return [SimpleNamespace(name="report", meta={"ui": {"resourceUri": uri}})]

    class Block:
        def __init__(self, text):
            self.text = text

        def model_dump(self, *, mode, by_alias):
            assert mode == "json" and by_alias
            return {"type": "text", "text": self.text}

    class UnvisitedBlock:
        def model_dump(self, **kwargs):
            pytest.fail("block after the size limit was materialized")

    result = SimpleNamespace(
        content=[Block("中文"), Block("😀")], structured_content={"rows": [1, 2]}, meta={"a": 1},
    )
    payload = {
        "content": [{"type": "text", "text": "中文"}, {"type": "text", "text": "😀"}],
        "structuredContent": result.structured_content, "_meta": result.meta,
    }
    limit = len(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode())
    monkeypatch.setattr(job_protocol, "MAX_APP_PAYLOAD_BYTES", limit)
    job = {"status": "completed"}
    asyncio.run(job_protocol.JobProtocol.capture_app(Client(), job, "report", result))
    assert job["app_payload"] == payload
    assert job["result_app"] == {"tool": "report", "uri": uri}

    monkeypatch.setattr(job_protocol, "MAX_APP_PAYLOAD_BYTES", limit - 1)
    result.content.append(UnvisitedBlock())
    job = {"status": "completed"}
    asyncio.run(job_protocol.JobProtocol.capture_app(Client(), job, "report", result))
    assert job == {"status": "completed"}

    result.structured_content = {"too_wide": "😀" * limit}
    result.content = [UnvisitedBlock()]
    asyncio.run(job_protocol.JobProtocol.capture_app(Client(), job, "report", result))
    assert job == {"status": "completed"}
