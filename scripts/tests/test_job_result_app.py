import json

import pytest

from tcode_agent.presentation.media import normalize_content_blocks
from tcode_agent.runtime.async_watcher import _build_continuation_payload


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
