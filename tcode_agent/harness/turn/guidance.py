"""Claim, publish and acknowledge steering instructions at the turn's safe points."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from ...types import Message, ToolCall, ToolState
from ..core import revisions
from ..state import journal

if TYPE_CHECKING:
    from ..engine import AgentHarnessEngine


async def claim(
    engine: AgentHarnessEngine,
    *,
    turn_id: str,
    safe_point: Any,
) -> list[Any]:
    port = getattr(engine.agent, "_guidance_port", None)
    owner_id = str(getattr(engine.agent, "_guidance_owner_id", "") or "")
    if port is None or not owner_id:
        return []
    return await port.claim_for_turn(
        session_id=str(getattr(engine.agent, "session_id", "") or ""),
        turn_id=turn_id,
        owner_id=owner_id,
        safe_point=safe_point,
    )


def tool_disposition(tool_call: ToolCall | None) -> dict[str, str]:
    if tool_call is None:
        return {}
    metadata = tool_call.metadata or {}
    if metadata.get("detached"):
        outcome = "background_continues"
    elif metadata.get("interrupt_confirmed") is True:
        outcome = "stop_confirmed"
    elif tool_call.state is ToolState.INTERRUPTED:
        outcome = "stop_unconfirmed"
    else:
        outcome = "returned"
    return {
        "tool": tool_call.tool_name,
        "outcome": outcome,
        "side_effects": str(metadata.get("side_effect_state") or ""),
    }


class _RevisionUndo:
    """Keep references to the fields revisions replace, never a copy of the transcript."""

    def __init__(self, agent: Any, revising: bool):
        self.agent = agent
        self.added: list[Message] = []
        self.superseded = getattr(agent, "_superseded_outcome_contracts", None)
        self.verifications = []
        self.calls = []
        if revising:
            for message in agent.messages:
                if isinstance(getattr(message, "verification", None), dict):
                    self.verifications.append((message, message.verification))
                for call in getattr(message, "tool_calls", ()) or ():
                    self.calls.append((call, call.metadata))

    def restore(self) -> None:
        # Keep receipts for skipped tools. They really did stop and must not run again.
        added = {id(message) for message in self.added}
        self.agent.messages[:] = [m for m in self.agent.messages if id(m) not in added]
        for message, previous in self.verifications:
            message.verification = previous
        for call, metadata in self.calls:
            call.metadata = metadata
        if self.superseded is not None:
            self.agent._superseded_outcome_contracts = self.superseded
        elif hasattr(self.agent, "_superseded_outcome_contracts"):
            del self.agent._superseded_outcome_contracts


async def _committed(engine: AgentHarnessEngine, turn_id: str, ids: list[str]) -> bool | None:
    """A timeout can arrive after fsync. An unreadable log leaves the claim for recovery."""
    try:
        session = await engine._turn_session()
        if session is not None:
            return await asyncio.to_thread(journal.guidance_committed, session, turn_id, ids)
    except Exception:
        pass
    return None


async def apply_claimed(
    engine: AgentHarnessEngine,
    *,
    items: list[Any],
    turn_id: str,
    user_message_id: str,
    iteration: int,
    contract: Any,
    pending_tool_calls: list[ToolCall] | None = None,
    assistant_message_id: str = "",
    previous_tool_call: ToolCall | None = None,
) -> tuple[Any, list[Message]]:
    if not items:
        return contract, []
    port = getattr(engine.agent, "_guidance_port", None)
    if port is None:
        return contract, []
    applying = await port.mark_applying(items=items)
    if not applying:
        return contract, []
    guidance_ids = [item.id for item in applying]
    emitted: list[Message] = []
    undo = None
    saving = False
    try:
        for tool_call in list(pending_tool_calls or []):
            if getattr(tool_call, "state", None) is not ToolState.PENDING:
                continue
            if engine._has_tool_result_for_call(tool_call.call_id):
                continue
            emitted.append(
                engine._append_skipped_tool_result(
                    tool_call,
                    parent_id=assistant_message_id,
                    guidance_ids=guidance_ids,
                )
            )

        undo = _RevisionUndo(engine.agent, any(isinstance(i.outcome_contract, dict) for i in applying))
        revised_contract = contract
        revised_plan = getattr(engine.agent, "_active_outcome_plan", None)
        applied_revisions: list[dict[str, Any]] = []
        handoff = {
            "previous_tool": engine._guidance_tool_disposition(previous_tool_call),
            "skipped_tool_count": len(emitted),
        }
        for item in applying:
            if isinstance(item.outcome_contract, dict):
                revised_contract, revised_plan, revision = revisions.revise(
                    engine,
                    item,
                    revised_contract,
                    user_message_id=user_message_id,
                )
                applied_revisions.append(revision)
            guidance_message = revisions.message(engine, item, turn_id, handoff)
            undo.added.append(guidance_message)
            engine.agent.messages.append(guidance_message)
            emitted.append(guidance_message)

        contract_data = revised_contract.to_dict()
        plan_data = revised_plan.to_dict() if revised_plan is not None else None
        saving = True
        await engine._persist_turn_state(
            turn_id=turn_id,
            state="guidance_applying",
            user_message_id=user_message_id,
            assistant_message_id=assistant_message_id,
            iteration=iteration,
            pending_tool_calls=pending_tool_calls,
            extra={
                "guidance_ids": guidance_ids,
                "last_applied_guidance_sequence": max(item.sequence for item in applying),
                "outcome_contract_revisions": applied_revisions,
            },
        )
    except (Exception, asyncio.CancelledError) as exc:
        committed = False
        if saving and not isinstance(exc, journal.GuidanceNotSaved):
            committed = await _committed(engine, turn_id, guidance_ids)
        if not committed:
            if undo is not None:
                undo.restore()
            if committed is False and not isinstance(exc, asyncio.CancelledError):
                for item in applying:
                    with suppress(Exception):
                        await port.mark_failed(item=item, failure_code="apply_failed", failure_detail=str(exc))
            raise
        if isinstance(exc, asyncio.CancelledError):
            raise

    engine.agent._active_outcome_contract = revised_contract
    engine.agent._last_outcome_contract = contract_data
    if revised_plan is not None:
        engine.agent._active_outcome_plan = revised_plan
        engine.agent._last_outcome_plan = plan_data
    # An acknowledgement failure cannot undo a durable user message. The store's
    # existing lease recovery reconciles an applying claim by its guidance ID.
    await port.mark_applied(items=applying, effect="replanned")
    return revised_contract, emitted


async def apply_pending(
    engine: AgentHarnessEngine,
    *,
    turn_id: str,
    user_message_id: str,
    safe_point: Any,
    iteration: int,
    contract: Any,
    pending_tool_calls: list[ToolCall] | None = None,
    assistant_message_id: str = "",
    previous_tool_call: ToolCall | None = None,
) -> tuple[Any, list[Message]]:
    items = await engine._claim_pending_guidance(
        turn_id=turn_id,
        safe_point=safe_point,
    )
    return await engine._apply_claimed_guidance(
        items=items,
        turn_id=turn_id,
        user_message_id=user_message_id,
        iteration=iteration,
        contract=contract,
        pending_tool_calls=pending_tool_calls,
        assistant_message_id=assistant_message_id,
        previous_tool_call=previous_tool_call,
    )
