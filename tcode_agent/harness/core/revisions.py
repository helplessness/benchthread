"""Apply user-guidance contract revisions in claim order."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ...types import Message

if TYPE_CHECKING:
    from ...task.outcome_contract import OutcomeContract
    from ...task.outcome_planner import OutcomePlan
    from ..engine import AgentHarnessEngine


def _plan(revised_contract: OutcomeContract, revision_payload: dict[str, Any]) -> OutcomePlan:
    from ...task.outcome_planner import OutcomePlan

    proof_rank = {
        "P0": 0,
        "P1": 1,
        "P2": 2,
        "P3": 3,
        "P4": 4,
    }.get(revised_contract.required_proof_level, 0)
    level = (
        "V3"
        if revised_contract.risk_level in {"high", "critical"} or proof_rank >= 3
        else "V2"
        if proof_rank >= 2
        else "V1"
    )
    expected_targets = tuple(
        str(artifact.get("path") or "").strip()
        for criterion in revised_contract.success_criteria
        for artifact in criterion.expected_artifacts
        if str(artifact.get("path") or "").strip()
    )
    try:
        revision_confidence = max(
            0.0,
            min(
                1.0,
                float(revision_payload.get("confidence") or 0.0),
            ),
        )
    except (TypeError, ValueError):
        revision_confidence = 0.0
    revised_plan = OutcomePlan(
        contract=revised_contract,
        level=level,
        source="runtime_guidance",
        reason_code=str(revision_payload.get("reason") or "runtime_guidance_contract_revision"),
        formal_verification=(revised_contract.compatibility_mode == "native_v2"),
        confidence=revision_confidence,
        targets=expected_targets,
    )
    return revised_plan


def revise(
    engine: AgentHarnessEngine, item: Any, old_contract: OutcomeContract | None, *, user_message_id: str
) -> tuple[OutcomeContract, OutcomePlan, dict[str, Any]]:
    """Supersede evidence before publishing the new instruction."""
    from ...task.outcome_contract import OutcomeContract
    from ...task.outcome_revision import invalidate_superseded_message_verifications

    revision_payload = dict(item.contract_revision or {})
    revised_contract = OutcomeContract.compile(
        item.message,
        supplied=item.outcome_contract,
    )
    relationship = str(revision_payload.get("relationship") or "").strip().lower()
    classification = str(revision_payload.get("classification") or "").strip().upper()
    if relationship in {"replace", "weaken"} or classification == "GOAL_REPLACEMENT":
        engine._neutralize_superseded_turn_evidence(
            user_message_id=user_message_id,
            guidance_ids=[item.id],
        )
    if old_contract is not None:
        invalidate_superseded_message_verifications(
            engine.agent.messages,
            contract_id=str(getattr(old_contract, "contract_id", "") or ""),
            contract_version=int(getattr(old_contract, "version", 0) or 0),
            superseding_contract=revised_contract,
        )
        superseded = dict(getattr(engine.agent, "_superseded_outcome_contracts", {}) or {})
        superseded[
            (
                str(getattr(old_contract, "contract_id", "") or ""),
                int(getattr(old_contract, "version", 0) or 0),
            )
        ] = {
            "contract_version": revised_contract.version,
            "contract_id": revised_contract.contract_id,
            "goal_id": revised_contract.goal_id,
            "classification": str((item.contract_revision or {}).get("classification") or ""),
        }
        engine.agent._superseded_outcome_contracts = dict(list(superseded.items())[-64:])
    revised_plan = _plan(revised_contract, revision_payload)
    revision = {
        "guidance_id": item.id,
        "base_contract_id": str(getattr(old_contract, "contract_id", "") or ""),
        "base_contract_version": int(getattr(old_contract, "version", 0) or 0),
        "contract_id": revised_contract.contract_id,
        "contract_version": revised_contract.version,
        "goal_id": revised_contract.goal_id,
        "classification": str(revision_payload.get("classification") or ""),
    }
    return revised_contract, revised_plan, revision


def message(engine: AgentHarnessEngine, item: Any, turn_id: str, handoff: dict[str, Any]) -> Message:
    guidance_message = Message(
        role="user",
        content=item.message,
        id=item.client_request_id
        if getattr(item, "side_chat_source", None)
        else engine.agent._generate_id(),
        metadata={
            "guidance_handoff": handoff,
            **({"side_chat_source": source} if (source := getattr(item, "side_chat_source", None)) else {}),
            "guidance": {
                "id": item.id,
                "sequence": item.sequence,
                "mode": item.mode.value,
                "target_turn_id": turn_id,
                "applied_safe_point": item.claimed_safe_point,
                "contract_revision_id": str((item.contract_revision or {}).get("revision_id") or ""),
            },
        },
    )
    return guidance_message


def neutralize_superseded_turn_evidence(
    engine: AgentHarnessEngine,
    *,
    user_message_id: str,
    guidance_ids: list[str],
) -> int:
    """Keep old-goal tool history auditable without counting it for a replacement."""

    started = not bool(str(user_message_id or "").strip())
    changed = 0
    for message in list(getattr(engine.agent, "messages", []) or []):
        if str(getattr(message, "id", "") or "") == str(user_message_id or ""):
            started = True
            continue
        if not started:
            continue
        for tool_call in list(getattr(message, "tool_calls", []) or []):
            metadata = dict(getattr(tool_call, "metadata", {}) or {})
            existing_guidance_ids = [
                str(value or "").strip()
                for value in list(metadata.get("guidance_ids") or [])
                if str(value or "").strip()
            ]
            metadata.update(
                {
                    "superseded_by_guidance": True,
                    "semantic_disposition": "superseded_neutral",
                    "guidance_ids": list(dict.fromkeys(existing_guidance_ids + list(guidance_ids))),
                }
            )
            tool_call.metadata = metadata
            changed += 1
    return changed
