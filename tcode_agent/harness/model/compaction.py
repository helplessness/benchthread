"""Reduce transient model inputs without rewriting the original session or its display history."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Optional

from ...providers.base import ChatMessage, ContextLimitError

if TYPE_CHECKING:
    from ..prompt_builder import AgentPromptBuilder


def smaller_request(
    builder: AgentPromptBuilder, messages: list[ChatMessage], tools, max_chars: int
) -> list[ChatMessage]:
    """Bound observations in the assembled request. Never alter the session or execute a tool."""
    from ...context.budget import shorten_text, token_estimate

    if str(getattr(builder.agent.provider, "model_ref", "")).startswith("site:"):
        raise ContextLimitError()
    # The system prompt, full human instructions (including the goal, restore
    # payload and ledger), tool IDs, arguments and signed reasoning stay intact.
    # Do not cut a lookup handle, a tool call or an image out of its group.
    before = builder._estimate_chat_payload_chars(messages, tools)
    budget = min(max_chars * 9 // 10, before - 1)
    projected = list(messages)
    for i, item in enumerate(messages):
        if item.role not in ("tool", "assistant") or item.images or item.tool_calls:
            continue
        content = item.content or ""
        if "context_expand" in content:
            continue
        size = token_estimate(content)
        if size <= 96:
            continue
        limit = min(1200 if item.role == "assistant" else 600, size // 2)
        projected[i] = replace(item, content=shorten_text(content, token_limit=limit))
    if builder._estimate_chat_payload_chars(projected, tools) > budget:
        # Many short replies can overflow together. Keep the latest reply,
        # all user turns, tool groups, image references and signed state.
        last = next((i for i in reversed(range(len(messages))) if messages[i].role == "assistant"), -1)
        projected = [
            item for i, item in enumerate(projected)
            if i >= last or item.role != "assistant" or item.tool_calls or item.tool_call_id
            or item.images or item.reasoning_blocks or item.reasoning_content
            or item.requires_computer_image or item.skipped_computer_step
            or "context_expand" in (item.content or "") or "[SESSION SUMMARY]" in (item.content or "")
        ]
    if builder._estimate_chat_payload_chars(projected, tools) > budget:
        raise ContextLimitError()
    return projected


def trim_for_retry(
    builder: AgentPromptBuilder,
    messages: list[ChatMessage],
    *,
    max_total_chars: Optional[int] = None,
    per_message_limit: Optional[int] = None,
) -> list[ChatMessage]:
    max_total = max_total_chars or builder._retry_total_chars()
    per_message = per_message_limit or builder._retry_per_message_chars()
    remaining = max_total
    selected: list[ChatMessage] = []

    for msg in reversed(messages or []):
        if remaining <= 0:
            break
        # A prose continuation has no tools. Preserve projected images and
        # receipt provenance, but never send executable calls or elevate tool
        # output to a system instruction.
        if msg.role == "tool":
            msg = builder._tool_message_as_context(msg)
        role = msg.role if msg.role in {"system", "user", "assistant"} else "user"
        limit = min(per_message, remaining)
        text = builder._shorten_text(str(msg.content or ""), limit=limit)[:limit]
        remaining -= len(text)
        selected.append(
            ChatMessage(role=role, content=text, images=getattr(msg, "images", None))
        )

    selected.reverse()
    return selected
