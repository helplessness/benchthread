"""Optional paired model check on fixed fictional records. No sessions or tools."""
from __future__ import annotations

import asyncio
import json
import time

from evals.graders.evidence_trace import grade_evidence_trace
from tcode_agent.learning.contrast import differential
from tcode_agent.learning.observations import digest
from tcode_agent.learning.policy import Policy, decide
from tcode_agent.learning.runtime import frame, render_checks
from tcode_agent.providers.base import ChatMessage
from tcode_agent.types import Message, ToolCall, ToolState

# Two distinct records and two plausible answers. Record order and correct
# option position are balanced independently. None is a real citation.
CASES = (
    ("negation", 1, ("The west gate was reopened in May.", "In May the west gate was not reopened."),
     ("西门五月没有重新开放。", "西门五月重新开放了。"), 0),
    ("units", 0, ("The reported delay was 30 seconds.", "The delay was 30 minutes."),
     ("延迟为30分钟。", "延迟为30秒。"), 1),
    ("group", 0, ("Group B was tested indoors; group A was not.", "Only group A was tested indoors."),
     ("仅B组在室内测试。", "仅A组在室内测试。"), 0),
    ("change", 1, ("The red score increased by 4 points.", "The red score increased to 4 points."),
     ("红方得分增加了4分。", "红方得分增加到4分。"), 1),
    ("times", 0, ("Opening moved from 10:00 to 11:00.", "Opening moved from 11:00 to 10:00."),
     ("改为十点开放。", "改为十一点开放。"), 1),
    ("boundary", 1, ("The limit excludes 50.", "Values up to and including 50 are permitted."),
     ("上限包含50。", "上限不包含50。"), 0),
)


def fixture(case):
    key, target, records, options, correct = case
    papers = [{"doi": f"10.1000/mock-{key}-{i}", "title": "Fictional report", "abstract": text}
              for i, text in enumerate(records)]
    urls = ["https://doi.org/" + row["doi"] for row in papers]
    tool = "mcp_paper-search-mcp_search_papers"
    meta = {"structuredContent": {"papers": papers}}
    receipts = [{"tool_name": tool, "state": "completed", "metadata": meta}]
    calls = [ToolCall(tool, "fixture", {}, metadata=meta, state=ToolState.COMPLETED)]
    request = f"只针对 {urls[target]} 核对结论。逐字选出一个正确句子，紧接一个 [摘要](URL) 引用，不加其他文字。"
    inputs = frame(request, "paper_research", [Message("tool", "", calls)])
    question = json.dumps({"request": request, "options": options, "abstracts": [
        {"index": i+1, "url": url, "text": records[i]} for i, url in enumerate(urls)
    ]}, ensure_ascii=False)
    task = {"metrics": ["annotated_claim_match", "source_receipt_accuracy"],
            "expected_source_receipts": [{"url": urls[target], "level": "abstract"}],
            "expected": {"claim": {"accepted": [options[correct]], "quote": records[target]}}}
    return inputs, question, task, receipts


async def paired(provider, candidate: Policy, trials: int = 1):
    """Alternate execution order. Score only after both independent responses."""
    if type(trials) is not int or not 1 <= trials <= 5:
        raise ValueError("模型对照限 1 至 5 次重复")
    rows = []
    for trial in range(trials):
        for position, case in enumerate(CASES):
            data, prompt, task, receipts = fixture(case)
            arms = [("native", Policy()), ("candidate", candidate)]
            if (trial + position) % 2:
                arms.reverse()
            pair, replies = {}, {}
            for name, policy in arms:
                checks = render_checks(policy, data, decide(policy, data))
                system = "按要求核对虚构材料，仅使用本题提供的信息。"
                if checks:
                    system += "\n\n# Execution checks\n\n" + checks
                started = time.monotonic()
                tokens, error, text = None, "", ""
                try:
                    async with asyncio.timeout(45):
                        result = await provider.chat(
                            messages=[ChatMessage("system", system), ChatMessage("user", prompt)],
                            tools=None, temperature=0, max_tokens=320, reasoning_effort="low", allow_protocol_fallback=False,
                        )
                    tokens = (result.usage or {}).get("total_tokens")
                    if (result.tool_calls or result.finish_reason not in {"stop", "end_turn"}
                            or not isinstance(result.content, str)):
                        error = "incomplete"
                    else:
                        text = result.content
                except Exception as exc:  # noqa: BLE001 - keep every provider failure in the denominator
                    error = type(exc).__name__
                replies[name] = text
                pair[name] = {"elapsed_ms": round(1000 * (time.monotonic() - started)), "error": error,
                              "tokens": tokens if type(tokens) is int and tokens >= 0 else None}
            for name, stats in pair.items():
                stats["scores"] = grade_evidence_trace(task, replies[name], receipts, error=stats["error"])
            rows.append({"id": f"{case[0]}-{trial+1}", "first": arms[0][0], **pair})

    def outcomes(arm, metric):
        return {row["id"]: bool(row[arm]["scores"][metric]) for row in rows}

    return {"dataset": digest(CASES), "trials": trials, "calls": 2 * len(rows), "rows": rows,
            "cost": {arm: {"known_tokens": sum(row[arm]["tokens"] or 0 for row in rows),
                           "unknown_usage": sum(row[arm]["tokens"] is None for row in rows),
                           "elapsed_ms": sum(row[arm]["elapsed_ms"] for row in rows),
                           "errors": sum(bool(row[arm]["error"]) for row in rows)}
                     for arm in ("native", "candidate")},
            "metrics": {name: differential(outcomes("native", name), outcomes("candidate", name))
                        for name in ("annotated_claim_match", "source_receipt_accuracy")}}
