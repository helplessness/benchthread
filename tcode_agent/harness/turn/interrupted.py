"""Bounded delivery from completed work after an interruption or model timeout."""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any, Optional

from ...types import Message
from .policy import _workflow_stage_uses_its_own_validation

if TYPE_CHECKING:
    from ..engine import AgentHarnessEngine


def unwrap_task_result(content: str) -> str:
    text = str(content or "").strip()
    matches = re.findall(
        r"<task_result(?:\s+[^>]*)?>\s*(.*?)\s*</task_result>",
        text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if len(matches) == 1:
        text = matches[0].strip()
    fenced = re.fullmatch(
        r"```(?:json)?\s*(.*?)\s*```",
        text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    return fenced.group(1).strip() if fenced else text


def latest_successful_task_result(engine: AgentHarnessEngine, *, turn_start_index: int) -> str:
    for msg in reversed(engine.agent.messages[turn_start_index:]):
        if str(getattr(msg, "role", "") or "") != "tool":
            continue
        tool_calls = list(getattr(msg, "tool_calls", []) or [])
        if not tool_calls:
            continue
        tool_call = tool_calls[0]
        tool_name = str(getattr(tool_call, "tool_name", "") or "").strip()
        if tool_name not in {"task", "assign_task"}:
            continue
        if engine._tool_call_failed(tool_call):
            continue
        content = engine._unwrap_task_result(getattr(msg, "content", "") or "")
        if content:
            return content
    return ""


def latest_successful_tool_checkpoint(engine: AgentHarnessEngine, *, turn_start_index: int) -> str:
    completed_tools: list[str] = []
    artifact_paths: list[str] = []
    latest_preview = ""
    preferred_path_keys = {
        "output_path",
        "host_path",
        "record_path",
        "tables_extract_path",
        "full_text_md_path",
        "visual_manifest_path",
        "pdf_path",
    }

    def _collect_paths(value: Any, *, depth: int = 0) -> None:
        if depth > 4 or len(artifact_paths) >= 8:
            return
        if isinstance(value, dict):
            for key, item in value.items():
                if len(artifact_paths) >= 8:
                    return
                if str(key) in preferred_path_keys and isinstance(item, str):
                    path = item.strip()
                    if path and path not in artifact_paths:
                        artifact_paths.append(path)
                elif isinstance(item, (dict, list)):
                    _collect_paths(item, depth=depth + 1)
        elif isinstance(value, list):
            for item in value[:20]:
                _collect_paths(item, depth=depth + 1)

    for msg in reversed(engine.agent.messages[turn_start_index:]):
        if str(getattr(msg, "role", "") or "") != "tool":
            continue
        tool_calls = list(getattr(msg, "tool_calls", []) or [])
        for tool_call in tool_calls:
            if engine._tool_call_failed(tool_call):
                continue
            tool_name = str(getattr(tool_call, "tool_name", "") or "").strip()
            if tool_name and tool_name not in completed_tools:
                completed_tools.append(tool_name)
            _collect_paths(dict(getattr(tool_call, "metadata", {}) or {}))
        if not latest_preview:
            content = str(getattr(msg, "content", "") or "").strip()
            if content:
                latest_preview = (
                    content if len(content) <= 2400 else content[:2400] + " ...[preview truncated]"
                )
        if len(completed_tools) >= 6 and (artifact_paths or latest_preview):
            break

    if not completed_tools or (not artifact_paths and not latest_preview):
        return ""
    lines = [
        "子代理已完成工具步骤，但最终模型整理响应超时。以下为可恢复的部分结果。",
        "- status: partial",
        f"- completed_tools: {', '.join(reversed(completed_tools))}",
    ]
    if artifact_paths:
        lines.append("- artifact_paths:")
        lines.extend(f"  - {path}" for path in artifact_paths)
    if latest_preview:
        lines.extend(["- latest_tool_preview:", latest_preview])
    return "\n".join(lines)


def task_result_timeout_fallback_block_reason(engine: AgentHarnessEngine, *, turn_start_index: int) -> str:
    validation = getattr(engine.agent, "_last_outcome_validation", {}) or {}
    if isinstance(validation, dict) and validation.get("verdict") == "repair":
        return "outcome_validation_repair"
    for msg in reversed(engine.agent.messages[turn_start_index:]):
        if str(getattr(msg, "role", "") or "") != "user":
            continue
        content = str(getattr(msg, "content", "") or "").lstrip()
        if content.startswith("[OUTCOME VALIDATION REPAIR]"):
            return "outcome_repair_prompt"
    return ""


def contract_compatible_timeout_fallback(
    engine: AgentHarnessEngine,
    *,
    content: str,
    source: str,
    error: BaseException,
    contract: Any,
) -> tuple[str, Any]:
    """Return a recoverable partial result without violating the output contract.

    Plain-message contracts can use the completed tool/task result directly. For a
    JSON-only contract without a formal schema, preserve that result in a generic
    partial-result envelope. A declared JSON schema remains authoritative: if the
    envelope does not validate, the caller must fail instead of inventing fields.
    """
    from ...guard import validate_outcome_deterministic

    schema_validator = getattr(
        engine.agent,
        "_validate_json_schema_text",
        None,
    )
    validation = validate_outcome_deterministic(
        content,
        contract,
        schema_validator=schema_validator,
    )
    if validation.verdict == "pass":
        return content, validation

    partial_policy = str(getattr(contract, "partial_result_policy", "") or "").strip().lower()
    if partial_policy != "return_partial_with_warnings":
        return "", validation

    required_deliverables = [
        item
        for item in (getattr(contract, "deliverables", []) or [])
        if bool(getattr(item, "required", True))
    ]
    requires_json = any(
        str(getattr(item, "kind", "") or "").strip().lower() == "json" for item in required_deliverables
    )
    if not requires_json:
        return "", validation

    partial_content = json.dumps(
        {
            "status": "partial",
            "outcome_status": "partial",
            "source": f"{source}_partial_envelope",
            "completed_result": content,
            "warnings": [
                "Final model synthesis timed out; this response preserves the latest "
                "completed task or tool result.",
                str(error)[:1000],
            ],
        },
        ensure_ascii=False,
    )
    partial_validation = validate_outcome_deterministic(
        partial_content,
        contract,
        schema_validator=schema_validator,
    )
    if partial_validation.verdict != "pass":
        return "", validation
    return partial_content, partial_validation


async def finalize_from_task_result_after_llm_timeout(
    engine: AgentHarnessEngine,
    *,
    user_message: str,
    turn_start_index: int,
    turn_id: str,
    user_message_id: str,
    parent_id: str,
    error: BaseException,
    contract: Any = None,
) -> Optional[Message]:
    if not engine._is_llm_timeout_error(error):
        return None
    block_reason = engine._task_result_timeout_fallback_block_reason(
        turn_start_index=turn_start_index,
    )
    if block_reason:
        engine._append_session_event(
            "turn.llm_timeout_fallback_skipped",
            payload={
                "turn_id": turn_id,
                "error": str(error)[:1000],
                "reason": block_reason,
            },
            metadata={"recovered": False},
        )
        return None
    content = engine._latest_successful_task_result(
        turn_start_index=turn_start_index,
    )
    source = "latest_successful_task_result"
    if not content:
        content = engine._latest_successful_tool_checkpoint(
            turn_start_index=turn_start_index,
        )
        source = "latest_successful_tool_checkpoint"
    if not content:
        return None
    if contract is not None:
        compatible_content, validation = engine._contract_compatible_timeout_fallback(
            content=content,
            source=source,
            error=error,
            contract=contract,
        )
        if not compatible_content:
            engine._append_session_event(
                "turn.llm_timeout_fallback_skipped",
                payload={
                    "turn_id": turn_id,
                    "error": str(error)[:1000],
                    "reason": "fallback_candidate_failed_contract",
                    "validation": validation.to_dict(),
                },
                metadata={"recovered": False},
            )
            return None
        if compatible_content != content:
            source = f"{source}_partial_envelope"
            content = compatible_content
    final_msg = Message(
        role="assistant",
        content=content,
        id=engine.agent._generate_id(),
        parent_id=parent_id,
    )
    engine.agent.messages.append(final_msg)
    engine._append_session_event(
        "turn.llm_timeout_fallback",
        payload={
            "turn_id": turn_id,
            "error": str(error)[:1000],
            "source": source,
        },
        metadata={"recovered": True},
    )
    engine.agent._last_outcome_status = "partial"
    engine.agent._last_outcome_validation = {
        "verdict": "partial",
        "failed_criteria": ["final model synthesis timed out"],
        "warnings": [str(error)[:1000]],
        "validator": "timeout_fallback",
    }
    return await engine._finalize_turn(
        user_message=user_message,
        final_message=final_msg,
        turn_messages=engine.agent.messages[turn_start_index:],
        turn_id=turn_id,
        user_message_id=user_message_id,
        completion_state="partial",
    )


def can_deliver_interrupted_turn(engine: AgentHarnessEngine, contract: Any) -> bool:
    from ...runtime.async_resume import active_resume
    from ...tools.builtin.goal_checkpoint import goal_checkpoint_active

    return (
        not engine.agent._abort_event.is_set()
        and not goal_checkpoint_active.get()
        and not getattr(engine.agent, "_goal_queue_preparation", False)
        and not active_resume.get()
        and not getattr(engine.agent, "_active_async_completion_receipt", None)
        and not _workflow_stage_uses_its_own_validation(engine.agent)
        and contract is not None
        and contract.partial_result_policy == "return_partial_with_warnings"
        and not any(item.required and item.kind == "json" for item in contract.deliverables)
    )


async def deliver_interrupted_turn(
    engine: AgentHarnessEngine,
    *,
    user_message: str,
    user_msg: Message,
    turn_id: str,
    turn_start_index: int,
    contract: Any,
    reason: str,
    stage: str,
    draft: Message | None = None,
    skipped: int = 0,
    error: BaseException | None = None,
    pending_check: str = "",
) -> Message:
    from ...guard.deterministic_verifiers import verified_publication_links
    from ...runtime.evidence_ledger import EvidenceLedger
    from ...runtime.partial_delivery import STOP_LABELS, interruption_summary

    messages = engine.agent.messages[turn_start_index:]
    ledger = EvidenceLedger.from_messages(messages, ordinary_source_review=True)
    links = verified_publication_links(contract, ledger, engine.agent.workdir)
    browser = getattr(engine, "_browser_loop", None)
    content, has_progress = interruption_summary(
        messages,
        ledger,
        reason=reason,
        stage=stage,
        publication_links=links,
        draft=draft.content if draft is not None else "",
        skipped=skipped,
        pending_check=pending_check,
        browser_receipts=browser.receipts if browser and browser.user_id == user_msg.id else None,
    )
    final = (
        draft
        if draft is not None
        else Message(
            role="assistant", content=content, id=engine.agent._generate_id(), parent_id=user_msg.id
        )
    )
    if draft is None:
        engine.agent.messages.append(final)
    final.content = content
    final.metadata["partial_delivery"] = {"reason": reason, "stage": stage, "unexecuted": skipped}
    engine.agent._last_proof_pack = {}
    engine.agent._last_outcome_validation = {
        "verdict": "partial",
        "verification_status": "PARTIAL" if has_progress else "UNVERIFIED",
        "goal_status": "UNVERIFIED",
        "confidence": 0.0,
        "validator": "interrupted_delivery",
        "findings": [{"status": "unverified", "title": "最终结果未完成", "reason": STOP_LABELS[reason]}],
    }
    # Only record exception types, never response content, URL credentials or raw stack traces.
    cause = error.__cause__ if error else None
    engine._append_session_event(
        "turn.interrupted_delivery",
        payload={
            **final.metadata["partial_delivery"],
            "turn_id": turn_id,
            "error_type": type(error).__name__ if error else "",
            "transport_error_type": type(cause.__cause__ or cause).__name__ if cause else "",
        },
    )
    return await engine._finalize_turn(
        user_message=user_message,
        final_message=final,
        turn_messages=engine.agent.messages[turn_start_index:],
        turn_id=turn_id,
        user_message_id=user_msg.id,
        completion_state=(
            "failed" if not has_progress and reason in {"model_connection", "model_timeout"} else "partial"
        ),
    )
