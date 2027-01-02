"""Durable turn snapshots, related events, and guidance ownership."""

from __future__ import annotations

import asyncio
import hashlib
import json
from contextlib import nullcontext
from typing import TYPE_CHECKING, Any

from ...runtime.task_runtime import TERMINAL_TURN_STATES
from ...types import ToolCall

if TYPE_CHECKING:
    from ..engine import AgentHarnessEngine


TURN_STATE_METADATA_KEY = "active_turn"
LAST_TURN_METADATA_KEY = "last_turn"


class GuidanceNotSaved(RuntimeError):
    """The store explicitly declined the write. No acknowledgement is safe."""


def guidance_committed(session: Any, turn_id: str, guidance_ids: list[str]) -> bool:
    """Check the same canonical event log used by SessionManager at restart."""
    from ...session.events import SessionEventStore

    data = SessionEventStore.project(session.id).get("session") or {}
    if data.get("id") != session.id or any(
        data.get(key) != getattr(session, key, None) for key in ("tenant_id", "user_id", "workspace_id")
    ):
        return False
    found = set()
    for message in data.get("messages") or ():
        if message.get("role") == "user":
            guidance = (message.get("metadata") or {}).get("guidance") or {}
            if guidance.get("target_turn_id") == turn_id:
                found.add(guidance.get("id"))
    return bool(guidance_ids) and found.issuperset(guidance_ids)


def build_snapshot(
    engine: AgentHarnessEngine,
    metadata: dict[str, Any],
    *,
    turn_id: str,
    normalized_state: str,
    user_message_id: str,
    assistant_message_id: str,
    final_message_id: str,
    iteration: int | None,
    pending_tool_call: ToolCall | dict[str, Any] | None,
    pending_tool_calls: list[ToolCall | dict[str, Any]] | None,
    extra: dict[str, Any] | None,
    error: str,
    clear_active: bool,
) -> tuple[dict[str, Any], bool]:
    """Preserve pending calls only while waiting. Terminal records replace the active snapshot."""
    existing_active = metadata.get(TURN_STATE_METADATA_KEY)
    if isinstance(existing_active, dict):
        user_message_id = user_message_id or str(existing_active.get("user_message_id", "") or "")
        assistant_message_id = assistant_message_id or str(
            existing_active.get("assistant_message_id", "") or ""
        )
        if iteration is None and existing_active.get("iteration") is not None:
            try:
                iteration = int(existing_active.get("iteration"))
            except Exception:
                iteration = None
        preserve_pending = normalized_state.startswith("waiting_")
        if preserve_pending:
            if pending_tool_call is None and isinstance(existing_active.get("pending_tool_call"), dict):
                pending_tool_call = dict(existing_active.get("pending_tool_call") or {})
            if pending_tool_calls is None and isinstance(existing_active.get("pending_tool_calls"), list):
                pending_tool_calls = list(existing_active.get("pending_tool_calls") or [])

    snapshot: dict[str, Any] = {
        "turn_id": str(turn_id or ""),
        "state": normalized_state,
        "agent": str(getattr(engine.agent.agent_info, "name", "") or ""),
        "session_id": str(getattr(engine.agent, "session_id", "") or ""),
        "user_message_id": str(user_message_id or ""),
        "assistant_message_id": str(assistant_message_id or ""),
        "final_message_id": str(final_message_id or ""),
        "iteration": iteration,
        "message_count": len(getattr(engine.agent, "messages", []) or []),
        "updated_at": engine.agent._current_time(),
    }
    if pending_tool_call is not None:
        snapshot["pending_tool_call"] = (
            dict(pending_tool_call)
            if isinstance(pending_tool_call, dict)
            else engine._tool_call_snapshot(pending_tool_call)
        )
    if pending_tool_calls is not None:
        snapshot["pending_tool_calls"] = [
            dict(item) if isinstance(item, dict) else engine._tool_call_snapshot(item)
            for item in pending_tool_calls
        ]
    if extra:
        snapshot["extra"] = dict(extra)
    if error:
        snapshot["error"] = str(error)[:2000]

    terminal = snapshot["state"] in TERMINAL_TURN_STATES or clear_active
    if normalized_state in TERMINAL_TURN_STATES and user_message_id:
        for message in reversed(engine.agent.messages):
            if message.id == user_message_id and message.role == "user":
                message.metadata = {**(message.metadata or {}), "outcome_status": normalized_state}
                if normalized_state in {"interrupted", "cancelled"}:
                    message.metadata["turn_interruption"] = {
                        "turn_id": turn_id,
                        "state": normalized_state,
                    }
                break
    if terminal:
        metadata[LAST_TURN_METADATA_KEY] = snapshot
        metadata.pop(TURN_STATE_METADATA_KEY, None)
    else:
        metadata[TURN_STATE_METADATA_KEY] = snapshot
    return snapshot, terminal


