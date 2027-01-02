"""Prepare a user turn before loading skills and selecting the first model request."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Optional

from ...types import Message

if TYPE_CHECKING:
    from ...task.outcome_contract import OutcomeContract
    from ...task.outcome_planner import OutcomePlan
    from ..engine import AgentHarnessEngine


async def _plan(
    engine: AgentHarnessEngine,
    user_message: str,
    output_format: dict[str, Any] | None,
    outcome_contract: dict[str, Any] | None,
    next_user_metadata: dict[str, Any],
) -> OutcomePlan:
    from ...task.outcome_planner import OutcomeContractPlanner
    from ...server.auth import session_result_verification_settings
    from ...runtime.async_resume import active_resume
    from .policy import _workflow_stage_uses_its_own_validation

    session = await engine._turn_session()
    verification_settings = await session_result_verification_settings(session)
    from ...tools.builtin.goal_checkpoint import goal_checkpoint_active

    planning_text = user_message
    goal = (getattr(session, "metadata", None) or {}).get("goal_mode") or {}
    if (
        goal_checkpoint_active.get()
        and next_user_metadata.get("goal_id")
        and next_user_metadata["goal_id"] == goal.get("id")
        and goal.get("objective")
    ):
        # Supervisor prompts contain instructions about artifacts and evidence,
        # but the user may have requested only a read or a chat deliverable.
        planning_text = "\n".join(
            str(item)
            for item in [
                goal["objective"],
                goal.get("criteria"),
                *(goal.get("guidance") or []),
            ]
            if item
        )
    standalone_chat = (
        next_user_metadata.pop("_standalone_chat_text", None) == user_message
        and not goal_checkpoint_active.get() and not next_user_metadata.get("async_completion_receipt")
    )
    chat_advice = (
        next_user_metadata.pop("_chat_advice_text", None) == user_message
        and verification_settings["mode"] == "standard"
        and not (goal_checkpoint_active.get() or active_resume.get() or next_user_metadata.get("goal_id")
                 or next_user_metadata.get("async_completion_receipt") or next_user_metadata.get("research_round")
                 or _workflow_stage_uses_its_own_validation(engine.agent))
    )
    outcome_plan = await OutcomeContractPlanner.plan_turn(
        planning_text,
        output_format=output_format,
        supplied=outcome_contract,
        workspace_root=str(getattr(engine.agent, "workdir", "") or ""),
        provider=engine.agent.provider
        if verification_settings["mode"] != "light"
        else None,
        verification_enabled=verification_settings["enabled"],
        usage_session=session,
        standalone_chat=standalone_chat,
        chat_advice=chat_advice,
    )
    contract = outcome_plan.contract
    contract.metadata["verification_mode"] = verification_settings["mode"]
    from ...guard.outcome_guard import verification_repair_limit

    contract.max_repair_attempts = min(
        contract.max_repair_attempts,
        verification_repair_limit(verification_settings["mode"]),
    )
    engine.agent._active_outcome_contract = contract
    engine.agent._active_outcome_plan = outcome_plan
    engine.agent._last_outcome_status = ""
    engine.agent._last_outcome_validation = {}
    engine.agent._last_outcome_contract = contract.to_dict()
    engine.agent._last_outcome_plan = outcome_plan.to_dict()
    engine.agent._last_proof_pack = {}
    return outcome_plan


def _reset_runtime(engine: AgentHarnessEngine, user_msg: Message, turn_id: str) -> None:
    user_message = user_msg.content
    computer_task_text = getattr(engine.agent, "_next_computer_task_text", "")
    engine.agent._next_computer_task_text = ""
    engine.agent._computer_task_intent = (
        {
            "task_id": engine.agent.session_id,
            "turn_id": turn_id,
            "user_message_id": user_msg.id,
            "text": user_message,
        }
        if computer_task_text and computer_task_text == user_message
        else None
    )
    if engine.agent._computer_task_intent:
        from ...tools.builtin.computer_vision import TurnVision

        engine.agent._computer_turn_vision = TurnVision()
    engine._direct_tool_retries = None
    engine._active_guidance_turn_id = turn_id
    if (lifecycle := getattr(engine, "_turn_lifecycle", None)) is not None:
        lifecycle.bind(turn_id)
    engine.agent._research_route_prompt_expected_turn_id = ""
    engine.agent._pending_research_route_envelope = {}
    engine.agent._research_route_committed_turn_id = ""
    engine.agent._last_research_turn_route = {}
    engine.agent._last_research_grounding = {}
    engine.agent._research_route_model_fallback_calls = {turn_id: 0}


async def _register(
    engine: AgentHarnessEngine,
    user_msg: Message,
    turn_id: str,
    outcome_plan: OutcomePlan,
    *,
    turn_io: Any,
) -> None:
    contract = outcome_plan.contract
    guidance_port = getattr(engine.agent, "_guidance_port", None)
    guidance_owner_id = str(getattr(engine.agent, "_guidance_owner_id", "") or "")
    if guidance_port is not None and guidance_owner_id:
        await guidance_port.register_turn_owner(
            session_id=str(getattr(engine.agent, "session_id", "") or ""),
            turn_id=turn_id,
            owner_id=guidance_owner_id,
            phase="preparing",
        )
    from ...guard import deterministic_verifier_enabled, outcome_guard_enabled
    from ...runtime.proof_pack import proof_pack_enabled

    if (
        outcome_guard_enabled()
        or deterministic_verifier_enabled()
        or proof_pack_enabled()
    ):
        await turn_io(
            engine._append_session_event,
            "outcome.contract.created",
            payload={
                "turn_id": turn_id,
                "contract": contract.to_v2_dict(),
                "plan": outcome_plan.to_dict(),
            },
            metadata={
                "contract_id": contract.contract_id,
                "goal_id": contract.goal_id,
                "proof_level": contract.proof_level,
                "required_proof_level": contract.required_proof_level,
            },
        )
    await engine._persist_turn_state(
        turn_id=turn_id,
        state="preparing",
        user_message_id=user_msg.id,
        extra={
            "outcome_contract": contract.to_dict(),
            "outcome_plan": outcome_plan.to_dict(),
        },
    )


async def prepare(
    engine: AgentHarnessEngine,
    user_message: str,
    output_format: Optional[dict[str, Any]],
    outcome_contract: Optional[dict[str, Any]],
    *,
    turn_io: Any,
) -> tuple[Message, int, OutcomeContract]:
    """Reset turn state, recover prior work and persist the new user message.

    Agent fields remain the public runtime projection used by tools and
    guidance. This phase owns their initial values for the new turn.
    """
    from ...runtime.workspace_registry import bind_plugin_workspace

    # Lightweight adapters and tests may not own a workspace.  Binding an
    # empty scope is valid and keeps process-global registries isolated.
    bind_plugin_workspace(getattr(engine.agent, "workdir", ""))

    engine.agent._output_format = output_format
    next_user_metadata: dict[str, Any] = {}
    next_user_message_id = ""
    consume_user_context = getattr(
        engine.agent, "consume_next_user_message_context", None
    )
    if callable(consume_user_context):
        next_user_metadata, next_user_message_id = consume_user_context()
    engine.agent._active_async_completion_receipt = dict(
        next_user_metadata.get("async_completion_receipt") or {}
    )
    outcome_plan = await _plan(
        engine, user_message, output_format, outcome_contract, next_user_metadata
    )
    contract = outcome_plan.contract
    if engine.agent._abort_event.is_set():
        engine.agent._abort_event.clear()
    await engine._recover_incomplete_turn_if_needed()
    session = await engine._turn_session()
    # An empty history is hydrated again by _turn_session. A named
    # site's admitted user row is this very turn, never prior history.
    if next_user_message_id and (getattr(engine.agent, "_phone_turn", None) is not None or
                                (getattr(session, "metadata", None) or {}).get("private_site")):
        engine.agent.messages = [
            m for m in engine.agent.messages if m.id != next_user_message_id
        ]
    turn_start_index = len(engine.agent.messages)
    from ..subtask_resume import load_subtask_continuation

    continuation = await load_subtask_continuation(
        session,
        engine.agent.messages,
        user_message,
    )
    engine.agent._subtask_continuation = continuation
    if continuation:
        next_user_metadata["subtask_resume_origin"] = continuation["origin"]

    user_msg = Message(
        role="user",
        content=user_message,
        id=next_user_message_id or engine.agent._generate_id(),
        input_images=(
            engine.agent.consume_next_user_input_images()
            if callable(getattr(engine.agent, "consume_next_user_input_images", None))
            else []
        ),
        metadata=next_user_metadata,
        presentation="async_hidden_prompt"
        if getattr(engine.agent, "_goal_text_repair", False) is True
        else None,
    )
    turn_id = f"turn-{user_msg.id}"
    # The composer option is private to this turn. Never put it in history.
    engine._composer_prediction = (turn_id, user_msg.metadata.pop("_composer_prediction", ""))
    _reset_runtime(engine, user_msg, turn_id)
    engine.agent.messages.append(user_msg)
    from ...learning.runtime import bind_turn
    from ...tools.builtin.goal_checkpoint import goal_checkpoint_active

    bind_turn(
        engine.agent,
        session,
        user_msg,
        in_goal=goal_checkpoint_active.get(),
        supplied_contract=outcome_contract,
    )
    await _register(engine, user_msg, turn_id, outcome_plan, turn_io=turn_io)
    return user_msg, turn_start_index, contract
