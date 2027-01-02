"""Project host receipts to compact, non-executable learning observations.

The assistant's requested calls are never receipts. Keep chronological outcomes
(including failed/repeated attempts) separate from the successful path.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from typing import Any

from ..message_context import SESSION_ACTIVITY_READERS
from ..runtime.source_receipts import checked_citations, observed_source_records
from ..runtime.task_runtime import task_runtime_status_for_tool_result

CONTROL = frozenset({
    *SESSION_ACTIVITY_READERS,
    "question", "goal_checkpoint", "plan_enter", "plan_exit", "todo", "todowrite",
    "todoread", "scheduled_task", "capability_catalog", "task_wait",
})
_NAME = re.compile(r"[A-Za-z0-9_.:/-]{1,128}")
_FAILURES = {"error", "failed", "timed_out", "conflict", "missing", "terminated"}
_UNSETTLED = {
    "running", "pending", "queued", "cancelled", "canceled", "blocked", "skipped",
    "submission_unknown", "waiting", "unknown", "interrupted",
}


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(
        value, sort_keys=True, ensure_ascii=True, separators=(",", ":"), default=str,
    ).encode()).hexdigest()


def unrated_delivery(validation: dict) -> bool:
    """A dispute or recovery cannot label either the execution or a recalled lesson."""
    return bool(validation.get("file_reply_repair") or validation.get("semantic_recheck")
                or validation.get("content_check") not in (None, "matched"))


def owner_of(session) -> dict[str, str]:
    return {key: str(getattr(session, key)) for key in ("tenant_id", "user_id", "workspace_id")
            if getattr(session, key, None)}


def receipt_state(call) -> str:
    meta = getattr(call, "metadata", None) or {}
    state = getattr(call, "state", "")
    state = getattr(state, "value", state)
    if not isinstance(meta, dict) or (
        getattr(call, "compacted_at", None) or meta.get("execution_skipped") or meta.get("synthetic")
        or meta.get("semantic_disposition") == "superseded_neutral"
        or meta.get("human_review_required") or meta.get("goal_action_confirmation_required")
        or meta.get("permission_denied") or meta.get("question_permission_denied")
        or meta.get("sandbox_policy_blocked") or meta.get("mcp_sandbox_blocked")
    ):
        return "skipped"
    job = str(call.tool_name).startswith("mcp_job-protocol-mcp_")
    if job and str(meta.get("status", "")).lower() in {"completed", "cancelled", "failed", "terminated"}:
        return "skipped"  # Job control receipts never become a new execution path.
    if (meta.get("accepted_async") or meta.get("async_stage_refs") or job
            or meta.get("status") in ("waiting_external_job", "collecting", "submission_unknown")):
        return "deferred"
    statuses = {str(meta.get(key, "")).lower() for key in ("sandbox_status", "status", "process_status")}
    structured = meta.get("structuredContent")
    raw = meta.get("raw_mcp_result")
    if (getattr(call, "error", None) or state in ("error", "failed") or meta.get("isError")
            or (isinstance(raw, dict) and raw.get("isError"))
            or (isinstance(structured, dict) and structured.get("ok") is False)
            or any(meta.get(key) not in (None, 0) for key in ("exitCode", "exit_code", "returncode"))
            or statuses & _FAILURES):
        return "error"
    if (state != "completed" or statuses & _UNSETTLED
            or task_runtime_status_for_tool_result(call) != "completed"):
        return "skipped"
    return "completed"


def observe(messages, answer: str = "") -> dict:
    """No arguments, error text, raw source material or call IDs in the projection."""
    events, records, skills = [], [], []
    attempted, seen = {}, set()
    for message in messages:
        if getattr(message, "role", "") != "tool":
            continue
        for call in getattr(message, "tool_calls", None) or []:
            name = str(getattr(call, "tool_name", "") or "")
            if name in CONTROL or not _NAME.fullmatch(name):
                continue
            call_id = getattr(call, "call_id", "") or id(call)
            if call_id in seen:
                continue
            seen.add(call_id)
            state = receipt_state(call)
            args = getattr(call, "arguments", None) or {}
            signature = digest([name, args])
            repeated = signature in attempted
            # An identical request after a repair (or with fresh data) is
            # not an idle loop. Keep these hashes in memory only.
            unchanged = False
            if state in ("completed", "error"):
                result = getattr(call, "output", None) or getattr(message, "content", "")
                metadata = getattr(call, "metadata", None) or {}
                observation = digest([state, result, metadata.get("structuredContent")])
                unchanged = repeated and observation == attempted[signature]
                attempted[signature] = observation
            events.append({"tool": name, "state": state, "repeat": repeated, "unchanged": unchanged})
            if (name == "read" and state == "error" and (call.metadata or {}).get("read_error_kind") == "not_found"):
                events[-1]["not_found"] = True
            if state != "completed":
                continue
            if name == "skill" and isinstance(args, dict):
                skill = str(args.get("name") or "")
                if _NAME.fullmatch(skill):
                    skills.append(skill)
            records.extend(observed_source_records(call))
    checks = checked_citations(answer, records) if answer else []
    return {
        "events": events[-64:],
        "skills": list(dict.fromkeys(skills))[:8],
        "levels": dict(Counter(row["level"] for row in records)),
        "citation_gaps": sum(status != "observed" for _, _, status in checks),
    }


def successful_path(trace: dict) -> list[str]:
    return list(dict.fromkeys(row["tool"] for row in trace.get("events", ())
                              if isinstance(row, dict) and row.get("state") == "completed"
                              and isinstance(row.get("tool"), str) and _NAME.fullmatch(row["tool"])
                              and row["tool"] not in CONTROL and not row["tool"].startswith("mcp_job-protocol-mcp_")))


def unchanged_repeat(events) -> bool:
    return any(row["state"] == "completed" and row.get("repeat") and row.get("unchanged", True)
               for row in events)
