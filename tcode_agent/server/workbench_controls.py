"""Typed station view of existing, owner-scoped chat operations."""
from __future__ import annotations

import asyncio

from fastapi import HTTPException

from ..runtime.guidance_store import GuidanceSQLiteStore
from ..session.manager import SessionManager
from . import site_history, site_policy
from .site_identity import require
from .state import ServerState
from .workspace_scope import _runtime_session_matches_context, _session_owner_kwargs_from_session


def _runtime(session, owner):
    data = ServerState.sessions.get(session.id)
    if isinstance(data, dict) and _runtime_session_matches_context(data, owner, include_workspace=True):
        return data
    return None


def _turn(session, owner):
    if _runtime(session, owner) is None:
        return ""
    task = ServerState.get_turn_task(session.id)
    if task is None or task.done():
        return ""
    engine = getattr(ServerState.agents.get(session.id), "_engine", None)
    return str(getattr(engine, "_active_guidance_turn_id", "") or "")


def controls(session, owner):
    turn = _turn(session, owner)
    return {"turn": turn, "guidance": bool(turn and site_policy.isolated())}


async def _receipt(session, request_id):
    from ._shared import _guidance_owner_scope_from_session, _guidance_store_workdir

    return await asyncio.to_thread(
        GuidanceSQLiteStore.for_request, session_id=session.id,
        owner=_guidance_owner_scope_from_session(session), workdir=_guidance_store_workdir(),
        request_id=request_id,
    )


def _decision(item):
    if not item:
        return {"status": "not_found"}
    return {"status": "accepted", "guidance_id": item.id, "state": item.status.value,
            "mode": item.mode.value, "request_id": item.client_request_id}


async def act(request, actor, session, owner, cmd):
    # A device grant to a workspace does not grant generic HTTP or WebSocket access.
    # Apply the same feature policy as Web even when calling an in-process handler.
    user = actor.check()
    if cmd.action == "calls":
        from .sessions_api import session_model_calls
        site_policy.permit(f"/api/sessions/{session.id}/model-calls", "GET", user)
        result = await session_model_calls(session.id, request, cmd.message_id, session.workspace_id)
        return {"calls": result["calls"][:100]}
    if cmd.action == "sides":
        from .subagents_api import list_side_chats
        site_policy.permit(f"/api/sessions/{session.id}/side-chats", "GET", user)
        items = (await list_side_chats(session.id, request))["side_chats"]
        children = await SessionManager.list(parent_id=session.id, **_session_owner_kwargs_from_session(session))
        valid = {c.id for c in children if c.parent_id == session.id and c.metadata.get("side_question")
                 and site_history.private(c) and not SessionManager.is_archived_session(c)}
        return {"sides": [{"id": row["session_id"], "title": (row["title"] or "侧边聊天")[:100],
                           "running": row["status"] == "running"}
                          for row in items if row["session_id"] in valid][:80]}
    if cmd.action == "side":
        from .session_lifecycle import _SESSION_DELETE_PENDING
        site_policy.permit(f"/api/sessions/{session.id}/side-chats", "GET", user)
        child = await SessionManager.get(cmd.side_id, **_session_owner_kwargs_from_session(session))
        require(child and child.parent_id == session.id and child.metadata.get("side_question")
                and not SessionManager.is_archived_session(child) and site_history.private(child)
                and child.id not in _SESSION_DELETE_PENDING, 404)
        messages = await asyncio.to_thread(SessionManager.visible_messages, child)
        require(not site_history.mixed_messages(messages), 404)
        return {"messages": [dict(id=m.id, role=m.role, text=m.content[:6000],
                                  truncated=len(m.content) > 6000)
                             for m in messages[-40:] if m.role in {"user", "assistant"}
                             and isinstance(m.content, str) and m.content]}
    if cmd.action == "stop":
        site_policy.permit("/api/chat/cancel", "POST", user)
        # No suspension between this final comparison and cancelling this foreground turn.
        # Detached station jobs have their own independent cancel-by-id path.
        require(cmd.turn and _turn(session, owner) == cmd.turn, 409)
        ServerState.mark_session_cancelled(session.id)
        await ServerState.cancel_session(session.id, clear_guidance=False)
        return {"status": "stopping", "turn": cmd.turn}
    site_policy.permit("/api/chat/guide", "GET" if cmd.action == "guide_status" else "POST", user)
    seen = await _receipt(session, cmd.request_id)
    if cmd.action == "guide_status":
        return _decision(seen)
    from .chat_control_api import _guide_chat_v2
    from .input_limits import ChatInputLimitError, validate_chat_message
    from .schemas import ChatGuideRequest
    try:
        text = validate_chat_message(cmd.message).strip()
    except ChatInputLimitError as exc:
        raise HTTPException(413) from exc
    require(bool(text), 422)
    if seen:
        require(seen.mode.value == cmd.mode and seen.message == text, 409)
        return _decision(seen)
    actor.check()
    require(cmd.turn and _turn(session, owner) == cmd.turn, 409)
    result = await _guide_chat_v2(
        payload=ChatGuideRequest(session_id=session.id, message=text, mode=cmd.mode,
                                 client_request_id=cmd.request_id, target_turn_id=cmd.turn),
        message=text, persisted=session, runtime=_runtime(session, owner),
        session_owner=_session_owner_kwargs_from_session(session), expected_queue_turn=cmd.turn,
    )
    return {"status": "accepted", "request_id": result["client_request_id"],
            "state": result["guidance_status"], "mode": result["accepted_mode"],
            "guidance_id": result["guidance_id"]}
