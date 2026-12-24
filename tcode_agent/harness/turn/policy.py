"""Turn policy shared by the engine and its stages. No scheduling or dispatch."""

from __future__ import annotations

import hashlib
import re
from typing import Any

from ...types import ToolResult
from ..core import budget

_PREPARATION_TOOLS = frozenset({"read", "glob", "grep", "write", "edit"})
_SOURCE_READS = frozenset({"read", "webfetch", "websearch", "knowledge_search"})
_GOAL_EVIDENCE_MCP = frozenset(
    {
        "mcp_paper-search-mcp_search_papers",
        "mcp_paper-search-mcp_resolve_paper",
        "mcp_paper-download-mcp_download_paper",
    }
)
_GOAL_LOCAL_METHODS = (
    frozenset({"read", "glob", "grep", "inspect_file"}),
    frozenset({"artifact_browse", "result_item_read"}),
)


def _evidence_read_names(tools, source_policy=None):
    # Use only admitted builtins. Never trust a remote tool's self-declared read-only flag here.
    if (source_policy or {}).get("scope") == "supplied_only":
        return set()  # Work from the material already present; do not introduce new sources.
    return {
        tool.name
        for tool in tools
        if tool.name in _SOURCE_READS and getattr(tool, "provider_id", "") == "tcode.builtin"
    }


def _goal_alternative_tools(tools, attempted, source_policy):
    if (source_policy or {}).get("scope") == "supplied_only":
        return set()
    return (
        _evidence_read_names(tools, source_policy)
        | {
            tool.name
            for tool in tools
            if tool.name in _GOAL_EVIDENCE_MCP
            and getattr(tool, "provider_id", "") == f"mcp:{tool.name.split('_', 2)[1]}"
        }
    ) - attempted


def _goal_method_family(tools, failed_name, source_policy):
    """Offer related observations, not arbitrary alternatives to mutations or submissions."""
    if (source_policy or {}).get("scope") == "supplied_only":
        return set()
    native = {tool.name for tool in tools if getattr(tool, "provider_id", "") == "tcode.builtin"}
    for family in _GOAL_LOCAL_METHODS:
        if failed_name in native & family:
            return native & family
    evidence = _goal_alternative_tools(tools, set(), source_policy)
    return evidence if failed_name in evidence else set()


def _goal_method_failed(result):
    meta = result.metadata or {}
    if any(
        meta.get(key)
        for key in (
            "permission_denied",
            "biosafety_blocked",
            "human_review_required",
            "accepted_async",
            "awaiting_input",
            "waiting_for_user",
            "execution_skipped",
            "synthetic",
            "goal_action_confirmation_required",
            "submission_state_unknown",
        )
    ):
        return False
    structured = meta.get("structuredContent")
    return bool(result.error or isinstance(structured, dict) and structured.get("ok") is False)


def _goal_method_boundary(name):
    return (
        "goal_method_recovery_boundary"
        if any(name in group for group in _GOAL_LOCAL_METHODS)
        else "goal_tool_recovery_boundary"
    )


def _goal_allows_workspace_search(text):
    """An explicit workspace reference is not permission to read other sources."""
    return bool(
        re.search(
            r"工作区(?:里|中|内|的)|\b(?:in|inside|from|within) (?:this |the |my )?(?:current )?workspace\b",
            text,
            re.IGNORECASE,
        )
        and not re.search(
            r"(?:只|仅)(?:能|许|准)?(?:读|看|查|检查|查看|读取|使用)\s*(?:这[一份个]|指定|附件|我提供)|"
            r"(?:不要|禁止|不得|别)[^。！？\n]{0,10}(?:搜索|查找|查阅其他文件)|"
            r"\b(?:only (?:read|use|inspect) (?:this|the specified|the attached)|do not (?:search|read other files))\b",
            text,
            re.IGNORECASE,
        )
    )


_PUBLIC_QUEUE_RECEIPT = "远程任务已受理，结果等待后台回传。"
_ACCEPTED_WORK_HINT = (
    "远程任务已有本地受理回执，不等于已经执行成功。根据用户原始需求判断：若有不依赖远程结果的本地"
    "文件工作，现在用已授权的工具实际完成；不要为了等待而另造任务。没有独立工作或已做完时，"
    "简要说明已完成和仍待回传的部分并结束本轮。不要轮询、取结果、重提或假设结果。"
)


