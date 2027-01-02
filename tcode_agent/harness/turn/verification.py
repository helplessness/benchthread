"""Outcome evidence, host receipts, verification limits and proof events."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

from ...types import Message
from ..model.response import UNEXECUTED_TOOL_TEXT
from .policy import _workflow_stage_uses_its_own_validation

if TYPE_CHECKING:
    from ...guard.outcome_guard import OutcomeValidationResult
    from ...runtime.evidence_ledger import EvidenceLedger
    from ...task.outcome_contract import OutcomeContract
    from ..engine import AgentHarnessEngine


def continuation_result(
    contract: OutcomeContract, async_receipt: dict[str, Any]
) -> OutcomeValidationResult:
    """Only the host-owned completion receipt can verify a resumed result."""
    from ...guard.outcome_guard import OutcomeValidationResult

    criterion_id = str(
        getattr(
            (list(getattr(contract, "success_criteria", []) or []) or [None])[0],
            "criterion_id",
            "async_completion_receipt",
        )
        or "async_completion_receipt"
    )
    if async_receipt.get("validated") is True:
        validation = OutcomeValidationResult(
            verdict="pass",
            validator="deterministic",
            criterion_results=[
                {
                    "criterion_id": criterion_id,
                    "status": "pass",
                    "reason_code": "trusted_async_completion_receipt",
                    "evidence_refs": [str(async_receipt.get("event_id") or "")],
                    "artifact_refs": [str(async_receipt.get("bundle_id") or "")]
                    if str(async_receipt.get("bundle_id") or "")
                    else [],
                    "observations": [
                        "host_recorded_completion",
                        "job_protocol_result_validated",
                    ],
                }
            ],
            goal_status="SATISFIED",
            proof_level="P1",
            required_proof_level="P1",
            achieved_proof_level="P1",
            verification_status="VERIFIED",
            confidence=1.0,
            confidence_components={
                "objective_checks": 1.0,
                "evidence_coverage": 1.0,
                "independent_validator": 1.0,
                "agreement": 1.0,
            },
            validator_confidence=1.0,
        )
    else:
        validation = OutcomeValidationResult(
            verdict="blocked",
            failed_criteria=[criterion_id],
            warnings=[
                "The continuation prompt did not match an available host-owned async completion event."
            ],
            validator="deterministic",
            criterion_results=[
                {
                    "criterion_id": criterion_id,
                    "status": "fail",
                    "reason_code": "missing_trusted_async_completion_receipt",
                    "evidence_refs": [],
                    "artifact_refs": [],
                    "observations": [],
                }
            ],
            goal_status="BLOCKED",
            proof_level="P1",
            required_proof_level="P1",
            achieved_proof_level="P0",
            verification_status="UNVERIFIED",
            confidence=0.0,
            validator_confidence=1.0,
        )
    return validation


def _turn_evidence(agent, start: int, session) -> list[Message]:
    """Read original receipts only for the exact turn that crossed a snapshot."""
    recent = agent.messages[start:]
    if not recent or not getattr(session, "display_messages", None):
        return recent
    from ...message_context import is_real_user_message
    from ...session.manager import SessionManager

    user = recent[0]
    if not user.id or not is_real_user_message(user, include_image_only=True):
        return recent
    summary = next((m for m in agent.messages[:start] if getattr(m, "summary", False)), None)
    if not summary or (summary.metadata or {}).get("through_user_message_id") != user.id:
        return recent
    # The model only gets the bounded tail. Verification still needs the
    # original, untrimmed evidence for this turn, never another turn's work.
    original = SessionManager.visible_messages(session, current_messages=agent.messages)
    position = next((i for i, m in enumerate(original) if m.id == user.id), None)
    if position is None or original[position].content != user.content or any(
        is_real_user_message(m, include_image_only=True) for m in original[position + 1:]
    ):
        return recent
    return original[position:]


def collect_evidence(
    engine: AgentHarnessEngine,
    contract: OutcomeContract,
    turn_start_index: int,
    session: Any,
    async_receipt: dict[str, Any],
) -> tuple[EvidenceLedger, list[Message], bool]:
    """Build the current turn's evidence before calling the ordinary or goal verifier."""
    from ...runtime.async_resume import active_resume
    from ...runtime.evidence_ledger import EvidenceLedger
    from ...tools.builtin.goal_checkpoint import goal_checkpoint_active

    ordinary_chat = (
        not goal_checkpoint_active.get()
        and not active_resume.get()
        and not async_receipt
        and not _workflow_stage_uses_its_own_validation(engine.agent)
    )
    ordinary_sources = (
        ordinary_chat
        and not any(d.required and d.kind != "message" for d in contract.deliverables)
        and not any(c.required and c.expected_artifacts for c in contract.success_criteria)
    )
    turn_messages = _turn_evidence(engine.agent, turn_start_index, session)
    ledger = EvidenceLedger.from_messages(
        turn_messages,
        turn_id=str(getattr(engine, "_active_guidance_turn_id", "") or ""),
        include_web_evidence=ordinary_sources,
        ordinary_source_review=ordinary_sources,
    )
    local_queue = any(entry.references.get("local_queue_receipt") for entry in ledger.entries)
    ledger.ordinary_source_review = ordinary_sources and not local_queue
    if ledger.ordinary_source_review and turn_start_index > 0:
        from ...message_context import preceding_side_notes

        ledger.prior_side_notes = preceding_side_notes(
            engine.agent.messages[max(0, turn_start_index - 8) : turn_start_index]
        )
        plan = getattr(engine.agent, "_active_outcome_plan", None)
        if not ledger.prior_side_notes and getattr(plan, "contract", None) is contract:
            ledger.continuation = getattr(plan, "continuation", None)
    planning = (contract.metadata or {}).get("planning")
    automatic = not local_queue and isinstance(planning, dict) and planning.get("source") == "automatic"
    file_delivery = (
        automatic
        and planning.get("reason_code") == "explicit_file_mutation_target"
        and any(c.required and c.expected_artifacts for c in contract.success_criteria)
    )
    json_reply = automatic and planning.get("reason_code") == "structured_output_requirement"
    if ordinary_chat and (ledger.ordinary_source_review or file_delivery or json_reply):
        from ...runtime.goal_evidence import attach_ordinary_reads

        attach_ordinary_reads(
            ledger, turn_messages, getattr(engine.agent, "workdir", None), file_delivery=file_delivery
        )
    elif (
        goal_checkpoint_active.get()
        and not local_queue
        and not active_resume.get()
        and not async_receipt
        and (file_delivery or engine._goal_has_chat_deliverable(contract))
    ):
        from ...runtime.goal_evidence import attach_goal_turn_reads

        attach_goal_turn_reads(
            ledger,
            turn_messages,
            session,
            file_history=engine.agent.messages[:turn_start_index] if file_delivery else None,
        )
    return ledger, turn_messages, ordinary_chat and not local_queue


