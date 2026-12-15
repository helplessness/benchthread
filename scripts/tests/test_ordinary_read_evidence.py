"""Ordinary chat and goal chat must both show the verifier the full, explicitly requested local inputs."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tcode_agent.agent.agent import Agent
from tcode_agent.guard.outcome_guard import OutcomeValidationResult
from tcode_agent.session.manager import SessionManager
from tcode_agent.task.outcome_contract import OutcomeContract
from tcode_agent.task.outcome_planner import OutcomeContractPlanner
from tcode_agent.types import AgentInfo, Message, ToolCall, ToolState


@pytest.mark.parametrize("case", [
    "artifact", "artifact_repair", "artifact_skipped", "artifact_guidance", "artifact_unrelated", "artifact_truncated",
    "local", "implicit_chat", "json", "json_extra", "repair", "skipped", "attachment", "superseded", "guidance",
    "read_only_not_requested", "older", "unrelated", "internal", "mixed", "image", "oversized", "foreign_context",
])
def test_ordinary_verifier_only_visits_current_bounded_reads(monkeypatch, tmp_path, case):
    monkeypatch.chdir(tmp_path)
    for key in ("WORKDIR", "CONFIG_ROOT"):
        monkeypatch.setenv("TCODE_" + key, str(tmp_path))
    monkeypatch.setattr(SessionManager, "_sessions", {})
    monkeypatch.setattr(SessionManager, "_lock", None)
    monkeypatch.setattr("tcode_agent.guard.outcome_guard_enabled", lambda: True)
    monkeypatch.setattr("tcode_agent.runtime.proof_pack.proof_pack_enabled", lambda: False)
    monkeypatch.setattr("tcode_agent.server.auth.session_result_verification_settings",
                        AsyncMock(return_value={"enabled": True, "mode": "standard"}))
    question = "只读 rows.txt 和 active.txt，核对后在聊天中给个数。"
    if case == "implicit_chat":
        question = "只读 rows.txt 和 active.txt，核对后给个数。"
    if case == "read_only_not_requested":
        question = question.replace("只读", "修改")
    prompt = Message("user", question, id="actual", metadata={})
    artifact = case.startswith("artifact")
    if artifact:
        question = prompt.content = "先读 rows.txt 和 active.txt，写入 totals.csv 并读回。"
    structured = case.startswith("json")
    if structured:
        question = prompt.content = "只读 rows.txt 和 active.txt，返回一个 JSON 对象。"
    if case == "image":
        prompt.input_images = ["image"]
    if case == "foreign_context":
        prompt.metadata = {"wiki_context": "unexpected"}
    if case in {"internal", "superseded", "attachment"}:
        prompt.metadata = {
            "internal": {"internal": True}, "superseded": {"superseded_by_guidance": "later"},
            "attachment": {"files": ["prior.csv"]},
        }[case]

    def file(name, ref, value):
        call = ToolCall("read", ref, {"filePath": name}, state=ToolState.COMPLETED,
                        metadata={"totalLinesKnown": True}, output=value)
        return Message("tool", value, [call])

    # The short input has no overlapping searchable word. The other source
    # exceeds the generic preview but fits the bounded material allowance.
    tiny = file("active.txt", "b", "1: k")
    long = file("rows.txt", "a", "1: " + ("x" * (12500 if case == "oversized" else 1500)) + "\n2: tail")
    if case == "artifact_truncated":
        tiny.tool_calls[0].metadata["truncated"] = True
    if case in {"skipped", "artifact_skipped"}:
        tiny.tool_calls[0].metadata["execution_skipped"] = True
    notices = []
    if artifact:
        notices.extend([
            Message("tool", "done", [ToolCall("write", "c", {"filePath": "totals.csv"}, state=ToolState.COMPLETED)]),
            file("totals.csv", "d", "1: 3"),
        ])
    if case in {"repair", "artifact_repair"}:
        notice = Message("user", "[OUTCOME VALIDATION REPAIR]\ncheck", metadata={"internal": True, "purpose": "outcome_repair"})
        notice._internal = True
        notices.append(notice)
    if case in {"guidance", "artifact_guidance"}:
        notices.append(Message("user", "changed", metadata={"guidance": {"mode": "queue"}}))
    if case == "mixed":
        notices.append(Message("tool", "done", [ToolCall("edit", "c", {}, state=ToolState.COMPLETED)]))
    if case in {"unrelated", "artifact_unrelated", "json_extra"}:
        notices.append(file("other.txt", "other", "not requested"))

    captured = []

    async def inspect(candidate, contract, ledger, **kwargs):
        assert ledger.ordinary_source_review is not (artifact or structured)
        captured.append(ledger.slice_for_contract(contract, candidate))
        return OutcomeValidationResult(verdict="pass", verification_status="VERIFIED", goal_status="SATISFIED")

    monkeypatch.setattr("tcode_agent.guard.validate_outcome", inspect)

    async def run():
        session = await SessionManager.create(workdir=str(tmp_path), agent_name="build")
        agent = Agent(AgentInfo(name="build"), SimpleNamespace(name="fixture"), session.id, str(tmp_path))
        agent.messages[:] = [file("prior.csv", "earlier", "private"), prompt, long, tiny, *notices]
        if case == "older":
            agent.messages[:] = [tiny, prompt, long]
        contract = (OutcomeContractPlanner.plan(question, workspace_root=str(tmp_path)).contract
                    if artifact or structured else OutcomeContract.compile(question))
        await agent._engine._validate_outcome_candidate(
            "count: 1", contract=contract, turn_start_index=1,
            repair_attempt=int(case.endswith("repair")),
        )

    asyncio.run(run())
    view, = captured
    assert all(e["call_id"] != "earlier" for e in view["entries"])
    named = {e["references"]["requested_read"]: e["content_preview"] for e in view["entries"]
             if "requested_read" in e["references"]}
    expected = {"rows.txt": long.content, "active.txt": tiny.content}
    if case in {"artifact", "artifact_repair"}:
        assert named == {**expected, "totals.csv": "1: 3"}
    else:
        assert named == (expected if case in {"local", "implicit_chat", "json", "repair"} else {})


@pytest.mark.parametrize("variant", [
    "overlap", "complete_json", "missing_field", "wrong_record", "truncated", "unbound", "duplicate",
    "plain_text", "bad_syntax", "missing_separator", "repeated_value", "missing_tail",
    "overlapping_match", "ambiguous_in_preview",
])
def test_repair_coverage_uses_positions_only_in_complete_named_inputs(variant):
    from tcode_agent.runtime.evidence_ledger import EvidenceEntry, EvidenceLedger
    from tcode_agent.runtime.goal_evidence import repair_source_covered

    doc = '{"first": "A", "second": ["B", "C"], "last": "D"}'
    clips = ['"first": "A", "second":', '["B", "C"], "last": "D"}']
    required = doc[:31]
    if variant == "overlap":
        doc, required, clips = "AAA BBB CCC DDD", "BBB CCC", ["AAA BBB", "CCC DDD"]
    if variant == "plain_text":
        doc, required, clips = "AAA BBB CCC DDD", "AAA BBB CCC", ["BBB", "CCC DDD"]
    if variant == "bad_syntax":
        doc = doc[:-1] + "]"
        clips[1] = clips[1][:-1] + "]"
    if variant == "missing_field":
        clips[0] = '"first": "A",'
    if variant == "missing_separator":
        clips[0] = clips[0][:-1]
    if variant == "missing_tail":
        clips[1] = '["B", "C"]'
    if variant == "repeated_value":
        doc, required, clips = "AA BB AA CC DD", "BB AA CC", ["BB", "AA", "CC DD"]
    if variant == "ambiguous_in_preview":
        doc, required, clips = "AA BB AA CC DD", "AA BB AA CC", ["BB", "AA", "CC"]
    if variant == "overlapping_match":
        doc, required, clips = "AAA BB CC", "AA BB", ["AA", "BB CC"]
    entry = EvidenceEntry(tool_name="read", call_id="own", status="completed", content_preview="1: " + doc,
                          references={} if variant == "unbound" else {"requested_read": "row.json"},
                          truncated=variant == "truncated")
    ledger = EvidenceLedger(entries=[entry, entry] if variant == "duplicate" else [entry])
    references = [{"call_id": "other" if variant == "wrong_record" else "own", "quote": q} for q in clips]
    ok = repair_source_covered({"call_id": "own", "quote": required}, references, ledger=ledger)
    assert ok == (variant in {"overlap", "complete_json"})


@pytest.mark.parametrize(("reply", "claim", "expect"), [
    ("`currentClock` 返回较小值。", "currentClock 返回较小值。", True),
    ("**currentClock** 返回较小值；另一项保持不变。", "currentClock 返回较小值。", True),
    ("currentClock 返回较小值？", "currentClock 返回较小值。", False),
    ("`currentClock` 返回较大值。", "currentClock 返回较小值。", False),
    ("currentClock` 返回较小值。", "currentClock 返回较小值。", False),
    ("幂为 3**4", "幂为 34", False),
    ('{"count": [1, 2, 3]}', '"count":[1,2,3]', True),
    ('{"outer":[{"count": [1, 2, 3]}]}', '"count":[1,2,3]', True),
    ('{"count":12}', '"count":1', False),
    ('{"count":true}', '"count":1', False),
    ('{"count":1.0}', '"count":1', False),
    ('{"count":"1"}', '"count":1', False),
    ('{"id":1,"id":2}', '"id":2', False),
    ('{"count":[1,2,3]}', '"count":[1,2]', False),
    ('{"name":"Ada  B"}', '"name":"Ada B"', False),
    ('{"name":"Ada  B"}', '"name": "Ada  B"', True),
    ('{"tags":[{"a": null}]}', '"missing":null', False),
    ('{"name":"`Alice`"}', '"name":"Alice"', False),
])
def test_read_claim_formatting_preserves_actual_values_and_source_identity(reply, claim, expect):
    from tcode_agent.runtime.goal_evidence import resolve_goal_evidence

    source = "The current clock is the lower of the two numbers."
    call = ToolCall("read", "mine", {}, state=ToolState.COMPLETED)
    messages = [Message("tool", "1: " + source, [call])]
    row = {"call_id": "mine", "claim": claim, "quote": source}

    def resolved(binding):
        rows, bad = resolve_goal_evidence(reply, [binding], messages, requested_reads={"mine"})
        return bool(rows) and not bad

    assert resolved(row) == expect
    assert not resolved(dict(row, call_id="unknown"))
    assert not resolved(dict(row, quote=source.replace("clock", "`clock`")))
