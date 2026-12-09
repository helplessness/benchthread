import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest


@pytest.mark.parametrize("scenario", [
    "approved", "different_route", "host_denied", "pending_review", "review_even_with_accepted_flag",
    "no_receipt", "deduped", "turn_guard_deduped",
])
def test_external_job_bridge_keeps_host_scoped_route(monkeypatch, tmp_path, scenario):
    from tcode_agent.governance import biosafety
    from tcode_agent.mcp import _proxy
    from tcode_agent.runtime.tool_bridge.tools import BridgeToolError, BridgeTools
    from tcode_agent.types import ToolResult

    target = ("simple-demo-mcp", "echo_text")
    bridge = BridgeTools(policy=NS(allows_job_tool=lambda server, tool: (server, tool) == target))
    context = NS(workdir=str(tmp_path), request_id="request", run_id="run", session_id="session",
                 agent_id="build", cancelled=asyncio.Event(), platform_tool_state={})
    args = {"target_server": target[0], "target_tool": target[1], "arguments": {"text": "fixture only"}}
    if scenario == "different_route":
        args["arguments"]["target_tool"] = "other_fixture_tool"
    guard = Mock(return_value=NS(allowed=scenario != "host_denied", reason="fixture denied"))
    receipts = {
        "pending_review": {"identifier": "REVIEW-fixture", "status": "pending_review", "human_review_required": True},
        "review_even_with_accepted_flag": {"identifier": "REVIEW-fixture", "accepted_async": True},
        "no_receipt": {"status": "queued", "accepted_async": True, "submit_proxy": "queued", "request_id": "client-request-fixture"},
        "deduped": {"identifier": "LOCAL-fixture", "status": "deduped", "submit_proxy": "queued"},
        "turn_guard_deduped": {"symphony_identifier": "LOCAL-fixture", "route_mode": "turn-guard-deduped", "status": "queued"},
    }
    metadata = receipts.get(scenario, {"identifier": "LOCAL-fixture", "accepted_async": True})
    queue = AsyncMock(return_value=ToolResult(title="fixture", output="fixture response", metadata=metadata))
    monkeypatch.setattr(biosafety, "evaluate_tool_call", guard)
    monkeypatch.setattr(_proxy, "proxy_submit_job", queue)
    if scenario in {"different_route", "host_denied"}:
        with pytest.raises(BridgeToolError) as failed:
            asyncio.run(bridge._submit_job(NS(context=context), args))
        assert failed.value.code == ("job_route_mismatch" if scenario == "different_route" else "job_safety_denied")
        queue.assert_not_awaited()
    else:
        result = asyncio.run(bridge._submit_job(NS(context=context), args))
        accepted = scenario in {"approved", "deduped", "turn_guard_deduped"}
        assert result["accepted"] is accepted
        assert result["local_acceptance_id"] == ("LOCAL-fixture" if accepted else "")
        if scenario == "pending_review":
            assert result["metadata"]["status"] == "pending_review"
            assert result["metadata"]["human_review_required"] is True
        if scenario in {"pending_review", "review_even_with_accepted_flag"}:
            assert result["metadata"]["review_identifier"] == "REVIEW-fixture"
        if scenario == "no_receipt":
            assert "提交状态待核对" in result["message"]
            assert result["metadata"]["status"] == "submission_unknown"
            assert "submit_proxy" not in result["metadata"]
        assert guard.call_args.kwargs["arguments"] == {"text": "fixture only"}
        queue.assert_awaited_once()