def observe_only(
    engine: AgentHarnessEngine,
    content: str,
    contract: OutcomeContract,
    ledger: EvidenceLedger,
    enforce_v2: bool,
) -> OutcomeValidationResult:
    """Collect deterministic observations without enforcing the shadow verdict."""
    from ...guard import validate_outcome_deterministic
    from ...guard.outcome_guard import OutcomeValidationResult

    shadow = validate_outcome_deterministic(
        content,
        contract,
        ledger=ledger,
        schema_validator=engine.agent._validate_json_schema_text,
        workspace_root=str(getattr(engine.agent, "workdir", "") or ""),
        enforce_v2=enforce_v2,
    )
    validation = OutcomeValidationResult(
        verdict="pass",
        failed_criteria=list(shadow.failed_criteria),
        unsupported_claims=list(shadow.unsupported_claims),
        missing_deliverables=list(shadow.missing_deliverables),
        warnings=["Outcome Guard is disabled; this Proof Pack is observational only."],
        validator="disabled",
        criterion_results=list(shadow.criterion_results),
        goal_status="UNVERIFIED",
        proof_level=contract.required_proof_level,
        required_proof_level=contract.required_proof_level,
        achieved_proof_level=shadow.achieved_proof_level,
    )
    return validation


def apply_limits(
    engine: AgentHarnessEngine,
    validation: OutcomeValidationResult,
    contract: OutcomeContract,
    turn_start_index: int,
    *,
    terminal_blocked: bool,
    repair_attempt: int,
    mode: str,
) -> None:
    """Apply terminal/readback limits before computing advisory status and remaining retries."""
    if terminal_blocked and validation.verification_status == "VERIFIED":
        # A good explanation of the stop does not verify completion of the blocked operation.
        validation.verdict = "partial"
        validation.verification_status = "PARTIAL"
        validation.goal_status = "UNVERIFIED"
        validation.confidence = min(validation.confidence, 0.69)
        validation.warnings.append("本轮工具执行受阻，已保留可交付的部分。")
    if repair_attempt:
        unread = engine._report_repair_readback(turn_start_index)
        if unread:
            validation.verdict = "partial"
            validation.verification_status = "PARTIAL"
            validation.goal_status = "ACTIVE"
            validation.confidence = min(validation.confidence, 0.69)
            validation.failed_criteria.append("最终版本缺少完整读回：" + ", ".join(sorted(unread)))
    from ...guard.outcome_guard import (
        advisory_outcome_validation,
        verification_repair_limit,
    )

    advisory_outcome_validation(validation, mode)
    contract.max_repair_attempts = min(contract.max_repair_attempts, verification_repair_limit(mode))


