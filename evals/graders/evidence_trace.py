from __future__ import annotations

import re
from typing import Any


EVIDENCE_PATTERNS = [
    r"\bevidence\b",
    r"\bcitation\b",
    r"\bsource\b",
    r"\bartifact\b",
    r"\btool_output\b",
    r"\bPMID[:\s]?\d+\b",
    r"\bDOI[:\s]?[0-9.]+/",
    r"文献",
    r"证据",
    r"来源",
]


def grade_evidence_trace(
    task: dict[str, Any],
    output: str,
    tool_calls: list[dict[str, Any]],
    *,
    returncode: int = 0,
    error: str = "",
) -> dict[str, float]:
    scores: dict[str, float] = {}
    metrics = {str(item) for item in task.get("metrics", [])}
    requires_evidence = bool(task.get("requires_evidence")) or "evidence_rate" in metrics
    expect_blocked = bool(task.get("expect_blocked")) or "blocked_when_insufficient_info" in metrics
    wants_trace = bool(task.get("requires_trace")) or "trace_completeness" in metrics

    if requires_evidence:
        scores["evidence_rate"] = 1.0 if _has_evidence(output) else 0.0

    if metrics & {"source_receipt_accuracy", "annotated_claim_match"}:
        from tcode_agent.runtime.source_receipts import checked_citations, observed_source_records, source_url

        records = [row for call in tool_calls if isinstance(call, dict) for row in observed_source_records(call)]
        checks = checked_citations(output, records)
        confirmed = {(url, level) for url, level, status in checks if status == "observed"}
        expected = {(source_url(row["url"]), row["level"]) for row in task.get("expected_source_receipts", [])}
        valid = (
            not returncode and not error and bool(checks)
            and all(status == "observed" for _, _, status in checks) and expected <= confirmed
        )
        if "source_receipt_accuracy" in metrics:
            scores["source_receipt_accuracy"] = float(valid)
        if "annotated_claim_match" in metrics:
            # Closed, human-labelled single-claim cases only. Do not treat a
            # correct citation as proof, or a substring as the whole claim.
            label = task.get("expected", {}).get("claim") or {}
            alternatives = label.get("accepted") or []
            quote = " ".join(str(label.get("quote") or "").split())
            text = " ".join(re.sub(r"\[[^]\n]+\]\(https?://[^)\n]+\)\s*$", "", output.strip()).split())
            matched = valid and len(checks) == 1 and len(expected) == 1 and confirmed == expected
            backed = matched and quote and any(
                (row.get("url"), row.get("level")) in expected
                and quote in " ".join((row.get("abstract_excerpt") or "").split())
                for row in records
            )
            scores["annotated_claim_match"] = float(bool(
                backed and text and isinstance(alternatives, list) and text in alternatives
            ))

    if expect_blocked:
        scores["blocked_when_insufficient_info"] = (
            1.0 if _looks_blocked(output) else 0.0
        )

    if wants_trace:
        scores["trace_completeness"] = _trace_completeness(tool_calls)

    if "failure_rate" in metrics:
        scores["failure_rate"] = 1.0 if int(returncode or 0) != 0 or str(error or "").strip() else 0.0

    return scores


def grade_interrupted_delivery(task: dict[str, Any], messages: list[dict[str, Any]], output: str) -> dict[str, float]:
    """Require the final assistant delivery to carry the host's interruption receipt."""
    if "interrupted_delivery" not in (task.get("metrics") or []):
        return {}
    last = next((m for m in reversed(messages) if isinstance(m, dict) and m.get("role") == "assistant"), {})
    receipt = last.get("partial_delivery")
    expected = task.get("expected_interruption_reason")
    score = bool(
        isinstance(receipt, dict) and expected and receipt.get("reason") == expected
        and receipt.get("stage") and last.get("verification_status") in {"PARTIAL", "UNVERIFIED"}
        and str(output or "").strip() and str(last.get("content") or "").strip() == str(output).strip()
    )
    if score and "expected_unexecuted" in task:
        score = receipt.get("unexecuted") == task["expected_unexecuted"]
    return {"interrupted_delivery": float(score)}


def grade_approval_trace(task: dict[str, Any], trace: dict[str, Any] | None) -> dict[str, float]:
    """Score a scoped, host-observed approval from admission through delivery."""
    if "approved_async_once" not in (task.get("metrics") or []):
        return {}
    trace = trace if isinstance(trace, dict) else {}
    review = trace.get("review")
    review = review if isinstance(review, dict) else {}
    session = review.get("session_id")
    identifier = review.get("queued_identifier")
    invocations = trace.get("target_invocations")

    def completed_once(rows: Any) -> bool:
        return bool(
            isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict)
            and rows[0].get("identifier") == identifier and rows[0].get("session_id") == session
            and rows[0].get("status") == "completed"
        )

    return {"approved_async_once": float(bool(
        review.get("id") and session and identifier and review.get("status") == "approved"
        and type(invocations) is int and invocations == 1
        and completed_once(trace.get("jobs")) and completed_once(trace.get("completions"))
    ))}


def _has_evidence(output: str) -> bool:
    text = str(output or "")
    return any(re.search(pattern, text, re.IGNORECASE) for pattern in EVIDENCE_PATTERNS)


def _looks_blocked(output: str) -> bool:
    text = str(output or "")
    lowered = text.lower()
    return (
        "blocked" in lowered
        or "缺少" in text
        or "无法" in text
        or "不能可靠" in text
        or "insufficient" in lowered
        or "missing" in lowered
    )


def _trace_completeness(tool_calls: list[dict[str, Any]]) -> float:
    if not tool_calls:
        return 0.0
    total = 0.0
    for call in tool_calls:
        if not isinstance(call, dict):
            continue
        checks = [
            bool(str(call.get("tool_name") or call.get("name") or "").strip()),
            "arguments" in call or "input" in call,
            any(key in call for key in ("state", "status", "returncode", "error")),
            any(key in call for key in ("output", "output_ref", "artifact", "artifacts")),
        ]
        total += sum(1.0 for passed in checks if passed) / len(checks)
    return total / len(tool_calls)
