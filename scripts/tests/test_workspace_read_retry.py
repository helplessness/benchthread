"""A file created after a failed read is a new observation, subject to the original permissions."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tcode_agent.agent.agent import Agent
from tcode_agent.guard.outcome_guard import OutcomeValidationResult
from tcode_agent.harness.engine import AgentHarnessEngine
from tcode_agent.session.manager import SessionManager
from tcode_agent.task.outcome_planner import OutcomeContractPlanner
from tcode_agent.types import AgentInfo, Message, ToolCall, ToolState


def attempt(name, identifier, path="out.json", *, error=False, **meta):
    return ToolCall(name, identifier, {"filePath": str(path)}, metadata=meta,
                    state=ToolState.ERROR if error else ToolState.COMPLETED,
                    error="not found" if error else "", output="" if error else "ok")


def engine(tmp_path, *history):
    app = object.__new__(AgentHarnessEngine)
    app.agent = SimpleNamespace(workdir=str(tmp_path), messages=[Message("tool", "receipt", [t]) for t in history])
    return app


@pytest.mark.parametrize("tool", ["write", "edit", "multiedit"])
@pytest.mark.parametrize("path", ["absolute", "relative", "sandbox"])
def test_same_file_new_revision_allows_a_normal_read_without_retry_review(tmp_path, monkeypatch, tool, path):
    reviewer = AsyncMock(side_effect=AssertionError("no retry model should run"))
    monkeypatch.setattr("tcode_agent.review.loop.run_tool_retry_review", reviewer)
    old = attempt("read", "before", error=True)
    name = {"absolute": tmp_path / "out.json", "relative": "./out.json", "sandbox": "/workspace/out.json"}[path]
    change = attempt(tool, "new", name, **({"sandbox": True, "host_path": str(tmp_path / "out.json"),
                                           "container_path": name} if path == "sandbox" else {}))
    obj = engine(tmp_path, old, change)
    retry = attempt("read", "after")
    output = asyncio.run(obj._maybe_intercept_duplicate_tool_retry(
        user_message="写完后读回", tool_call=retry, turn_start_index=0))
    assert output is None
    reviewer.assert_not_awaited()
    failed_again = attempt("read", "missing", error=True)
    obj.agent.messages.append(Message("tool", "missing", [failed_again]))
    assert obj._matching_failed_tool_calls(retry, turn_start_index=0) == [failed_again]


@pytest.mark.parametrize("change", [
    attempt("write", "error", error=True), attempt("write", "other", "dir/out.json"),
    attempt("edit", "traversal", "dir/../out.json"), attempt("edit", "outside", "/other/out.json"),
    attempt("write", "unbound", "/workspace/out.json"), attempt("write", "virtual", synthetic=True),
    attempt("write", "prompted", execution_skipped=True), attempt("edit", "queued", accepted_async=True),
    attempt("edit", "failed", exit_code=1), attempt("write", "denied", permission_denied=True),
    attempt("write", "alias", sandbox=True, host_path="/other/out.json", container_path="/workspace/out.json"),
    attempt("write", "external", external_directory=True), attempt("list", "list"),
])
def test_unrelated_or_untrusted_writes_leave_repeat_protection_in_place(tmp_path, change):
    old = attempt("read", "before", error=True)
    obj = engine(tmp_path, old, change)
    assert obj._matching_failed_tool_calls(attempt("read", "retry"), turn_start_index=0) == [old]


def test_skipped_or_denied_reads_do_not_become_new_attempts(tmp_path):
    old = attempt("read", "denied", error=True, permission_denied=True)
    obj = engine(tmp_path, old, attempt("write", "made"))
    assert obj._matching_failed_tool_calls(attempt("read", "new"), turn_start_index=0) == [old]
    assert not obj._matching_failed_tool_calls(attempt("read", "other_turn"), turn_start_index=1)


@pytest.mark.parametrize("variant", [
    "recovered", "no_write", "denied", "other_path", "failed_write", "skipped_write", "partial",
    "no_readback", "other_failure", "duplicate_id", "misordered", "untrusted", "chat", "unnamed",
])
def test_only_the_recovered_named_file_is_shown_as_readback(tmp_path, variant):
    from tcode_agent.runtime.evidence_ledger import EvidenceLedger
    from tcode_agent.runtime.goal_evidence import attach_ordinary_reads

    first = attempt("read", "before", error=True, permission_denied=variant == "denied")
    write = attempt("write", "save", "elsewhere.json" if variant == "other_path" else "out.json",
                    error=variant == "failed_write", execution_skipped=variant == "skipped_write")
    if variant == "untrusted":
        write.metadata["host_path"] = "/other/out.json"
    final = attempt("read", "before" if variant == "duplicate_id" else "after", totalLinesKnown=True,
                    hasMore=variant == "partial")
    history = [attempt("read", "source", "data.csv", totalLinesKnown=True), first, write, final]
    if variant == "no_write":
        history.remove(write)
    elif variant == "no_readback":
        history.remove(final)
    elif variant == "misordered":
        history[-2:] = [final, write]
    elif variant == "other_failure":
        history.insert(1, attempt("read", "missing", "missing.txt", error=True))
    objective = "从 data.csv 提取数量" + ("" if variant == "unnamed" else "写入 out.json，读回核对")
    messages = [Message("user", objective), *(Message("tool", c.output, [c]) for c in history)]
    ledger = EvidenceLedger.from_messages(messages)
    attach_ordinary_reads(ledger, messages, tmp_path, file_delivery=variant != "chat")
    named = {e.call_id: e.references["requested_read"] for e in ledger.entries if "requested_read" in e.references}
    assert named == ({"source": "data.csv", "after": "out.json"} if variant == "recovered" else {})


@pytest.mark.parametrize("blocked", [False, True])
def test_blocked_delivery_is_not_successful_even_if_summary_is_correct(monkeypatch, tmp_path, blocked):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TCODE_WORKDIR", str(tmp_path))
    monkeypatch.setenv("TCODE_CONFIG_ROOT", str(tmp_path))
    monkeypatch.setattr(SessionManager, "_sessions", {})
    monkeypatch.setattr(SessionManager, "_lock", None)
    monkeypatch.setattr("tcode_agent.guard.outcome_guard_enabled", lambda: True)
    monkeypatch.setattr("tcode_agent.runtime.proof_pack.proof_pack_enabled", lambda: False)
    monkeypatch.setattr("tcode_agent.server.auth.session_result_verification_settings",
                        AsyncMock(return_value={"enabled": True, "mode": "standard"}))
    optimistic = OutcomeValidationResult(verdict="pass", verification_status="VERIFIED",
                                         goal_status="SATISFIED", confidence=.98)
    monkeypatch.setattr("tcode_agent.guard.validate_outcome", AsyncMock(return_value=optimistic))

    async def run():
        session = await SessionManager.create(workdir=str(tmp_path), agent_name="build")
        agent = Agent(AgentInfo(name="build"), SimpleNamespace(name="fixture"), session.id, str(tmp_path))
        request = "将结果写入 out.json 并读回核对"
        agent.messages[:] = [Message("user", request)]
        contract = OutcomeContractPlanner.plan(request, workspace_root=str(tmp_path)).contract
        result = await agent._engine._validate_outcome_candidate(
            "已保存文件", contract=contract, turn_start_index=0, repair_attempt=0, terminal_blocked=blocked)
        assert result.verification_status == ("PARTIAL" if blocked else "VERIFIED")
        assert agent._last_outcome_validation["verification_status"] == result.verification_status
        if blocked:
            assert result.confidence <= .69 and result.goal_status != "SATISFIED"

    asyncio.run(run())