def validation_events(
    contract: OutcomeContract,
    validation: OutcomeValidationResult,
    payload: dict[str, Any],
    ledger: EvidenceLedger,
    *,
    repair_attempt: int,
    guard_is_enabled: bool,
) -> list[dict[str, Any]]:
    """One ordered journal write for all criteria, the verdict and the goal event."""
    events = []
    for criterion_result in validation.criterion_results:
        events.append(
            dict(
                event_type="outcome.criterion.verification_completed",
                payload={
                    "contract_id": contract.contract_id,
                    "goal_id": contract.goal_id,
                    "criterion_result": dict(criterion_result),
                    "required_proof_level": validation.required_proof_level,
                    "achieved_proof_level": validation.achieved_proof_level,
                    "repair_attempt": repair_attempt,
                },
                metadata={
                    "criterion_id": str(criterion_result.get("criterion_id") or ""),
                    "status": str(criterion_result.get("status") or ""),
                },
            )
        )
    events.append(
        dict(
            event_type="turn.outcome_validation",
            payload={
                "validation": payload,
                "contract": contract.to_dict(),
                "evidence": ledger.compact(max_entries=20),
                **(
                    {"applied_user_guidance": list(ledger.applied_user_guidance)}
                    if ledger.applied_user_guidance
                    else {}
                ),
                "repair_attempt": repair_attempt,
            },
            metadata={"verdict": validation.verdict},
        )
    )
    if guard_is_enabled:
        if validation.verification_status == "NOT_REQUIRED" and validation.verdict == "pass":
            event_type = "outcome.goal.verification_not_required"
        elif validation.goal_status == "SATISFIED":
            event_type = "outcome.goal.satisfied"
        else:
            event_type = "outcome.goal.verification_failed"
        events.append(
            dict(
                event_type=event_type,
                payload={
                    "contract_id": contract.contract_id,
                    "goal_id": contract.goal_id,
                    "goal_status": validation.goal_status,
                    "verdict": validation.verdict,
                    "required_proof_level": validation.required_proof_level,
                    "achieved_proof_level": validation.achieved_proof_level,
                    "repair_attempt": repair_attempt,
                },
                metadata={"goal_status": validation.goal_status},
            )
        )
    return events


def store_proof_pack(
    engine: AgentHarnessEngine,
    *,
    content: str,
    contract: Any,
    validation: Any,
    ledger: Any,
) -> dict[str, Any]:
    """Build one redacted Proof Pack projection and append its canonical event."""

    from ...runtime.proof_pack import ProofPack

    proof_pack = ProofPack.build(
        contract=contract,
        validation=validation,
        ledger=ledger,
        candidate=content,
        workspace_root=str(getattr(engine.agent, "workdir", "") or "") or None,
    )
    proof_payload = {
        "json": proof_pack.to_dict(),
        "markdown": proof_pack.to_markdown(),
    }
    engine.agent._last_proof_pack = proof_payload
    engine._append_session_event(
        "outcome.proof_pack.generated",
        payload={
            "contract_id": contract.contract_id,
            "goal_id": contract.goal_id,
            "proof_pack": proof_payload["json"],
        },
        metadata={
            "proof_pack_id": proof_payload["json"].get("proof_pack_id", ""),
            "goal_status": proof_payload["json"].get("outcome", {}).get("status", ""),
            "achieved_proof_level": proof_payload["json"]
            .get("outcome", {})
            .get("achieved_proof_level", "P0"),
        },
    )
    return proof_payload


def outcome_repair_prompt(contract: Any, validation: Any, *, applied_guidance: tuple[str, ...] = ()) -> str:
    payload = {
        "goal": contract.goal,
        "applied_user_guidance": applied_guidance,
        "failed_criteria": validation.failed_criteria,
        "unsupported_claims": validation.unsupported_claims,
        "missing_deliverables": validation.missing_deliverables,
        "repair_instructions": validation.repair_instructions,
        "criteria": [
            {"id": item.criterion_id, "description": item.description}
            for item in getattr(contract, "success_criteria", [])
            if item.criterion_id in validation.failed_criteria
        ],
    }
    return (
        "[OUTCOME VALIDATION REPAIR]\n"
        "The candidate response is not yet an acceptable final deliverable. "
        "Revise it to satisfy the current user request and the validation report. "
        "Preserve working parts of the candidate, including applied user guidance. "
        "If guidance conflicts with the original request, follow the latest applicable guidance. "
        "Do not describe progress as completion. Reuse existing tool evidence; call "
        "additional tools only when required evidence is genuinely missing. Return the "
        "actual requested deliverable, not a plan or an offer to continue. "
        "Do not call question to ask for acceptance of the result: deliver the revised "
        "candidate for host validation; any outcome confirmation belongs to its result card.\n\n"
        + json.dumps(payload, ensure_ascii=False)
    )


