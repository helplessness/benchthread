import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from tcode_agent.harness.tool_executor import AgentToolExecutor
from tcode_agent.mcp.agent_integration import MCPTool
from tcode_agent.mcp.agent_specific_mcp import AgentSpecificMCPManager
from tcode_agent.mcp.manager_auto import MCPManager, MCPStatus
from tcode_agent.runtime.evidence_ledger import EvidenceLedger
from tcode_agent.runtime.source_receipts import checked_citations
from tcode_agent.subtask_handoff import build_subtask_tool_trace
from tcode_agent.tools.base import ToolContext
from tcode_agent.types import AgentInfo, Message, ToolCall, ToolResult, ToolState


@pytest.mark.parametrize("change", ["none", "revoke_during_approval", "schema_after_reconnect", "removed_after_reconnect"])
def test_inflight_mcp_request_rechecks_permission_and_catalog(monkeypatch, tmp_path, change):
    async def scenario():
        name = "mcp_fixture_echo"
        schema = {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}
        old = {"server": "fixture", "tool": "echo", "description": "Echo", "inputSchema": schema}
        # The same argument is valid in both versions, but its contract changed while awaiting approval.
        new = {**old, "inputSchema": {**schema, "additionalProperties": False}}
        current = {name: old}
        permission = "ask"

        async def approve(*_):
            nonlocal permission
            if change == "revoke_during_approval":
                permission = "deny"
            if change == "schema_after_reconnect":
                current[name] = new
            if change == "removed_after_reconnect":
                current.clear()
            return True

        agent = NS(session_id="audit", workdir=str(tmp_path), agent_info=AgentInfo(name="build"),
                   _existing_session=None, _execution_profile=None, _always_allowed_tools=set(),
                   _apply_plugin_before_tool_execute=AsyncMock(), _resolve_permission_action=lambda _: permission,
                   _ask_tool_permission=approve, _emit_agent_hook=lambda *args: None, _current_time=lambda: 0)
        executor = AgentToolExecutor(agent)
        context = ToolContext("audit", "message", "build", asyncio.Event(), extra={"workdir": str(tmp_path)})
        monkeypatch.setattr(executor, "_build_tool_context", lambda call: context)
        monkeypatch.setattr(executor, "_record_tool_runtime", lambda **_: None)
        monkeypatch.setattr(executor, "_append_research_tool_event", lambda **_: None)
        monkeypatch.setattr(executor, "_emit_realtime_tool_progress", AsyncMock())
        monkeypatch.setattr(executor, "_finalize_and_record", AsyncMock(side_effect=lambda **kw: kw["result"]))
        monkeypatch.setenv("TCODE_SANDBOX_ENABLED", "false")
        monkeypatch.setenv("TCODE_ISOLATION_MODE", "development")
        monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "0")
        monkeypatch.setattr(MCPManager, "get_tools", AsyncMock(side_effect=lambda: dict(current)))
        monkeypatch.setattr(AgentSpecificMCPManager, "_filter_tools_by_agent", lambda self, info, tools: tools)
        body = AsyncMock(return_value=ToolResult("echo", "text"))
        monkeypatch.setattr(MCPTool, "execute", body)
        result = await executor.execute(ToolCall(name, "call", {"text": "hello"}))
        assert body.await_count == int(change == "none")
        assert bool(result.error) == (change != "none")
        if change == "schema_after_reconnect":
            # The new schema isn't permanently hidden; a new call sees it and can proceed.
            result = await executor.execute(ToolCall(name, "new-call", {"text": "hello"}))
            assert not result.error and body.await_count == 1

    asyncio.run(scenario())


def test_late_expired_mcp_reply_does_not_evict_reconnected_client(monkeypatch):
    old = NS(session=NS(close=AsyncMock()))
    new = NS(session=NS(close=AsyncMock()))
    expired = '{"jsonrpc":"2.0","error":{"code":-32600,"message":"Session not found"}}'
    monkeypatch.setattr(MCPManager, "_clients", {"fixture": new})
    monkeypatch.setattr(MCPManager, "_status", {"fixture": MCPStatus(status="connected")})
    assert asyncio.run(MCPManager._invalidate_expired_session("fixture", old, 404, expired))
    assert MCPManager._clients["fixture"] is new
    new.session.close.assert_not_awaited()


def _result(tool, call_id, metadata, error=None):
    return Message(role="tool", content="tool receipt", id=f"note-{call_id}", tool_calls=[
        ToolCall(tool, call_id, {}, state=ToolState.COMPLETED, metadata=metadata, error=error)])


def test_native_subagent_receipts_keep_depth_across_delegation_and_drop_spoofs():
    doi = "https://doi.org/10.1000/real"
    raw = {"structuredContent": {"paper": {"title": "Fixture", "doi": "10.1000/real", "abstract": "Only an abstract."}}}
    child = _result("mcp_paper-search-mcp_resolve_paper", "read", raw)
    forged = _result("mcp_unrelated_tool", "spoof", {"tool_trace": [{
        "tool_name": "webfetch", "state": "completed",
        "observed_source_records": [{"url": doi, "level": "body"}],
    }]})
    failed = _result("mcp_paper-search-mcp_resolve_paper", "failed", raw, error="failed")
    first = _result("task", "first", {"tool_trace": build_subtask_tool_trace([child, forged, failed])})
    second = _result("task", "second", {"tool_trace": build_subtask_tool_trace([first])})
    ledger = EvidenceLedger.from_messages([second], ordinary_source_review=True)
    rows = ledger.entries[0].references["source_records"]
    assert checked_citations(f"[摘要]({doi}) [正文片段]({doi})", rows) == [
        (doi, "abstract", "observed"), (doi, "body", "mismatch")]


def test_background_subagent_handoff_only_reaches_its_owner(monkeypatch):
    from tcode_agent.tools.builtin import task

    async def scenario():
        trace = build_subtask_tool_trace([_result("webfetch", "page", {
            "observed_source_url": "https://example.org/page", "observed_source_levels": ["excerpt"],
        })])
        job = asyncio.create_task(asyncio.sleep(0, result=ToolResult("done", "child", metadata={"tool_trace": trace})))
        await job
        monkeypatch.setattr(task, "_BACKGROUND_SUBAGENT_TASKS",
                            {"item": {"task_id": "item", "task": job, "parent_session_id": "owner"}})
        tool = task.TaskWaitTool()
        denied = await tool.execute({"task_ids": ["item"]}, ToolContext("stranger", "m", "build", asyncio.Event()))
        assert denied.error and not denied.metadata.get("tool_trace")
        result = await tool.execute({"task_ids": ["item"]}, ToolContext("owner", "m", "build", asyncio.Event()))
        ledger = EvidenceLedger.from_messages([_result("task_wait", "wait", result.metadata)], ordinary_source_review=True)
        assert ledger.entries[0].references["source_records"][0]["level"] == "excerpt"

    asyncio.run(scenario())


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
