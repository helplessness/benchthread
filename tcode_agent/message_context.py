"""Shared classification helpers for durable conversation messages."""

from __future__ import annotations

from typing import Any
import re


# These observations belong to the requesting conversation. Do not promote
# their arguments or returned excerpts into project knowledge or evidence.
SESSION_ACTIVITY_READERS = frozenset({"session_list", "session_status"})


_INTERNAL_USER_PREFIXES = (
    "[SIDE CHAT CONTEXT IMPORT]",
    "[OUTCOME VALIDATION REPAIR]",
    "[OUTCOME REVISION CONFIRMATION]",
    "[INTERNAL TERMINAL SUMMARY REQUEST]",
    "Async Symphony issue finished:",
)


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def is_native_outcome_repair(message: Any) -> bool:
    """Only an in-process repair may continue the same receipt across a user-role note."""
    meta = getattr(message, "metadata", None) or {}
    return (getattr(message, "role", None) == "user" and getattr(message, "_internal", False) is True
            and isinstance(meta, dict) and meta.get("internal") is True and meta.get("purpose") == "outcome_repair"
            and "guidance" not in meta and not meta.get("turn_interruption") and not meta.get("superseded_by_guidance"))


def is_real_user_message(message: Any, *, include_image_only: bool = False) -> bool:
    """Return whether a user-role message expresses an actual user goal.

    Runtime repair/guidance messages remain part of the durable transcript and
    can still be sent to the model, but they must not replace the goal used for
    checkpointing, memory retrieval, or tool routing. Only context selection
    opts into keeping a user attachment with no accompanying text.
    """

    if str(getattr(message, "role", "") or "") != "user":
        return False
    content = str(getattr(message, "content", "") or "").strip()
    if not content and not (include_image_only and getattr(message, "input_images", None)):
        return False
    if content.startswith("[COMPACTION MARKER"):
        return False
    if bool(getattr(message, "_internal", False)) or bool(
        getattr(message, "_hide_from_frontend", False)
    ):
        return False
    metadata = getattr(message, "metadata", {})
    metadata = dict(metadata) if isinstance(metadata, dict) else {}
    if _truthy(metadata.get("internal")) or metadata.get("turn_interruption") or metadata.get("side_chat_source"):
        return False
    guidance = metadata.get("guidance")
    if isinstance(guidance, dict):
        # Queue messages (including Feishu) start real user turns. Only inline
        # runtime steering must be excluded from goal selection.
        if guidance.get("mode") != "queue" and guidance.get("applied_safe_point") != "after_recovery":
            return False
    return not content.startswith(_INTERNAL_USER_PREFIXES)


def is_completed_text_exchange(question: Any, answer: Any) -> bool:
    """Check a native user/reply pair without inferring intent from its text."""
    if (not is_real_user_message(question) or not question.id or not answer.id or answer.role != "assistant"
            or answer.parent_id != question.id or not answer.content):
        return False
    for item in (question, answer):
        flags = item.metadata or {}
        if (item.input_images or item.tool_calls or item.error or item.presentation or item.summary
                or flags.get("internal") or flags.get("superseded_by_guidance") or flags.get("turn_interruption")
                or flags.get("source_runtime_id") != "tcode-native" or flags.get("outcome_status") != "completed"
                or flags.get("goal_id") or flags.get("async_completion_receipt") or flags.get("guidance")):
            return False
    proof = answer.verification or {}
    return isinstance(proof, dict) and proof.get("verification_status") == "NOT_REQUIRED"


def is_continuation_only(value: str, *, include_acknowledgements: bool = True) -> bool:
    text = str(value or "").strip().lower().strip("。.!！,， ")
    if text in {"好的", "好", "ok", "okay"}:
        return include_acknowledgements
    return text in {
        "继续", "好的继续", "好的，继续", "请继续", "继续执行", "继续下一步",
        "continue", "please continue", "go on", "proceed",
    }


def latest_user_goal(messages: list[Any]) -> str:
    """Return the latest real user goal, excluding runtime control messages."""

    for message in reversed(messages or []):
        if is_real_user_message(message):
            return str(getattr(message, "content", "") or "").strip()
    return ""


def commentary_start(messages: list[Any]) -> int | None:
    """Last narrated tool request, or the first silent one in this user turn.

    Host receipts and budget reminders are not new model decisions. Preloaded
    tool results without an assistant request are not an opening, either.
    """
    start = None
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        metadata = getattr(message, "metadata", None) or {}
        if is_real_user_message(message) or "guidance_handoff" in metadata:
            break
        if (message.role != "assistant" or metadata.get("internal")
                or metadata.get("superseded_by_guidance") or metadata.get("public_commentary")):
            continue
        if getattr(message, "tool_calls", None):
            start = index
        if str(message.content or "").strip():
            break
    return start


