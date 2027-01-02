"""Build public events without owning the message history or turn persistence."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable
from contextlib import suppress
from typing import Any

from ...types import Message, ToolCall


async def _send(emitter: Callable[[dict[str, Any]], Any], payload: dict[str, Any]) -> None:
    """Support both sync and async sinks. Callers isolate transport errors, never cancellation."""
    emitted = emitter(payload)
    if hasattr(emitted, "__await__"):
        await emitted


async def emit_llm_progress(agent: Any, status: str, *, iteration: int) -> None:
    emitter = getattr(agent, "_agent_event_emitter", None)
    if not callable(emitter):
        return
    normalized_status = str(status or "").strip().lower()
    final_response = iteration > 1
    phase = "final_response" if final_response else "initial_response"
    preparation_messages = {
        "preparing": "正在分析你的请求。",
        "preparing_tools": "正在检查可用工具和权限。",
        "loading_skills": "正在加载功能目录。",
        "matching_skills": "正在选择本次任务需要的功能。",
    }
    if normalized_status in preparation_messages:
        progress_message = preparation_messages[normalized_status]
        phase = normalized_status
    elif normalized_status == "completed":
        progress_message = (
            "最终回答已经生成，我继续做最后整理。"
            if final_response
            else "响应已经回来，我来判断是直接回答还是继续取证。"
        )
    elif normalized_status == "timeout":
        progress_message = (
            "最终整理超时了，我会尽量用已经完成的工具结果收尾。"
            if final_response
            else "模型响应超时了，我会尝试用已有上下文恢复。"
        )
    elif normalized_status == "error":
        progress_message = (
            "最终整理失败了，我会保留上下文并尝试恢复。"
            if final_response
            else "模型响应失败了，我会保留现场继续处理。"
        )
    else:
        progress_message = (
            "工具结果已经回来，我在把它们收拢成最终回答。" if final_response else "我在判断下一步怎么走。"
        )
    with suppress(Exception):
        payload = {
            "kind": "llm_progress",
            "status": normalized_status,
            "phase": phase,
            "session_id": str(getattr(agent, "session_id", "") or ""),
            "agent_name": str(getattr(getattr(agent, "agent_info", None), "name", "") or ""),
            "iteration": iteration,
            "message": progress_message,
        }
        await _send(emitter, payload)


async def emit_model_output_event(
    agent: Any,
    *,
    status: str,
    iteration: int,
    message_id: str,
    delta: str = "",
    content: str = "",
    presentation: str = "model_output",
) -> None:
    """Project public model text without exposing private reasoning."""
    emitter = getattr(agent, "_agent_event_emitter", None)
    if not callable(emitter):
        return
    payload = {
        "kind": "model_output",
        "status": str(status or "streaming").strip().lower(),
        "session_id": str(getattr(agent, "session_id", "") or ""),
        "agent_name": str(getattr(getattr(agent, "agent_info", None), "name", "") or ""),
        "iteration": iteration,
        "message_id": str(message_id or ""),
        "stream_epoch": int(getattr(agent, "_guidance_stream_epoch", 0) or 0),
        "presentation": str(presentation or "model_output"),
        "visibility": "public_summary",
    }
    if delta:
        payload["delta"] = str(delta)
    if content or (status == "completed" and presentation == "commentary"):
        payload["content"] = str(content)
    with suppress(Exception):
        await _send(emitter, payload)


async def emit_outcome_progress(
    agent: Any,
    status: str,
    *,
    validation: dict[str, Any] | None = None,
    repair_attempt: int = 0,
) -> None:
    expose = str(os.environ.get("TCODE_EXPOSE_OUTCOME_VALIDATION", "0") or "0").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    if not expose:
        return
    emitter = getattr(agent, "_agent_event_emitter", None)
    if not callable(emitter):
        return
    with suppress(Exception):
        payload = {
            "kind": "outcome_validation",
            "status": str(status or "").strip().lower(),
            "phase": "validating" if status == "running" else status,
            "session_id": str(getattr(agent, "session_id", "") or ""),
            "agent_name": str(getattr(getattr(agent, "agent_info", None), "name", "") or ""),
            "repair_attempt": repair_attempt,
            "validation": dict(validation or {}),
        }
        await _send(emitter, payload)


def tool_commentary(
    agent: Any,
    tool_call: ToolCall,
    *,
    assistant_msg: Message,
    turn_start_index: int,
) -> Message | None:
    """Project new topics only. The owning turn persists them before publishing."""
    from ...presentation.public_progress import tool_public_progress

    updates = tool_public_progress(tool_call)
    known = [
        entry
        for message in agent.messages[turn_start_index:]
        for entry in dict(getattr(message, "metadata", {}) or {}).get("public_commentary", [])
        if isinstance(entry, dict)
    ]
    if not updates or len(known) >= 6:
        return None
    seen = {entry.get("topic") for entry in known}
    fresh = []
    for entry in updates:
        if entry["topic"] in seen or entry["text"] == assistant_msg.content:
            continue
        fresh.append(entry)
        seen.add(entry["topic"])
    updates = fresh[:min(2, 6 - len(known))]
    if not updates:
        return None
    commentary_key = json.dumps(
        [assistant_msg.id, str(tool_call.call_id or ""), [entry.get("topic") for entry in updates]],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return Message(
        role="assistant",
        content="\n\n".join(entry["text"] for entry in updates),
        id="commentary-" + hashlib.sha256(commentary_key.encode()).hexdigest()[:24],
        parent_id=assistant_msg.id,
        presentation="commentary",
        metadata={"public_commentary": updates},
    )