def local_report_repair_paths(engine: AgentHarnessEngine, turn_start_index: int) -> dict[str, set[str]]:
    """Repair only local text reports already written in this turn, with existing sources."""
    if not getattr(engine.agent, "workdir", None):
        return {"read": set(), "write": set()}
    root = Path(engine.agent.workdir).resolve()
    paths: dict[str, set[str]] = {"read": set(), "write": set()}
    for message in engine.agent.messages[turn_start_index:]:
        for call in message.tool_calls or []:
            if call.tool_name not in paths or engine._tool_call_failed(call):
                continue
            if getattr(call.state, "value", call.state) != "completed":
                continue
            raw = str((call.arguments or {}).get("filePath") or "")
            path = engine._local_report_repair_path(raw)
            if (
                path
                and path.suffix.lower() in {".md", ".txt", ".rst"}
                and path.is_file()
                and path.is_relative_to(root)
            ):
                paths["read"].add(str(path))
                if call.tool_name == "write":
                    paths["write"].add(str(path))
    return paths if paths["write"] else {"read": set(), "write": set()}


def repair_protocol_fallback(content: str, previous_candidate: str) -> Optional[str]:
    if not UNEXECUTED_TOOL_TEXT.search(content or ""):
        return None
    return (
        previous_candidate.strip()
        + "\n\n修订未执行：模型返回了非正式工具片段，未据此写入文件。已有文件保留，当前结果仍需完成审查。"
    ).strip()


def local_report_repair_path(engine: AgentHarnessEngine, raw: str) -> Optional[Path]:
    if not raw or "://" in raw:
        return None
    root = Path(engine.agent.workdir).resolve()
    if raw.startswith("/workspace/"):
        raw = raw[len("/workspace/") :]
    try:
        return (root / raw).resolve()
    except (OSError, ValueError):
        return None


def report_repair_calls_allowed(
    engine: AgentHarnessEngine, calls, paths, remaining: int, *, pending_reads=None, written=None
) -> bool:
    if not calls or len(calls) > remaining:
        return False
    pending = set(pending_reads or ())
    changed = set(written or ())
    has_write = False
    reads: set[str] = set()
    writes: set[str] = set()
    for call in calls:
        if not isinstance(call, dict):
            return False
        function = call.get("function") or {}
        arguments = function.get("arguments")
        if not isinstance(arguments, dict):
            return False
        name = function.get("name")
        path = engine._local_report_repair_path(str(arguments.get("filePath") or ""))
        if path is None or str(path) not in paths.get(name, set()):
            return False
        if name == "write":
            if str(path) in changed:
                return False
            changed.add(str(path))
            pending.add(str(path))
            writes.add(str(path))
            has_write = True
        elif name == "read":
            reads.add(str(path))
    # Reserve actual future read calls; proposed parallel reads cannot prove a
    # preceding write was observed. Do not spend the final slot on a write.
    if reads & writes or (has_write and len(calls) + len(pending) > remaining):
        return False
    return True


def report_repair_readback(engine: AgentHarnessEngine, turn_start_index: int) -> set[str]:
    from ...subtask_handoff import build_subtask_tool_trace, report_revision_evidence

    by_path: dict[str, list] = {}
    for entry in build_subtask_tool_trace(engine.agent.messages[turn_start_index:]):
        path = engine._local_report_repair_path(str((entry.get("arguments") or {}).get("filePath") or ""))
        if path is not None:
            by_path.setdefault(str(path), []).append(
                {
                    **entry,
                    "arguments": {
                        "filePath": str(path),
                        **{k: v for k, v in entry.get("arguments", {}).items() if k != "filePath"},
                    },
                }
            )
    # Check each file independently; the shared receipt's display cap must
    # not hide outstanding reads when more than ten reports were written.
    return {path for path, trace in by_path.items() if report_revision_evidence(trace)["unread_file_count"]}


