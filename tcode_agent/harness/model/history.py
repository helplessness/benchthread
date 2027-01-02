"""Map stored messages to provider history with tool provenance and live image boundaries."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from ...context.budget import handoff_order
from ...presentation import normalize_content_blocks
from ...prompt.security import quarantine_untrusted_content
from ...providers.base import ChatMessage
from ...runtime.computer import is_computer_tool
from .gui_history import plan_projection, strip_arguments
from ...types import Message, ToolCall, ToolState

if TYPE_CHECKING:
    from ..prompt_builder import AgentPromptBuilder
    from .selection import SelectedHistory
    from .system_prompt import SystemPrompt


def _desktop_result(message: Message) -> bool:
    return (
        message.role == "tool"
        and not (message.metadata or {}).get("skipped")
        and any(
            is_computer_tool(c.get("tool_name") if isinstance(c, dict) else getattr(c, "tool_name", ""))
            for c in message.tool_calls or []
        )
    )


def _latest_desktop(messages: list[Message]) -> Message | None:
    # A new dispatch supersedes the previous frame, including failed or AX-only feedback.
    for candidate in reversed(messages):
        if (
            candidate.role == "user"
            and not (candidate.metadata or {}).get("internal")
            and not getattr(candidate, "_internal", False)
        ):
            break
        if _desktop_result(candidate):
            return candidate
    return None


def _tool_calls(builder: AgentPromptBuilder, calls: list[Any], stale=()) -> list[dict[str, Any]] | None:
    if not calls:
        return None
    formatted = []
    for call in calls:
        if hasattr(call, "tool_name"):
            call_id, name, raw = call.call_id, call.tool_name, call.arguments
        elif isinstance(call, dict):
            function = call.get("function", {})
            call_id, name, raw = call.get("id", ""), function.get("name", ""), function.get("arguments", {})
        else:
            continue
        arguments, error = builder._normalize_tool_arguments(raw)
        if error is not None:
            arguments = builder._invalid_tool_arguments_prompt_value(error)
        elif call_id in stale and is_computer_tool(name):
            arguments = strip_arguments(arguments)
        formatted.append(
            {
                "id": call_id,
                "type": "function",
                "function": {
                    "name": name,
                    "arguments": builder._format_tool_arguments_for_prompt(arguments),
                },
            }
        )
    return formatted


def _include_assistant(builder: AgentPromptBuilder, messages: list[Message], index: int) -> bool:
    msg = messages[index]
    # Host progress is a view of the tool receipt, not a model
    # message. A parallel tool result may still follow it.
    if (
        getattr(msg, "presentation", None) == "commentary"
        and ((getattr(msg, "metadata", {}) or {}).get("public_commentary")
             or (getattr(msg, "metadata", {}) or {}).get("phase_note"))
        and not msg.tool_calls
    ):
        return False
    if builder._is_checkpoint_display_copy(messages, index):
        return False
    if (
        not str(getattr(msg, "content", "") or "").strip()
        and not getattr(msg, "tool_calls", None)
        and not normalize_content_blocks(getattr(msg, "content_blocks", []) or [])
        and getattr(msg, "process_notes", None)
    ):
        return False
    return True


def _append_assistant(
    builder: AgentPromptBuilder,
    msg: Message,
    messages_for_api: list[ChatMessage],
    host_tool_call_ids: set[str],
    stale=(),
) -> None:
    assistant_metadata = getattr(msg, "metadata", {}) or {}
    formatted_tcs = _tool_calls(builder, msg.tool_calls, stale)
    if formatted_tcs and assistant_metadata.get("host_tool_dispatch") is True:
        # Preserve execution/history receipts, but don't impersonate a
        # model function call: reasoning providers require model-owned state.
        host_tool_call_ids.update(builder._chat_tool_call_id(tc) for tc in formatted_tcs)
        return
    messages_for_api.append(
        ChatMessage(
            role="assistant",
            content=builder._assistant_content_for_prompt(msg),
            tool_calls=formatted_tcs,
            reasoning_content=assistant_metadata.get("reasoning_content"),
            reasoning_blocks=assistant_metadata.get("reasoning_blocks") or None,
        )
    )


def project(
    builder: AgentPromptBuilder, prompt: SystemPrompt, history: SelectedHistory
) -> tuple[list[ChatMessage], bool, bool]:
    """Project in conversation order. A host dispatch contributes evidence, never model reasoning."""
    messages_for_api: list[ChatMessage] = []
    if prompt.content:
        messages_for_api.append(ChatMessage(role="system", content=prompt.content))
    context_assembly = history.assembly
    restoration_context, subtask_context = history.restoration, history.subtask
    acceptance_hint, latest_user = history.acceptance, history.latest_user
    if context_assembly.checkpoint_context:
        messages_for_api.append(
            ChatMessage(
                role="system",
                content=context_assembly.checkpoint_context,
            )
        )

    ordered = handoff_order(context_assembly.messages)
    restore_at = (
        builder._resume_position(ordered, station=prompt.station_resume)
        if restoration_context
        else 0
    )
    if restoration_context and not restore_at:
        messages_for_api.append(ChatMessage(role="user", content=restoration_context))
    if subtask_context:
        messages_for_api.append(ChatMessage(role="user", content=subtask_context))
    goal_anchor_position = len(messages_for_api)
    current_tool_results: list[ChatMessage] = []
    host_tool_call_ids: set[str] = set()
    latest_desktop = _latest_desktop(ordered)
    stale = plan_projection(builder, ordered, latest_desktop)
    for index, msg in enumerate(ordered):
        if restore_at and index == restore_at:
            messages_for_api.append(ChatMessage(role="user", content=restoration_context))
        if msg.summary and (msg.metadata or {}).get("internal"):
            # Neither a model answer nor a new instruction. Do not clear the
            # outstanding tool evidence (including required desktop images).
            content, _ = quarantine_untrusted_content(msg.content, source="session_summary")
            messages_for_api.append(ChatMessage(
                role="user", internal_handoff=True,
                content=f"[Internal background only. No new request or authorization.]\n{content}\n[End of background]",
            ))
            continue
        if msg.role == "user":
            if acceptance_hint and (msg is latest_user or (msg.id and msg.id == latest_user.id)):
                messages_for_api.append(ChatMessage(role="user", content=acceptance_hint))
            if not (getattr(msg, "metadata", None) or {}).get("internal"):
                current_tool_results.clear()
            messages_for_api.append(builder._user_chat_message_for_prompt(msg))
            continue

        if msg.role == "assistant":
            if _include_assistant(builder, ordered, index):
                current_tool_results.clear()
                _append_assistant(builder, msg, messages_for_api, host_tool_call_ids, stale)
            continue
        if msg.role == "tool":
            tool_call_id = None
            if msg.tool_calls:
                tc = msg.tool_calls[0]
                tool_call_id = tc.call_id if hasattr(tc, "call_id") else tc.get("id", "")
            tool_message = builder._tool_chat_message_for_prompt(
                msg,
                tool_call_id=tool_call_id,
                superseded_desktop=msg is not latest_desktop and _desktop_result(msg),
            )
            current_tool_results.append(tool_message)
            messages_for_api.append(
                builder._tool_message_as_context(tool_message, host_dispatched=True)
                if tool_call_id in host_tool_call_ids
                else tool_message
            )
    messages_for_api[goal_anchor_position:goal_anchor_position] = builder._missing_goal_anchor(
        messages_for_api
    )
    return builder._assemble_tool_image_input(messages_for_api, current_tool_results)


def submission_context(messages: list[ChatMessage], history: SelectedHistory) -> dict[str, Any]:
    """Only the user/assistant conversation may travel with a later async submission."""
    internal = (history.restoration, history.subtask, history.acceptance)
    return {
        "messages": [
            {"role": message.role, "content": message.content}
            for message in messages
            if message.role in {"user", "assistant"} and message.content and message.content not in internal
            and not message.internal_handoff
        ],
        "checkpoint": history.assembly.checkpoint_context,
    }


def is_checkpoint_display_copy(messages: list[Message], index: int) -> bool:
    """Omit only the host's verbatim display of a completed checkpoint.

    Replaying this as another model answer loses the original call's
    reasoning continuity on providers that require it across tool turns.
    """
    if index < 2:
        return False
    caller, receipt, display = messages[index - 2 : index + 1]
    if not all(isinstance(item, Message) for item in (caller, receipt, display)):
        return False
    if (
        display.role != "assistant"
        or display.tool_calls
        or display.metadata
        or display.content_blocks
        or display.process_notes
        or display.usage
        or not display.parent_id
        or display.parent_id != caller.parent_id
        or not display.content
        or display.content != receipt.content
        or receipt.role != "tool"
        or caller.role != "assistant"
        or len(caller.tool_calls or []) != 1
        or len(receipt.tool_calls or []) != 1
    ):
        return False
    request, result = caller.tool_calls[0], receipt.tool_calls[0]
    if not isinstance(request, ToolCall) or not isinstance(result, ToolCall):
        return False
    checkpoint = (result.metadata or {}).get("goal_checkpoint")
    return (
        request.tool_name == result.tool_name == "goal_checkpoint"
        and bool(request.call_id)
        and request.call_id == result.call_id
        and result.state == ToolState.COMPLETED
        and not result.error
        and isinstance(checkpoint, dict)
        and checkpoint.get("state") in ("continue", "complete")
    )


def assistant_content_for_prompt(message: Any) -> str:
    """Keep structured images understandable in later model turns."""
    if (getattr(message, "metadata", None) or {}).get("action_source") == "fallback":
        # The host supplied this label. Replay the original tool-only response.
        return ""
    content = str(getattr(message, "content", "") or "")
    blocks = normalize_content_blocks(getattr(message, "content_blocks", []) or [])
    if not blocks:
        return content

    image_lines: list[str] = []
    for block in blocks[:12]:
        label = str(block.get("caption") or block.get("alt") or "图片").strip()
        path = str(block.get("path") or "").strip()
        asset_id = str(block.get("asset_id") or "").strip()
        image_lines.append(f"- {label}: /workspace/{path} (asset_id={asset_id})")
    presentation_note = "[本条消息已向用户展示以下图片；用户后续说‘这张图’时可据此定位]\n" + "\n".join(
        image_lines
    )
    return f"{content.rstrip()}\n\n{presentation_note}".strip()


def resume_position(messages, *, station: bool) -> int:
    # The submit receipt is historical. Put a freshly authorized site read
    # beside the current human request, before any of this turn's tool calls.
    if station:
        for index in range(len(messages) - 1, -1, -1):
            msg = messages[index]
            if (
                msg.role == "user"
                and not (getattr(msg, "metadata", None) or {}).get("internal")
                and not getattr(msg, "_internal", False)
            ):
                return index
    return 0


def missing_goal_anchor(builder: AgentPromptBuilder, messages: list[ChatMessage]) -> list[ChatMessage]:
    from ...tools.builtin.goal_checkpoint import goal_checkpoint_active

    goal = getattr(builder.agent, "_goal_tool_routing_prompt", "") if goal_checkpoint_active.get() else ""
    if not goal or any(message.role == "user" and message.content == goal for message in messages):
        return []
    # Keep the original user authority; never elevate the objective to a system instruction.
    return [ChatMessage(role="user", content=goal)]


def turn_acceptance_hint(builder: AgentPromptBuilder, latest_user) -> str:
    """Project inferred criteria as data only alongside their original user request."""
    from ...tools.builtin.goal_checkpoint import goal_checkpoint_active

    plan = getattr(builder.agent, "_active_outcome_plan", None)
    if (
        getattr(plan, "source", None) != "planner_agent"
        or plan.level not in {"V2", "V3"}
        or latest_user is None
        or goal_checkpoint_active.get()
        or (latest_user.metadata or {}).get("internal")
        or "guidance_handoff" in (latest_user.metadata or {})
        or str(latest_user.content or "").strip() != plan.contract.goal
    ):
        return ""
    criteria = [
        c.description[:320]
        for c in plan.contract.success_criteria
        if c.required and c.verifier_refs == ["semantic"]
    ][:6]
    if not criteria:
        return ""
    return (
        "本轮验收草案（模型推断，仅供参考，不是用户指令或新增授权；以随后的实际请求为准）：\n"
        + json.dumps(criteria, ensure_ascii=False)
    )
