"""Research route capture and trace events projected from saved turns."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, Optional

from ...session.usage import normalize_usage
from ...types import Usage

if TYPE_CHECKING:
    from ..engine import AgentHarnessEngine


def research_message_by_id(engine: AgentHarnessEngine, message_id: str) -> Optional[Any]:
    normalized = str(message_id or "").strip()
    if not normalized:
        return None
    for message in reversed(list(getattr(engine.agent, "messages", []) or [])):
        if str(getattr(message, "id", "") or "").strip() == normalized:
            return message
    return None


def consume_research_route_metadata(engine: AgentHarnessEngine, content: str, *, turn_id: str) -> str:
    """Strip the internal route block before any Message can be created."""
    expected = str(getattr(engine.agent, "_research_route_prompt_expected_turn_id", "") or "").strip()
    if not expected or expected != str(turn_id or "").strip():
        return str(content or "")
    try:
        from ...research import ResearchRouteEnvelopeParser

        extraction = ResearchRouteEnvelopeParser.extract(content)
        engine.agent._pending_research_route_envelope = {
            "turn_id": expected,
            "payload": extraction.payload,
            "found": extraction.found,
            "error": extraction.error,
        }
        return extraction.visible_content
    except Exception:
        # If parsing itself fails, remove a dangling internal block rather
        # than risk displaying it. The route will fall back separately.
        marker = "<tcode-research-route>"
        text = str(content or "")
        position = text.lower().find(marker)
        engine.agent._pending_research_route_envelope = {
            "turn_id": expected,
            "payload": None,
            "found": position >= 0,
            "error": "route_parser_failed",
        }
        return text[:position].rstrip() if position >= 0 else text


def record_research_fallback_usage(engine: AgentHarnessEngine, response: Any) -> None:
    usage_value = getattr(response, "usage", None)
    total = getattr(engine.agent, "total_usage", None)
    if not usage_value or total is None:
        return
    try:
        usage = Usage(**normalize_usage(usage_value))
        total.prompt_tokens += usage.prompt_tokens
        total.completion_tokens += usage.completion_tokens
        total.total_tokens += usage.total_tokens
    except Exception:
        pass


async def capture_research_turn_route(
    engine: AgentHarnessEngine,
    *,
    user_message: str,
    turn_id: str,
    allow_model_fallback: bool = True,
) -> Optional[Any]:
    """Persist one route per Turn without allowing failures to affect chat."""
    normalized_turn = str(turn_id or "").strip()
    if not normalized_turn or normalized_turn == str(
        getattr(engine.agent, "_research_route_committed_turn_id", "") or ""
    ):
        return None
    try:
        session = await engine._turn_session()
        if session is None or str(getattr(session, "parent_id", "") or "").strip():
            return None
        metadata = dict(getattr(session, "metadata", {}) or {})
        owner = {
            "tenant_id": str(getattr(session, "tenant_id", "") or metadata.get("tenant_id") or "").strip(),
            "user_id": str(getattr(session, "user_id", "") or metadata.get("user_id") or "").strip(),
            "workspace_id": str(
                getattr(session, "workspace_id", "") or metadata.get("workspace_id") or ""
            ).strip(),
        }
        if not all(owner.values()):
            return None
        workdir = engine._event_workdir(session)
        from ...providers.base import ChatMessage
        from ...task.outcome_planner import current_research_question
        from ...research import (
            ResearchRouteEnvelopeParser,
            ResearchTurnRouter,
            load_research_settings,
            selected_asset_ids,
        )

        settings = load_research_settings()
        if not settings.routing_active:
            return None
        router = ResearchTurnRouter(
            **owner,
            workdir=workdir,
            settings=settings,
            pinned_asset_ids=selected_asset_ids(metadata.get("research_context")),
        )
        pending = dict(getattr(engine.agent, "_pending_research_route_envelope", {}) or {})
        payload = (
            pending.get("payload")
            if str(pending.get("turn_id") or "") == normalized_turn
            and isinstance(pending.get("payload"), dict)
            else None
        )
        decision_source = "deterministic"
        question = current_research_question(engine.agent, user_message)
        if payload is not None:
            try:
                proposal = router.proposal_from_payload(payload)
                decision_source = "agent"
            except Exception:
                proposal = router.deterministic_proposal(question)
        else:
            proposal = router.deterministic_proposal(question)

        if allow_model_fallback and router.should_model_fallback(proposal):
            calls = dict(getattr(engine.agent, "_research_route_model_fallback_calls", {}) or {})
            if int(calls.get(normalized_turn, 0) or 0) < 1:
                calls[normalized_turn] = 1
                engine.agent._research_route_model_fallback_calls = calls
                try:
                    fallback_messages = [
                        ChatMessage(role=item["role"], content=item["content"])
                        for item in router.fallback_prompt(user_message)
                    ]
                    response = await asyncio.wait_for(
                        engine.agent.provider.chat(
                            messages=fallback_messages,
                            tools=None,
                            temperature=0,
                            max_tokens=300,
                        ),
                        timeout=float(settings.routing_fallback_timeout_seconds),
                    )
                    engine._record_research_fallback_usage(response)
                    fallback_payload = ResearchRouteEnvelopeParser.parse_bare_json(
                        str(getattr(response, "content", "") or "")
                    )
                    if fallback_payload is None:
                        raise ValueError("model fallback did not return JSON")
                    proposal = router.proposal_from_payload(fallback_payload)
                    decision_source = "model_fallback"
                except Exception:
                    proposal = router.fallback_failure_proposal(
                        "model_fallback_failed",
                        base=proposal,
                    )
                    decision_source = "model_fallback"

        route, created = router.persist(
            normalized_turn,
            proposal,
            decision_source=decision_source,
        )
        engine.agent._research_route_committed_turn_id = normalized_turn
        engine.agent._last_research_turn_route = route.to_dict()
        engine.agent._pending_research_route_envelope = {}
        engine._append_session_event(
            "research.route",
            payload={
                "turn_id": normalized_turn,
                "route_id": route.route_id,
                "routing_state": route.routing_state,
                "durability": route.durability,
                "research_ids": route.research_ids,
                "imported_scope_ref_count": len(route.imported_scope_refs),
                "decision_source": route.decision_source,
                "confidence": route.confidence,
                "reason_code": route.reason_code,
                "created": created,
                "model_fallback_calls": int(
                    getattr(
                        engine.agent,
                        "_research_route_model_fallback_calls",
                        {},
                    ).get(normalized_turn, 0)
                ),
            },
            metadata={"internal": True},
            session=session,
        )
        return route
    except Exception:
        return None


def append_research_message_event(
    engine: AgentHarnessEngine,
    message_id: str,
    *,
    turn_id: str,
    trace_id: str,
    session: Any,
    parent_event_id: str = "",
) -> Optional[Any]:
    message = engine._research_message_by_id(message_id)
    if message is None:
        return None
    try:
        from ...research import ResearchEventInput, ResearchEventSink

        role = str(getattr(message, "role", "") or "system").strip().lower()
        actor_type = "agent" if role == "assistant" else role
        if actor_type not in {"user", "agent", "tool", "system"}:
            actor_type = "system"
        tool_calls = []
        for tool_call in list(getattr(message, "tool_calls", []) or []):
            state_obj = getattr(tool_call, "state", None)
            tool_calls.append(
                {
                    "tool_name": str(getattr(tool_call, "tool_name", "") or ""),
                    "call_id": str(getattr(tool_call, "call_id", "") or ""),
                    "state": str(getattr(state_obj, "value", state_obj) or ""),
                }
            )
        return ResearchEventSink.append(
            ResearchEventInput(
                event_type="message.created",
                tenant_id=str(getattr(session, "tenant_id", "") or ""),
                user_id=str(getattr(session, "user_id", "") or ""),
                workspace_id=str(getattr(session, "workspace_id", "") or ""),
                session_id=str(getattr(session, "id", "") or ""),
                turn_id=turn_id,
                trace_id=trace_id,
                parent_event_id=parent_event_id,
                actor_type=actor_type,
                actor_id=(
                    str(getattr(engine.agent.agent_info, "name", "") or "")
                    if actor_type == "agent"
                    else str(getattr(session, "user_id", "") or "")
                ),
                source_kind="session_message",
                source_id=str(getattr(message, "id", "") or ""),
                source_ref=(f"session:{getattr(session, 'id', '')}/message:{getattr(message, 'id', '')}"),
                payload={
                    "role": role,
                    "content_preview": str(getattr(message, "content", "") or ""),
                    "parent_id": str(getattr(message, "parent_id", "") or ""),
                    "finish": getattr(message, "finish", None),
                    "error_preview": str(getattr(message, "error", "") or ""),
                    "tool_calls": tool_calls,
                    "internal": bool(getattr(message, "_internal", False)),
                },
                privacy_state="private",
            ),
            workdir=engine._event_workdir(session),
        )
    except Exception:
        return None


def append_research_turn_snapshot(
    engine: AgentHarnessEngine,
    snapshot: dict[str, Any],
    *,
    terminal: bool,
    session: Any,
) -> None:
    try:
        from ...research import (
            ResearchEventInput,
            ResearchEventSink,
            trace_id_for_turn,
        )

        turn_id = str(snapshot.get("turn_id", "") or "")
        session_id = str(getattr(session, "id", "") or "")
        trace_id = str(
            getattr(engine.agent, "_active_research_trace_id", "") or trace_id_for_turn(session_id, turn_id)
        )
        user_event = engine._append_research_message_event(
            str(snapshot.get("user_message_id", "") or ""),
            turn_id=turn_id,
            trace_id=trace_id,
            session=session,
        )
        parent_event_id = str(getattr(user_event, "event_id", "") or "")
        assistant_ids = [
            str(snapshot.get("assistant_message_id", "") or ""),
            str(snapshot.get("final_message_id", "") or ""),
        ]
        seen_message_ids: set[str] = set()
        for message_id in assistant_ids:
            if not message_id or message_id in seen_message_ids:
                continue
            seen_message_ids.add(message_id)
            engine._append_research_message_event(
                message_id,
                turn_id=turn_id,
                trace_id=trace_id,
                session=session,
                parent_event_id=parent_event_id,
            )

        state = str(snapshot.get("state", "") or "").strip().lower()
        event_type = ""
        if state == "preparing":
            event_type = "turn.started"
        elif terminal:
            if state in {"completed", "partial", "blocked"}:
                event_type = "turn.completed"
            elif state == "cancelled":
                event_type = "turn.cancelled"
            else:
                event_type = "turn.failed"
        if not event_type:
            return

        ResearchEventSink.append(
            ResearchEventInput(
                event_type=event_type,
                tenant_id=str(getattr(session, "tenant_id", "") or ""),
                user_id=str(getattr(session, "user_id", "") or ""),
                workspace_id=str(getattr(session, "workspace_id", "") or ""),
                session_id=session_id,
                turn_id=turn_id,
                trace_id=trace_id,
                parent_event_id=parent_event_id,
                actor_type="agent" if terminal else "user",
                actor_id=(
                    str(getattr(engine.agent.agent_info, "name", "") or "")
                    if terminal
                    else str(getattr(session, "user_id", "") or "")
                ),
                source_kind="agent_turn",
                source_id=turn_id,
                source_ref=f"session:{session_id}/turn:{turn_id}",
                payload=snapshot,
                privacy_state="private",
                stable_state_version=event_type,
            ),
            workdir=engine._event_workdir(session),
        )
    except Exception:
        pass