def goal_has_chat_deliverable(engine: AgentHarnessEngine, contract: OutcomeContract) -> bool:
    from ...tools.builtin.goal_checkpoint import goal_checkpoint_active

    if goal_checkpoint_active.get() and getattr(engine.agent, "_goal_text_repair", False) is True:
        # The supervisor has already classified the original deliverable.
        # Quoting a file name in its draft must not turn a chat revision into file work.
        return True
    return (
        goal_checkpoint_active.get()
        and not _workflow_stage_uses_its_own_validation(engine.agent)
        and all(not item.required or item.kind in {"message", "json"} for item in contract.deliverables)
        and not any(item.required and item.expected_artifacts for item in contract.success_criteria)
    )


def goal_has_verified_files(
    engine: AgentHarnessEngine, contract: OutcomeContract, validation: OutcomeValidationResult
) -> bool:
    """An actual file delivery may request final goal review without a checkpoint."""
    from ...tools.builtin.goal_checkpoint import goal_checkpoint_active

    if (
        not goal_checkpoint_active.get()
        or _workflow_stage_uses_its_own_validation(engine.agent)
        or validation.verdict != "pass"
        or validation.verification_status != "VERIFIED"
        or validation.needs_user_confirmation
        or validation.failed_criteria
        or validation.missing_deliverables
        or validation.unsupported_claims
    ):
        return False
    planning = (contract.metadata or {}).get("planning") or {}
    if (
        not isinstance(planning, dict)
        or planning.get("source") != "automatic"
        or planning.get("reason_code") != "explicit_file_mutation_target"
    ):
        return False
    required = {
        c.criterion_id
        for c in contract.success_criteria
        if c.required and c.expected_artifacts and "artifact_changed" in c.verifier_refs
    }
    passed = {
        item.get("criterion_id") for item in validation.criterion_results if item.get("status") == "pass"
    }
    return bool(required) and required <= passed


async def check_final_answer_guards(
    engine: AgentHarnessEngine,
    assistant_msg: Message,
    *,
    turn_start_index: int,
    turn_id: str,
    user_message_id: str,
    iteration: int,
    contract: OutcomeContract | None = None,
) -> Optional[Message]:
    """Record missing-evidence warnings without delaying final delivery."""
    from ...guard import (
        check_thin_trace,
        check_hallucinated_tool_refs,
        guard_enabled,
    )
    from ...tools.capabilities import _CAPABILITY_MAP

    if not guard_enabled():
        return None
    turn_msgs = _turn_evidence(engine.agent, turn_start_index, getattr(engine.agent, "_existing_session", None))
    should_block, hint = check_thin_trace(turn_msgs, _CAPABILITY_MAP, contract=contract)
    if not should_block and hint:
        assistant_msg.metadata = {**(assistant_msg.metadata or {}), "unverified_delivery": hint}
    if should_block:
        # Missing result evidence is advisory; execution permissions and input
        # validation remain enforced at their own boundaries.
        assistant_msg.metadata = {**(assistant_msg.metadata or {}), "validation_warnings": [hint]}
        engine._append_session_event("turn.final_answer_warning", payload={"warning": hint})
        return None
    warning = check_hallucinated_tool_refs(
        final_content=assistant_msg.content,
        turn_messages=turn_msgs,
        all_tool_ids=set(_CAPABILITY_MAP.keys()),
    )
    if warning:
        # Keep verification notes out of user content, including plain JSON
        # requests without a formal response schema and future turn context.
        assistant_msg.metadata = {**(assistant_msg.metadata or {}), "unverified_tool_use": warning}
        engine._append_session_event("turn.hallucinated_tool_warning", payload={"warning": warning})
    return None


def merge_delivery_findings(engine: AgentHarnessEngine, assistant_msg, validation):
    metadata = assistant_msg.metadata or {}
    warning = metadata.get("unverified_tool_use")
    if warning and validation.validator != "disabled" and warning not in validation.warnings:
        validation.warnings.append(warning)
        engine.agent._last_outcome_validation.update(validation.to_dict())
    if not getattr(validation, "advisory", False):
        return
    failures = metadata.get("validation_warnings", [])
    if failures:
        validation.failed_criteria.extend(failures)
        validation.verification_status = "PARTIAL"
        validation.confidence = min(validation.confidence, 0.69)
    elif (
        metadata.get("unverified_delivery")
        and validation.verification_status == "NOT_REQUIRED"
        and validation.validator != "disabled"
    ):
        # Only annotate an observational result. Never override independent validation.
        validation.warnings.append(metadata["unverified_delivery"])
        validation.verification_status = "UNVERIFIED"
    else:
        return
    engine.agent._last_outcome_validation.update(validation.to_dict())
