from types import SimpleNamespace as NS
import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from tcode_agent.guard.outcome_guard import OutcomeValidationResult
from tcode_agent.harness.engine import _evidence_read_names
from tcode_agent.runtime.evidence_ledger import EvidenceLedger


def observations(metadata, name="mcp_paper-search-mcp_search_papers", arguments=None, error=None):
    call = NS(tool_name=name, metadata=metadata, arguments=arguments or {}, error=error,
              state="completed", call_id="call-1")
    return [NS(role="tool", content="result", tool_calls=[call])]


def test_batched_sources_do_not_inherit_neighbor_abstract():
    msgs = observations({"structuredContent": {"papers": [
        {"title": "A", "doi": "10.1000/a", "url": "full.pdf"},
        {"title": "B", "doi": "10.1000/b", "abstract": "observed"}]}})
    ledger = EvidenceLedger.from_messages(msgs, ordinary_source_review=True)
    rows = ledger.entries[0].references["source_records"]
    assert [(r["title"], r["abstract_excerpt"]) for r in rows] == [("A", ""), ("B", "observed")]
    assert [(r["url"], r["level"]) for r in rows] == [
        ("https://doi.org/10.1000/a", "metadata"), ("https://doi.org/10.1000/b", "abstract")]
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


def test_web_source_labels_follow_returned_page_not_document():
    from tcode_agent.tools.builtin import webfetch
    from tcode_agent.runtime.source_receipts import checked_citations

    tool = webfetch.WebFetchTool()
    url = "https://example.com/article"
    document = webfetch._SavedDocument(
        0, url, "application/xml", "text",
        "<article><front><article-meta><abstract><p>Only the abstract.</p></abstract></article-meta></front>"
        "<body><sec><title>Results</title><p>Details from the original experiment.</p></sec></body></article>", "",
    )

    def records(doc=document, **kwargs):
        result = tool._saved_view(webfetch.WebFetchParameters(**kwargs), doc, "saved")
        msgs = observations(result.metadata, "webfetch", kwargs, error=result.error)
        return EvidenceLedger.from_messages(msgs, ordinary_source_review=True).entries[0].references.get("source_records", [])

    assert [row["level"] for row in records(view="sections")] == ["index"]
    abstract = records(view="evidence", section="Abstract")
    assert [row["level"] for row in abstract] == ["abstract"]
    body = records(view="evidence", section="Results")
    assert checked_citations(f"[正文片段]({url})", abstract) == [(url, "body", "mismatch")]
    assert checked_citations(f"[正文片段]({url})", body) == [(url, "body", "observed")]
    assert not records(view="evidence", offset=2)
    assert {row["level"] for row in records(view="evidence")} == {"abstract", "body"}
    html = webfetch._SavedDocument(0, url, "text/html", "markdown",
                                   "<h2>Results</h2><p>This is an ordinary website.</p>", "")
    assert [row["level"] for row in records(html, view="evidence")] == ["excerpt"]


def test_prompt_receives_actual_citation_labels():
    from tcode_agent.harness.prompt_builder import AgentPromptBuilder

    builder = object.__new__(AgentPromptBuilder)
    builder.agent = NS()
    msg = observations({"structuredContent": {"papers": [
        {"title": "A", "doi": "10.1000/a", "url": "https://example.org/full.pdf"},
        {"title": "B", "doi": "10.1000/b", "abstract": "Observed material."},
    ]}})[0]
    projected = builder._tool_chat_message_for_prompt(msg, tool_call_id="call-1")
    assert "[题录](https://doi.org/10.1000/a)" in projected.content
    assert "[摘要](https://doi.org/10.1000/b)" in projected.content
    assert "正文" not in projected.content


def test_official_verdict_cannot_upgrade_an_abstract(monkeypatch):
    from tcode_agent.guard import outcome_guard
    from tcode_agent.task.outcome_contract import OutcomeContract

    msgs = observations({"structuredContent": {"papers": [
        {"title": "A", "doi": "10.1000/a", "abstract": "Observed material."}]}})
    ledger = EvidenceLedger.from_messages(msgs, ordinary_source_review=True)
    ledger.ordinary_source_review = True
    monkeypatch.setattr(outcome_guard, "_validate_outcome", AsyncMock(side_effect=lambda *_, **__: (
        OutcomeValidationResult("pass", confidence=0.95, goal_status="SATISFIED", verification_status="VERIFIED"))))

    def validate(label, evidence=ledger):
        return asyncio.run(outcome_guard.validate_outcome(
            f"Claim [{label}](https://doi.org/10.1000/a)",
            OutcomeContract.compile("Summarize this source"), evidence, provider=None, verification_mode="standard",
        ))

    assert validate("摘要").verification_status == "VERIFIED"
    assert validate("正文片段", EvidenceLedger(ordinary_source_review=True)).verification_status == "VERIFIED"
    result = validate("正文片段")
    assert (result.verdict, result.verification_status, result.goal_status) == ("partial", "PARTIAL", "UNVERIFIED")
    assert result.findings[0]["title"] == "来源层级与回执不一致"


@pytest.mark.parametrize("answer,score", [
    ("报告了观察结果。[摘要](https://doi.org/10.1000/b)", 1.0),
    ("报告了观察结果。[正文片段](https://doi.org/10.1000/b)", 0.0),
    ("报告了观察结果。[摘要](https://doi.org/10.1000/a)", 0.0),
    ("报告了观察结果。[摘要](https://doi.org/10.1000/c)", 0.0),
    ("我看到了文献、证据和来源。", 0.0),
])
def test_eval_scores_actual_source_depth(answer, score):
    from evals.graders.evidence_trace import grade_evidence_trace

    calls = [{"tool_name": "mcp_paper-search-mcp_search_papers", "state": "completed", "metadata": {
        "structuredContent": {"papers": [{"title": "A", "doi": "10.1000/a"},
                                         {"title": "B", "doi": "10.1000/b", "abstract": "Observed"}]}}}]
    task = {"metrics": ["source_receipt_accuracy"]}
    assert grade_evidence_trace(task, answer, calls)["source_receipt_accuracy"] == score
    assert grade_evidence_trace(task, answer, [{**calls[0], "state": "error"}])["source_receipt_accuracy"] == 0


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