def state_event(snapshot: dict[str, Any], terminal: bool) -> dict[str, Any]:
    """The stable digest is also the journal's retry key."""
    return {
        "event_type": "turn.state",
        "payload": snapshot,
        "metadata": {"terminal": terminal},
        "causation_id": snapshot["turn_id"],
        "idempotency_key": (
            "turn-state:"
            + hashlib.sha256(
                json.dumps(
                    snapshot,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
        ),
    }


async def commit(
    engine: AgentHarnessEngine,
    session: Any,
    metadata: dict[str, Any],
    snapshot: dict[str, Any],
    *,
    terminal: bool,
    required: bool,
) -> None:
    """Only publish a guidance checkpoint in memory after its durable write."""
    saved = False
    applying = snapshot["state"] == "guidance_applying"
    messages = list(getattr(engine.agent, "messages", []) or [])
    previous = getattr(session, "metadata", None)
    try:
        if not applying:
            session.metadata = metadata
            session.messages = messages
        from ...session.manager import SessionManager

        update_coro = SessionManager.update(
            session.id,
            agent_snapshot=True,
            metadata=metadata,
            metadata_keys=(TURN_STATE_METADATA_KEY, LAST_TURN_METADATA_KEY)
            if terminal
            else (TURN_STATE_METADATA_KEY,),
            messages=messages,
            related_events=[state_event(snapshot, terminal)],
            **({"isolate": True} if applying else {}),
        )
        timeout_seconds = engine._session_persistence_timeout_seconds()
        life = getattr(engine, "_turn_lifecycle", None)
        with life.checkpoint_scope(session.id) if life else nullcontext():
            if timeout_seconds > 0:
                saved = await asyncio.wait_for(update_coro, timeout=timeout_seconds)
            else:
                saved = await update_coro
        if applying and not saved:
            raise GuidanceNotSaved("追加指令未能保存，已停止本轮操作。")
        if applying and session.metadata is previous:
            # Detached agent snapshots are distinct from the manager's live copy.
            session.metadata, session.messages = metadata, messages
        if required and not saved:
            raise RuntimeError("Session checkpoint was not committed")
        engine._append_research_turn_snapshot(
            snapshot,
            terminal=terminal,
            session=session,
        )
        if terminal:
            engine.agent._active_research_turn_id = ""
            engine.agent._active_research_trace_id = ""
    except Exception as exc:
        if applying and not saved:
            raise
        if required and not saved:
            raise RuntimeError("无法保存并行任务的恢复点，已停止后续操作。") from exc


async def notify_owner(
    engine: AgentHarnessEngine, turn_id: str, normalized_state: str, *, terminal: bool
) -> None:
    port = getattr(engine.agent, "_guidance_port", None)
    owner_id = str(getattr(engine.agent, "_guidance_owner_id", "") or "")
    if port is not None and owner_id and turn_id:
        try:
            if terminal:
                await port.clear_turn_owner(
                    session_id=str(getattr(engine.agent, "session_id", "") or ""),
                    turn_id=turn_id,
                    owner_id=owner_id,
                )
                engine._active_guidance_turn_id = ""
            else:
                await port.heartbeat_turn_owner(
                    session_id=str(getattr(engine.agent, "session_id", "") or ""),
                    turn_id=turn_id,
                    owner_id=owner_id,
                    phase=normalized_state,
                    stream_epoch=int(getattr(engine.agent, "_guidance_stream_epoch", 0) or 0),
                )
        except Exception:
            pass


async def persist_completion_fence(engine: AgentHarnessEngine, *, turn_id: str) -> None:
    """Mirror the durable SQLite fence into Session metadata for recovery."""

    session = await engine._turn_session()
    if session is None:
        return
    metadata = dict(getattr(session, "metadata", {}) or {})
    active = dict(metadata.get(TURN_STATE_METADATA_KEY) or {})
    if str(active.get("turn_id") or "") != str(turn_id or ""):
        return
    active["completion_fenced"] = True
    active["updated_at"] = engine.agent._current_time()
    metadata[TURN_STATE_METADATA_KEY] = active
    try:
        from ...session.manager import SessionManager

        session.metadata = metadata
        await SessionManager.update(
            session.id, agent_snapshot=True, metadata=metadata, metadata_keys=(TURN_STATE_METADATA_KEY,)
        )
    except Exception:
        pass