def _ordinary_queue_receipt(agent, call, result):
    """Only durable submission receipts; status queries and review requests are not receipts."""
    meta = result.metadata or {}
    local = (meta.get("tracker") == "sqlite" and meta.get("identifier_kind") == "local_acceptance_id"
             and str(meta.get("identifier") or "").startswith("LOCAL-"))
    station = (meta.get("tracker") == "station" and meta.get("identifier_kind") == "site_execution_id"
               and call.tool_name == "mcp_job-protocol-mcp_submit_job"
               and meta.get("identifier") == meta.get("execution_id")
               and re.fullmatch(r"exec-[0-9a-f]{32}", str(meta.get("execution_id") or "")))
    if (
        call.tool_name
        not in {
            "mcp_job-protocol-mcp_submit_job",
            f"mcp_{meta.get('routed_server')}_{meta.get('routed_tool')}",
        }
        or not (local or station)
        or result.error
        or not meta.get("accepted_async")
        or meta.get("status") not in {"queued", "deduped"}
        or str(meta.get("duplicate_state") or "").lower()
        in {"done", "closed", "completed", "failed", "cancelled", "canceled", "terminated"}
        or meta.get("human_review_required")
        or meta.get("tool_loop_terminal")
    ):
        return False
    from ...mcp._utils import _async_submit_should_end_turn
    from ...runtime.async_resume import active_resume

    trace = getattr(agent, "_active_tool_trace_context", {}) or {}
    return not (
        _async_submit_should_end_turn()
        or active_resume.get()
        or getattr(agent, "_active_async_completion_receipt", None)
        or callable(getattr(agent, "_goal_checkpoint_callback", None))
        or trace.get("workflow_run_id")
        or trace.get("subagent_session_id")
        or trace.get("parent_session_id")
        or getattr(getattr(getattr(agent, "agent_info", None), "mode", None), "value", "")
        in {"worker", "subagent", "manager"}
        or getattr(getattr(agent, "_existing_session", None), "parent_id", None)
    )


def _observe_read_progress(tool_name, result, seen, repeats):
    """Bound repeated successful observations, never cache or invent a result."""
    metadata = dict(result.metadata or {})
    capability = dict(metadata.get("policy") or {}).get("capability") or {}
    if not (capability.get("readonly") or metadata.get("semantic_readonly")) or result.error:
        seen.clear()  # A mutation/failure may change what a subsequent read observes.
        return 0
    semantic = str(metadata.get("result_fingerprint") or "")
    signature = (tool_name, semantic or hashlib.sha256(str(result.output or "").encode()).hexdigest())
    repeated = signature in seen
    seen.add(signature)
    return repeats + 1 if repeated else 0


