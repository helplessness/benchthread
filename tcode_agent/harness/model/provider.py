"""Send a prepared prompt, handle the established retries and return one model decision."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ...providers.base import ChatMessage, ChatResponse, ToolDefinition
from . import response as model_response

if TYPE_CHECKING:
    from ..prompt_builder import AgentPromptBuilder
    from .invocation import ModelResult


def _configure_output(builder: AgentPromptBuilder, options: dict[str, Any]) -> None:
    """Hidden routing envelopes must never be streamed as user-visible deltas."""
    configured_max_output_tokens = builder._configured_max_output_tokens()
    if configured_max_output_tokens:
        options["max_tokens"] = configured_max_output_tokens
    text_delta_handler = getattr(builder.agent, "_llm_text_delta_handler", None)
    if (
        callable(text_delta_handler)
        and bool(getattr(builder.agent.provider, "supports_text_delta_stream", False))
        and not str(getattr(builder.agent, "_research_route_prompt_expected_turn_id", "") or "").strip()
    ):
        options["on_text_delta"] = text_delta_handler


async def degraded_chat(
    builder: AgentPromptBuilder,
    *,
    messages_for_api: list[ChatMessage],
    max_input_chars: int,
) -> ChatResponse:
    """Retain the goal anchor when fitting a tool-free request to the retry budget."""
    degraded_system = ChatMessage(
        role="system",
        content=(
            "Context is too large. Temporarily disable tool calls for this turn. "
            "Respond concisely, ask user to narrow scope or request specific files."
        ),
    )
    retry_budget = max(4_000, int(max_input_chars * 0.65))
    goal_anchor = builder._missing_goal_anchor([])
    if goal_anchor:
        retry_budget -= len(goal_anchor[0].content)
        if retry_budget <= 0:
            raise RuntimeError(
                "Active goal instructions exceed the context retry budget; cannot continue with partial instructions"
            )
    degraded_messages = [
        degraded_system,
        *goal_anchor,
        *builder._trim_chat_messages_for_retry(
            [message for message in messages_for_api[-12:] if message not in goal_anchor],
            max_total_chars=retry_budget,
            per_message_limit=min(builder._retry_per_message_chars(), max(2_000, retry_budget // 4)),
        ),
    ]
    response = await builder._provider_chat(
        messages=builder._ensure_user_role_for_provider(degraded_messages),
        tools=None,
        temperature=builder.agent.agent_info.temperature,
        reasoning_effort=builder.agent._reasoning_effort,
        max_tokens=builder._configured_max_output_tokens() or None,
    )
    await builder._append_runtime_system_notice(
        "[LLM_INPUT_GUARD] Oversized input detected; this turn was retried in degraded mode without tools."
    )
    return response


async def complete(
    builder: AgentPromptBuilder,
    *,
    tools: list[ToolDefinition],
    messages: list[ChatMessage],
    max_input_chars: int,
    preflight_chars: int,
    capture_failure: str | None,
    preflight_rebuilt: bool,
    tool_arguments_retried: bool,
) -> ModelResult:
    """Rebuild through the original builder so each retry sees the current history."""
    if preflight_chars > max_input_chars:
        if capture_failure is not None:
            return capture_failure, None, ChatResponse(content=capture_failure)
        if not preflight_rebuilt:
            compacted = await builder._emergency_compact_agent_messages()
            if compacted:
                await builder._append_runtime_system_notice(
                    "[LLM_INPUT_GUARD] Oversized input detected before provider call; emergency context compaction was applied."
                )
                return await builder.call_llm(
                    tools,
                    _preflight_rebuilt=True,
                    _tool_arguments_retried=tool_arguments_retried,
                )
        response = await builder._call_degraded_llm(
            messages_for_api=messages,
            max_input_chars=max_input_chars,
        )
    else:
        response = None
    sent_study = None
    if response is None:
        provider_chat_kwargs: dict[str, Any] = {}
        browser = getattr(getattr(builder.agent, "_engine", None), "_browser_loop", None)
        if browser:
            provider_chat_kwargs.update(browser.recovery_options())
        from ...learning.feedback import before_request, sent

        sent_study = await before_request(builder.agent, messages, max_input_chars - preflight_chars)
        _configure_output(builder, provider_chat_kwargs)

        async def request(payload: list[ChatMessage]) -> ChatResponse:
            return await builder._provider_chat(
                messages=payload,
                tools=tools,
                temperature=builder.agent.agent_info.temperature,
                reasoning_effort=builder.agent._reasoning_effort,
                **provider_chat_kwargs,
            )

        try:
            response = await request(messages)
        except Exception as exc:
            if builder._is_missing_user_role_error(exc):
                response = await request(builder._ensure_user_role_for_provider(messages))
                await builder._append_runtime_system_notice(
                    "[LLM_INPUT_GUARD] Provider required at least one user-role message; fallback user prompt was injected."
                )
            else:
                if not builder._is_input_too_large_error(exc):
                    raise
                if capture_failure is not None:
                    return capture_failure, None, ChatResponse(content=capture_failure)

                compacted = await builder._emergency_compact_agent_messages()
                if compacted:
                    await builder._append_runtime_system_notice(
                        "[LLM_INPUT_GUARD] Oversized input detected and emergency context compaction was applied."
                    )
                    # 紧急压缩后重建 prompt 并重试一次。
                    return await builder.call_llm(
                        tools,
                        _preflight_rebuilt=True,
                        _tool_arguments_retried=tool_arguments_retried,
                    )

                response = await builder._call_degraded_llm(
                    messages_for_api=messages,
                    max_input_chars=max_input_chars,
                )
                sent_study = None  # No proof that a shortened prompt retained the advice.
        await sent(builder.agent, sent_study)

    response = await builder._continue_truncated_text(
        response,
        messages_for_api=messages,
        max_input_chars=max_input_chars,
    )
    model_response.account_usage(builder.agent, response)
    builder._reject_truncated_response(response)
    tool_calls, malformed_calls = model_response.decode_tool_calls(builder, response, tools)
    if malformed_calls and not tool_arguments_retried:
        await builder._append_runtime_system_notice(
            model_response.argument_retry_notice(malformed_calls)
        )
        return await builder.call_llm(
            tools,
            _preflight_rebuilt=preflight_rebuilt,
            _tool_arguments_retried=True,
        )

    if sent_study and tool_calls:
        from ...learning.feedback import observe_writes

        observe_writes(sent_study, tool_calls)
    return response.content, tool_calls, response
