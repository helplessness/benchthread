"""Terminal message grounding and proof projection before the final journal write."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ...types import Message

if TYPE_CHECKING:
    from ..engine import AgentHarnessEngine


def attach_grounding(
    engine: AgentHarnessEngine, final_message: Message, turn_messages: list[Message]
) -> None:
    grounding = dict(getattr(engine.agent, "_last_research_grounding", {}) or {})
    grounding_sources = list(grounding.get("sources") or [])
    for message in turn_messages:
        for tool_call in list(getattr(message, "tool_calls", []) or []):
            metadata = dict(getattr(tool_call, "metadata", {}) or {})
            tool_grounding = metadata.get("research_grounding")
            if isinstance(tool_grounding, dict):
                grounding_sources.extend(list(tool_grounding.get("sources") or []))
    if grounding or grounding_sources:
        deduped_sources: list[dict[str, Any]] = []
        seen_sources: set[tuple[str, str, str]] = set()
        for source in grounding_sources:
            if not isinstance(source, dict):
                continue
            marker = (
                str(source.get("asset_id") or ""),
                str(source.get("object_id") or ""),
                str(source.get("chunk_id") or ""),
            )
            if marker in seen_sources:
                continue
            seen_sources.add(marker)
            deduped_sources.append(dict(source))
        grounding["schema"] = "tcode.research-grounding.v1"
        grounding["sources"] = deduped_sources[:24]
        final_message.research_grounding = grounding


def _ensure_proof(
    engine: AgentHarnessEngine,
    active_contract: Any,
    final_message: Message,
    turn_messages: list[Message],
    normalized_completion: str,
) -> None:
    from ...runtime.evidence_ledger import EvidenceLedger
    from ...runtime.proof_pack import proof_pack_enabled

    if (
        proof_pack_enabled()
        and active_contract is not None
        and not dict(getattr(engine.agent, "_last_proof_pack", {}) or {})
    ):
        validation_payload = dict(getattr(engine.agent, "_last_outcome_validation", {}) or {})
        validation_payload.setdefault(
            "verdict",
            {
                "completed": "pass",
                "partial": "partial",
                "blocked": "blocked",
                "failed": "partial",
                "cancelled": "blocked",
            }.get(normalized_completion, "partial"),
        )
        validation_payload.setdefault("validator", "terminal_fallback")
        proof_payload = engine._store_proof_pack(
            content=str(getattr(final_message, "content", "") or ""),
            contract=active_contract,
            validation=validation_payload,
            ledger=EvidenceLedger.from_messages(turn_messages),
        )
        validation_payload["proof_pack"] = proof_payload
        engine.agent._last_outcome_validation = validation_payload


def project_verification(
    engine: AgentHarnessEngine,
    final_message: Message,
    turn_messages: list[Message],
    normalized_completion: str,
) -> None:
    """Expose only public findings. A superseded contract can never retain a verified badge."""
    active_contract = getattr(engine.agent, "_active_outcome_contract", None)
    _ensure_proof(engine, active_contract, final_message, turn_messages, normalized_completion)
    from ...guard import public_outcome_projection

    validation_payload = dict(getattr(engine.agent, "_last_outcome_validation", {}) or {})
    if not validation_payload:
        plan = getattr(engine.agent, "_active_outcome_plan", None)
        validation_payload = {
            "validator": "terminal_fallback",
            "verdict": ("pass" if normalized_completion == "completed" else normalized_completion),
            "verification_status": (
                "NOT_REQUIRED"
                if plan is not None and not bool(getattr(plan, "formal_verification", False))
                else ("PARTIAL" if normalized_completion in {"partial", "failed"} else "UNVERIFIED")
            ),
            "confidence": 0.5 if normalized_completion == "completed" else 0.0,
        }
        engine.agent._last_outcome_validation = validation_payload
    public_verification = public_outcome_projection(validation_payload)
    if active_contract is not None:
        public_verification.update(
            {
                "contract_id": str(getattr(active_contract, "contract_id", "") or ""),
                "contract_version": int(getattr(active_contract, "version", 0) or 0),
            }
        )
        superseded_by = dict(getattr(engine.agent, "_superseded_outcome_contracts", {}) or {}).get(
            (
                public_verification["contract_id"],
                public_verification["contract_version"],
            )
        )
        if isinstance(superseded_by, dict):
            superseding_contract = dict(superseded_by)
            public_verification.update(
                {
                    "verification_status": "UNVERIFIED",
                    "confidence": 0.0,
                    "superseded": True,
                    "superseded_by_contract_version": int(
                        superseding_contract.get("contract_version", 0) or 0
                    ),
                }
            )
            if superseding_contract.get("contract_id"):
                public_verification["superseded_by_contract_id"] = str(superseding_contract["contract_id"])
            if superseding_contract.get("goal_id"):
                public_verification["superseded_by_goal_id"] = str(superseding_contract["goal_id"])
    final_message.verification = public_verification


def checkpoint_extra(engine: AgentHarnessEngine, final_message: Message, turn_id: str) -> dict[str, Any]:
    return {
        "outcome_status": str(getattr(engine.agent, "_last_outcome_status", "") or ""),
        "outcome_validation": dict(getattr(engine.agent, "_last_outcome_validation", {}) or {}),
        "outcome_contract": dict(getattr(engine.agent, "_last_outcome_contract", {}) or {}),
        "outcome_plan": dict(getattr(engine.agent, "_last_outcome_plan", {}) or {}),
        "proof_pack": dict(getattr(engine.agent, "_last_proof_pack", {}) or {}),
        "research_route": dict(getattr(engine.agent, "_last_research_turn_route", {}) or {}),
        "research_grounding": dict(getattr(final_message, "research_grounding", {}) or {}),
        "research_route_model_fallback_calls": int(
            getattr(
                engine.agent,
                "_research_route_model_fallback_calls",
                {},
            ).get(turn_id, 0)
        ),
    }