def _observe_computer_action_progress(result, state, *, requested_click_position=None):
    """Track verified GUI state changes separately from repeated-read liveness.

    A successful dispatch is not evidence that the application goal changed.
    Only a later, fresh ``observe`` with the Host's stable semantic fingerprint
    can confirm either a change or a bounded no-effect action. Missing semantic
    evidence remains unknown and neither advances nor resets the guard.
    """
    metadata = dict(result.metadata or {})
    audit = dict(metadata.get("computer_audit") or {})
    operation = str(audit.get("operation") or "")
    status = str(audit.get("status") or "")
    public = dict(metadata.get("computer") or {})
    target_ref = str(public.get("target_ref") or audit.get("target_ref") or "")
    fingerprints = state.setdefault("fingerprints", {})

    def same_region(previous, current):
        if previous is None or current is None:
            return previous is current
        return len(previous) == len(current) == 2 and all(abs(a - b) <= 16 for a, b in zip(previous, current))

    def unverified_repeat(pending):
        signature = str(pending.get("signature") or "")
        region = pending.get("region")
        key = (str(pending.get("target_ref") or ""), signature)
        if not signature:
            return int(state.get("unverified", 0)), "unknown"
        # AppKit can reuse an AX index for several successive button names.
        # Distinguish only exact, separately user-named clicks in user order.
        # Partial AX evidence still cannot prove a successful state change.
        prior_position = state.get("last_unverified_control")
        position = pending.get("requested_click_position")
        distinct = prior_position is not None and position is not None and position > prior_position
        state["last_unverified_control"] = position
        if (
            not distinct
            and state.get("last_unverified_key") == key
            and same_region(state.get("last_unverified_region"), region)
        ):
            state["unverified"] = int(state.get("unverified", 0)) + 1
        else:
            state["last_unverified_key"] = key
            state["unverified"] = 1
        state["last_unverified_region"] = region
        return state["unverified"], "unverified"

    if operation == "observe" and status == "completed_known" and not result.error:
        fingerprint = str(metadata.get("result_fingerprint") or "")
        evidence = dict(metadata.get("computer_progress_evidence") or {})
        pending = state.get("pending")
        if isinstance(pending, dict) and pending.get("target_ref") == target_ref:
            state.pop("pending", None)
        if (
            not fingerprint
            or not target_ref
            or evidence.get("kind") != "ax_target_semantics"
            or evidence.get("semantic_coverage") != "complete"
        ):
            if isinstance(pending, dict) and pending.get("target_ref") == target_ref:
                state["suppress_passive_repeat_once"] = True
                return unverified_repeat(pending)
            return int(state.get("unchanged", 0)), "unknown"
        previous = str(fingerprints.get(target_ref) or "")
        fingerprints[target_ref] = fingerprint
        if not isinstance(pending, dict) or pending.get("target_ref") != target_ref:
            if state.pop("suppress_passive_repeat_once", False):
                state["last_passive_observe"] = (target_ref, fingerprint)
                state["passive_observe_repeats"] = 0
                return 0, "observed"
            passive_key = (target_ref, fingerprint)
            if previous == fingerprint and state.get("last_passive_observe") == passive_key:
                state["passive_observe_repeats"] = int(state.get("passive_observe_repeats", 0)) + 1
            elif previous == fingerprint:
                state["last_passive_observe"] = passive_key
                state["passive_observe_repeats"] = 1
            else:
                state["last_passive_observe"] = passive_key
                state["passive_observe_repeats"] = 0
            if previous == fingerprint:
                return int(state.get("passive_observe_repeats", 0)), "repeated_observe"
            return 0, "observed"
        state["passive_observe_repeats"] = 0
        state.pop("last_passive_observe", None)
        if not pending.get("verifiable"):
            return unverified_repeat(pending)
        baseline = str(pending.get("fingerprint") or previous)
        if not baseline:
            return int(state.get("unchanged", 0)), "unknown"
        if fingerprint == baseline:
            state["unverified"] = 0
            unchanged_key = (
                target_ref,
                str(pending.get("signature") or ""),
            )
            region = pending.get("region")
            if state.get("last_unchanged_key") == unchanged_key and same_region(
                state.get("last_unchanged_region"), region
            ):
                state["unchanged"] = int(state.get("unchanged", 0)) + 1
            else:
                state["last_unchanged_key"] = unchanged_key
                state["unchanged"] = 1
            state["last_unchanged_region"] = region
            return state["unchanged"], "unchanged"
        state["unchanged"] = 0
        state["unverified"] = 0
        state.pop("last_unchanged_key", None)
        return 0, "changed"

    if (
        operation
        in {
            "click_element",
            "right_click",
            "open_menu",
            "select_option",
            "set_value",
            "click_at",
            "double_click",
            "scroll",
            "type_text",
            "press_key",
            "activate_app",
        }
        and status == "completed_known"
        and not result.error
        and target_ref
    ):
        state["pending"] = {
            "target_ref": target_ref,
            "fingerprint": str(fingerprints.get(target_ref) or ""),
            "signature": str(metadata.get("computer_action_signature") or ""),
            "requested_click_position": requested_click_position if operation == "click_element" else None,
            "region": metadata.get("computer_action_region"),
            "verifiable": bool(metadata.get("computer_progress_binding")),
        }
        feedback = metadata.get("computer_observation")
        if isinstance(feedback, dict):
            observation = feedback["computer"]
            return _observe_computer_action_progress(
                ToolResult(
                    title="Desktop feedback",
                    output="",
                    metadata={
                        **feedback,
                        "result_fingerprint": observation.get("result_fingerprint"),
                        "computer_progress_evidence": observation.get("progress_evidence"),
                    },
                ),
                state,
            )
        return int(state.get("unchanged", 0)), (
            "action_pending" if metadata.get("computer_progress_binding") else "verification_pending"
        )

    return int(state.get("unchanged", 0)), "ignored"


def _model_output_budget_partial(response: Any) -> bool:
    return str(getattr(response, "finish_reason", "") or "").strip().lower() == "partial_output_budget"


def _workflow_stage_uses_its_own_validation(agent: Any) -> bool:
    """Return whether the active turn is owned by a Workflow stage.

    Workflow stages are accepted or rejected after the worker returns by the
    template's deterministic validators (schema, required artifacts, files,
    review decision, and any plugin validators).  Running the generic Outcome
    semantic judge before those validators duplicates the acceptance boundary
    and can hide the actionable stage error behind a generic PARTIAL result.
    """

    trace_context = getattr(agent, "_active_tool_trace_context", None)
    if not isinstance(trace_context, dict):
        return False
    return bool(
        str(trace_context.get("workflow_run_id") or "").strip()
        and str(trace_context.get("workflow_stage_id") or "").strip()
        and str(trace_context.get("workflow_template_key") or "").strip()
    )


def _workflow_stage_min_iterations(agent: Any) -> int:
    if not _workflow_stage_uses_its_own_validation(agent):
        return 0
    return budget.workflow_stage_min_iterations(getattr(agent, "agent_info", None))


def _completed_workflow_report(tool_call: Any, result: ToolResult, *, pending_tools: bool) -> str:
    """Only the core workflow tool may directly deliver a committed report."""
    metadata = dict(result.metadata or {})
    if (
        pending_tools
        or str(getattr(tool_call, "tool_name", "")) != "workflow_run"
        or result.error
        or metadata.get("status") != "completed"
        or metadata.get("blocked_on")
        or metadata.get("async_stage_refs")
    ):
        return ""
    return str(metadata.get("workflow_direct_response") or "").strip()
