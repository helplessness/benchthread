from types import SimpleNamespace as NS
import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from tcode_agent.guard.outcome_guard import OutcomeValidationResult
from tcode_agent.harness.engine import _evidence_read_names
from tcode_agent.runtime.evidence_ledger import EvidenceLedger


def observations(metadata, name="search", arguments=None, error=None):
    call = NS(tool_name=name, metadata=metadata, arguments=arguments or {}, error=error,
              state="completed", call_id="call-1")
    return [NS(role="tool", content="result", tool_calls=[call])]


def test_batched_sources_do_not_inherit_neighbor_abstract():
    msgs = observations({"structuredContent": {"papers": [
        {"title": "A", "doi": "a", "url": "full.pdf"}, {"title": "B", "abstract": "observed"}]}})
    ledger = EvidenceLedger.from_messages(msgs, ordinary_source_review=True)
    rows = ledger.entries[0].references["source_records"]
    assert [(r["title"], r["abstract_excerpt"]) for r in rows] == [("A", ""), ("B", "observed")]
    assert "source_records" not in EvidenceLedger.from_messages(msgs).entries[0].references
    assert "source_records" not in EvidenceLedger.from_messages(msgs, include_web_evidence=True).entries[0].references


def test_failed_or_skipped_source_is_not_evidence():
    for metadata, error in [({}, "error"), ({"execution_skipped": True}, None)]:
        msgs = observations(dict(metadata, structuredContent={"paper": {"title": "A"}}), error=error)
        ledger = EvidenceLedger.from_messages(msgs, ordinary_source_review=True)
        assert "source_records" not in ledger.entries[0].references


def test_index_is_not_source_text():
    msgs = observations({}, "webfetch", {"view": "sections"})
    refs = EvidenceLedger.from_messages(msgs, ordinary_source_review=True).entries[0].references
    assert refs["source_view"] == "section_index_only" and not refs.get("web_evidence_section")


def test_repair_never_offers_write_or_spoofed_read():
    tools = [NS(name=n, provider_id=p) for n, p in [
        ("read", "mcp"), ("webfetch", "tcode.builtin"), ("write", "tcode.builtin"),
        ("bash", "tcode.builtin"), ("submit_job", "mcp")]]
    assert _evidence_read_names(tools) == {"webfetch"}
    assert not _evidence_read_names(tools, {"scope": "supplied_only"})
    assert "evidence_gap" not in OutcomeValidationResult("partial", evidence_gap="question").to_dict()


@pytest.mark.parametrize("enabled,verdict,raw,expected", [
    (True, "partial", "Which workload?", "Which workload?"),
    (True, "pass", "", ""), (True, "partial", {"tool": "write"}, ""),
    (False, "partial", "Which workload?", ""),
])
def test_semantic_handoff_is_scoped(monkeypatch, enabled, verdict, raw, expected):
    from tcode_agent.guard import outcome_guard
    from tcode_agent.task.outcome_contract import OutcomeContract
    provider_call = AsyncMock(return_value=NS(content=json.dumps(
        {"verdict": verdict, "evidence_gap": raw, "confidence": 0.8})))
    monkeypatch.setattr(outcome_guard, "verification_chat", provider_call)
    result = asyncio.run(outcome_guard._semantic_validation(
        "Current timings differ.", OutcomeContract.compile("Compare two timings"),
        EvidenceLedger(ordinary_source_review=enabled), provider=NS(name="fixture")))
    assert result.evidence_gap == expected
    assert ("return evidence_gap" in provider_call.await_args.kwargs["messages"][-1].content) == enabled


@pytest.mark.parametrize("case", ["sufficient", "unavailable", "unauthorized", "read_more"])
def test_actual_chat_loop(monkeypatch, tmp_path, case):
    from tcode_agent.agent.agent import Agent
    from tcode_agent.providers.base import ChatResponse
    from tcode_agent.session.manager import SessionManager
    from tcode_agent.types import AgentInfo

    monkeypatch.chdir(tmp_path)
    for key in ("WORKDIR", "CONFIG_ROOT"):
        monkeypatch.setenv("TCODE_" + key, str(tmp_path))
    monkeypatch.setattr(SessionManager, "_sessions", {})
    monkeypatch.setattr(SessionManager, "_lock", None)

    async def exercise():
        session = await SessionManager.create(workdir=str(tmp_path), agent_name="build")
        agent = Agent(AgentInfo(name="build", steps=8), NS(name="fixture"), session.id, str(tmp_path))
        engine = agent._engine
        defs = [NS(name=n, provider_id="tcode.builtin") for n in ("read", "write")]
        monkeypatch.setattr(engine, "_safe_get_tool_definitions", AsyncMock(return_value=defs))
        seen = []
        if case == "read_more":
            (tmp_path / "measurement.txt").write_text("B time: twelve seconds.")

        async def model(tools, **kwargs):
            seen.append([t.name for t in tools])
            text = "A reported 15 seconds." if len(seen) == 1 else "B has no measured time; the ranking is unknown."
            calls = None
            if len(seen) == 2 and case == "read_more":
                calls = [{"id": "check", "function": {"name": "read", "arguments": {"filePath": "measurement.txt"}}}]
            if len(seen) == 3 and case == "read_more":
                assert any("twelve seconds" in m.content for m in agent.messages if m.role == "tool")
                text = "B time: twelve seconds."
            if len(seen) == 2 and case == "unauthorized":
                calls = [{"id": "wrong", "function": {"name": "write", "arguments": {"filePath": "forbidden", "content": "x"}}}]
            return (text, calls, ChatResponse(content=text)), []

        async def judge(content, *, contract, repair_attempt, **kwargs):
            contract.max_repair_attempts = 1
            return (OutcomeValidationResult("partial", evidence_gap="What is B's observed time?")
                    if case != "sufficient" and not repair_attempt else OutcomeValidationResult("pass"))

        monkeypatch.setattr(engine, "_call_llm_with_guidance_race", model)
        monkeypatch.setattr(engine, "_validate_outcome_candidate", judge)
        await engine.run("Compare execution time.")
        assert seen == [["read", "write"]] + [["read"]] * {"sufficient": 0, "read_more": 2}.get(case, 1)
        assert not (tmp_path / "forbidden").exists()
        if case in {"unavailable", "unauthorized"}:
            assert any("unknown" in m.content or "不能据此确认" in m.content for m in agent.messages if m.role == "assistant")

    asyncio.run(exercise())