def preceding_side_notes(messages: list[Any]) -> tuple[str, ...]:
    """Only immediately preceding, explicitly saved notes can ground a follow-up answer."""
    notes = []
    for message in reversed(messages[-8:]):
        if getattr(message, "role", None) == "system":
            continue
        meta = getattr(message, "metadata", None) or {}
        source = meta.get("side_chat_source")
        if (getattr(message, "role", None) != "user" or not isinstance(source, dict) or not source.get("session_id")
                or meta.get("internal") or meta.get("guidance") or meta.get("superseded_by_guidance")
                or not re.fullmatch(r"relay-[0-9a-f]{64}", getattr(message, "id", "") or "")):
            break
        # The host bounds and redacts the note at send time. Do not include
        # the originating session, its title or any private side history.
        text = str(message.content or "").strip()
        notes.append(text if len(text) <= 3000 else text[:3000] + "…")
        if len(notes) == 2:
            break
    return tuple(reversed(notes))


def applied_turn_guidance(messages: list[Any], turn_id: str) -> tuple[str, ...]:
    """Select only runtime-applied user steering for this exact turn."""
    if not turn_id:
        return ()
    directives = []
    for message in messages or []:
        if getattr(message, "role", "") != "user":
            continue
        metadata = getattr(message, "metadata", {}) or {}
        guidance = metadata.get("guidance")
        if (
            not metadata.get("internal")
            and isinstance(guidance, dict)
            and guidance.get("mode") == "steer"
            and guidance.get("target_turn_id") == turn_id
            and guidance.get("applied_safe_point")
        ):
            directives.append(str(getattr(message, "content", "") or ""))
    return tuple(text.strip() for text in directives if text.strip())


def pending_guidance_handoff(messages: list[Any]) -> list[Any]:
    """Applied guidance that has not yet received a fresh model response."""
    result = []
    for message in reversed(messages):
        metadata = getattr(message, "metadata", {}) or {}
        if getattr(message, "role", "") == "assistant" and not metadata.get("superseded_by_guidance"):
            break
        if getattr(message, "role", "") == "user" and isinstance(metadata.get("guidance_handoff"), dict):
            result.append(message)
        elif is_real_user_message(message):
            break
    return list(reversed(result))


def bound_literature_only(text: str) -> bool:
    """Recognize an explicit source boundary, not a preference for a search provider."""
    return bool(re.search(
        r"(?:只|仅)(?:用|使用|通过)\s*(?:已(?:经)?(?:绑定|连接|配置|接入)的?\s*)?"
        r"(?:S\d+\s*的?\s*)?(?:统一)?(?:文献|论文)(?:检索|下载)?\s*(?:服务|MCP)"
        r"(?:\s*(?:和|与|及|、)\s*(?:当前)?(?:工作区|本地)(?:文件|资料)?)?\s*(?:[，。！？；,;\n]|$)"
        r"|\buse only (?:the )?(?:(?:bound|configured|connected) )?(?:literature|paper) (?:service|MCP)s?\b",
        text, re.I))


_COMMAND_BAN = re.compile(
    r"(?:不要|不用|无需|禁止|不必|不能|别|不许|不得|不允许)(?:再|去|使用|用|调用|运行|执行|任何|其他|\s)*命令"
    r"|(?:不要|禁止|不得|不允许|不)(?:调用|使用|执行)[^。；;\n]{0,80}\bShell\b"
    r"|\b(?:no shell|do not (?:use|call|execute) (?:the )?shell)\b",
    re.IGNORECASE,
)


def forbids_commands(text: str) -> bool:
    return bool(_COMMAND_BAN.search(text))


def request_denied_tools(messages: list[Any]) -> list[str]:
    """Enforce explicit tool bans across repair turns, not tool/PDF text.

    This narrow guard is not a general natural-language permission compiler.
    Other permissions still go through the existing policy/contract boundary.
    """
    goal = latest_user_goal(messages)
    denied = ["exec", "bash", "process"] if forbids_commands(goal) else []
    if bound_literature_only(goal):
        denied.extend(("webfetch", "websearch", "internet_content", "browser"))
    return denied


def side_chat_import_message(record):
    from .types import Message
    return Message(id=record["id"], role="user", content=record["content"], metadata={
        "internal": True, "event_type": "side_chat_import", "side_session_id": record["side_session_id"],
        "user_directives": record.get("user_directives", []),
    })


def consume_pending_side_chat_imports(agent):
    """Attach at a model-request safe point, never in the middle of a tool pair."""
    session = getattr(agent, "_existing_session", None)
    imports = (getattr(session, "metadata", None) or {}).get("side_chat_imports") or {}
    known = {message.id for message in agent.messages}
    for record in imports.values():
        if record.get("pending"):
            if record["id"] not in known:
                agent.messages.append(side_chat_import_message(record))
                known.add(record["id"])
            else:
                for message in agent.messages:
                    if message.id == record["id"]:
                        message.metadata.update(side_chat_import_message(record).metadata)
            record["pending"] = False


__all__ = ["is_real_user_message", "latest_user_goal"]
