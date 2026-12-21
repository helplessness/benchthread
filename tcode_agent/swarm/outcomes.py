"""Shared status and evidence rules for a delegated group of agents."""

from collections.abc import Iterable
from typing import Any

from ..subtask_handoff import merge_subtask_tool_traces, normalize_subtask_outcome


def member_reports(results: Iterable[tuple[str, str]]) -> list[dict[str, str]]:
    """Keep one bounded answer per participant, distinct from observed tool receipts."""
    from ..runtime.telemetry import redact_telemetry_value

    reports = {}
    for name, content in results:
        if (isinstance(name, str) and name.strip() and isinstance(content, str) and content.strip()
                and (name in reports or len(reports) < 8)):
            reports[name] = {"agent": name, "excerpt": content}
    return redact_telemetry_value(list(reports.values()), text_limit=700)


def member_status(raw: Any, content: Any) -> str:
    status, _ = normalize_subtask_outcome(raw)
    if status == "waiting_for_user":
        return "awaiting_input"
    if status == "completed" and not str(content or "").strip():
        return "failed"
    return status


def group_status(statuses: list[str]) -> str:
    if not statuses:
        return "failed"
    if "awaiting_input" in statuses:
        return "awaiting_input"
    if all(status == "completed" for status in statuses):
        return "completed"
    if any(status in {"completed", "partial"} for status in statuses):
        return "partial"
    return "cancelled" if all(status == "cancelled" for status in statuses) else "failed"


def merge_member_turn(previous: dict, turn: dict) -> dict:
    """Combine this invocation's attempts, never a reused session's full history."""
    trace = merge_subtask_tool_traces(previous.get("tool_trace", []), turn.get("tool_trace", []))
    status = member_status(turn.get("outcome_status"), turn.get("content"))
    return {
        **previous,
        "status": status,
        "tool_trace": trace,
        "tools_used": list(dict.fromkeys(item["tool_name"] for item in trace if item.get("tool_name"))),
        **{key: turn[key] for key in ("agent_workspace", "delegated_execution_environment", "error")
           if turn.get(key)},
    }
