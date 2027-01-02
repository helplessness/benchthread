"""Recovery policy helpers for MCP tool failures."""

from __future__ import annotations

from typing import Any


JOB_PROTOCOL_SERVER = "job-protocol-mcp"
JOB_QUERY_METHODS = frozenset({"get_job_status", "collect_job_result"})
JOB_FLOW_METHODS = JOB_QUERY_METHODS | {"submit_job"}
EXISTING_JOB_METHODS = JOB_QUERY_METHODS | {"terminate_job"}
_FOLLOWUP_METHODS = EXISTING_JOB_METHODS | {"get_job_result", "cancel_job"}


def is_job_followup(server: str, method: str) -> bool:
    """Historical names may select an already admitted definition, never grant execution."""
    return server == JOB_PROTOCOL_SERVER and method in _FOLLOWUP_METHODS


def job_protocol_recovery_policy_error(
    *,
    server_name: str,
    tool_name: str,
    error: str,
) -> tuple[str, dict[str, Any]]:
    error_detail = str(error).strip() or "Unknown MCP error"
    message = f"MCP tool execution failed: {error_detail}"
    metadata: dict[str, Any] = {}
    if server_name.lower() == JOB_PROTOCOL_SERVER and tool_name in JOB_FLOW_METHODS:
        message += (
            "\nRecovery policy: this is a job-protocol task chain. First repair or retry "
            "the same submit/status/result flow, or report the failure with the original "
            "arguments. Do not silently switch to workflow_run or another execution mode; "
            "only switch when it is an explicit same-intent escalation and explain that "
            "rationale before invoking the alternative."
        )
        metadata = {
            "fallback_policy": "same_job_protocol_chain_first",
            "cross_mode_fallback_requires_rationale": True,
        }
    return message, metadata
