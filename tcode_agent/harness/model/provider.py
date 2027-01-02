"""Send a prepared prompt, handle the established retries and return one model decision."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any

from ...providers.base import ChatMessage, ChatResponse, ContextLimitError, ProviderRequestError, ToolDefinition
from . import composer, response as model_response
from .images import active_image_answer
from .topic import consume_topic, without_topic_tool
from .compaction import smaller_request as _smaller_request

if TYPE_CHECKING:
    from ...memory.delivery import Delivery
    from ..prompt_builder import AgentPromptBuilder
    from .invocation import ModelResult


def _side_chat(builder: AgentPromptBuilder) -> bool:
    session = getattr(builder.agent, "_existing_session", None)
    return bool((getattr(session, "metadata", None) or {}).get("side_question"))


def _side_text(handler):
    """Hold a possible tool envelope at the start of a streamed response, even across deltas."""
    prefix = ""
    decided = False
    blocked = False

    async def emit(text: str) -> None:
        nonlocal prefix, decided, blocked
        if blocked:
            return
        if not decided:
            prefix += text
            start = prefix.lstrip()
            if not start or start == "<":
                return
            if start.startswith(("<｜", "<|")):
                blocked = True
                return
            text, prefix, decided = prefix, "", True
        await handler(text)

    return emit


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
        options["on_text_delta"] = (
            _side_text(text_delta_handler) if _side_chat(builder) or active_image_answer(builder.agent) else text_delta_handler
        )
        if getattr(builder.agent.provider, "supports_commentary_events", False) is True:
            note_handler = getattr(builder.agent, "_llm_public_note_handler", None)
            if callable(note_handler):
                options["on_public_commentary"] = note_handler


async def _announce_retry(agent) -> None:
    emit = getattr(agent, "_agent_event_emitter", None)
    if callable(emit):
        try:
            result = emit({"kind": "context_compaction", "status": "retrying",
                           "session_id": getattr(agent, "session_id", "")})
            if hasattr(result, "__await__"):
                await result
        except Exception:
            pass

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
    memory_delivery: Delivery | None = None,
) -> ModelResult:
    """Send at most one smaller request per decision, only before any visible output."""
    from ...learning.feedback import before_request, sent

    options: dict[str, Any] = {}
    browser = getattr(getattr(builder.agent, "_engine", None), "_browser_loop", None)
    if browser:
        options.update(browser.recovery_options())
    _configure_output(builder, options)
    if memory_delivery:
        # Validate the full text before the first draft reaches the frontend.
        options.pop("on_text_delta", None)
        options.pop("on_public_commentary", None)
    hint = composer.instruction(builder.agent)
    hint_chars = len(hint) + len("user") if hint else 0
    if (memory_delivery or active_image_answer(builder.agent) or not messages
            or messages[0].role != "system" or preflight_chars + hint_chars > max_input_chars):
        hint = ""
        hint_chars = 0
    streamed = False
    handler = options.get("on_text_delta")
    if handler:
        async def on_text_delta(text):
            nonlocal streamed
            streamed = streamed or bool(text)
            await handler(text)
        options["on_text_delta"] = on_text_delta

    async def request(payload: list[ChatMessage]) -> ChatResponse:
        output = None
        request_options = options.copy()
        plan = getattr(builder.agent, "_active_outcome_plan", None)
        advice = getattr(plan, "reason_code", "") == "chat_advice"
        draft = composer.AdviceText(request_options["on_text_delta"]) if advice and handler else None
        if draft:
            request_options["on_text_delta"] = draft
        if hint and payload and payload[0].role == "system":
            # As with the acceptance hint, keep the host note close to the
            # current question in long histories. Preserve the exact user row,
            # the cacheable prefix and every assistant/tool pair.
            if len(payload) > 2 and payload[-1].role == "user" and not payload[-1].internal_handoff:
                note = ChatMessage("user", hint, internal_handoff=True)
                payload = [*payload[:-1], note, payload[-1]]
            else:
                payload = [replace(payload[0], content=payload[0].content + "\n\n" + hint), *payload[1:]]
            request_options["_inline_composer"] = True
        inline = bool(request_options.get("_inline_composer"))
        filter_trailer = inline or composer.request_mode(builder.agent) == "closed"
        turn = getattr(builder.agent, "_active_research_turn_id", "")
        committed = bool(turn and turn == getattr(builder.agent, "_research_route_committed_turn_id", ""))
        if (filter_trailer or committed) and handler:
            output = composer.VisibleText(
                request_options["on_text_delta"], suggestions=filter_trailer, committed=committed,
            )
            request_options["on_text_delta"] = output
        result = await builder._provider_chat(
            messages=payload, tools=tools, temperature=builder.agent.agent_info.temperature,
            reasoning_effort=builder.agent._reasoning_effort, **request_options,
        )
        if advice and result.content:
            result.content = composer.advice_text(result.content)
        if filter_trailer:
            composer.separate(result, accept=inline,
                              routed=bool(getattr(builder.agent, "_research_route_prompt_expected_turn_id", "")))
        if committed and result.content:
            from ...research import ResearchRouteEnvelopeParser
            result.content = ResearchRouteEnvelopeParser.visible_reply(result.content)
        if output:
            await output.finish()
        if draft:
            await draft.finish()
        return result

    sent_study = None
    try:
        if preflight_chars > max_input_chars:
            raise ContextLimitError()
        sent_study = await before_request(builder.agent, messages, max_input_chars - preflight_chars - hint_chars)
        response = await request(messages)
    except ContextLimitError:
        if capture_failure is not None:
            return capture_failure, None, ChatResponse(content=capture_failure)
        if preflight_rebuilt or streamed:
            raise
        messages = _smaller_request(builder, messages, tools, max_input_chars)
        preflight_rebuilt = True
        await _announce_retry(builder.agent)
        response = await request(messages)
    except Exception as exc:
        if streamed or not builder._is_missing_user_role_error(exc):
            raise
        messages = builder._ensure_user_role_for_provider(messages)
        response = await request(messages)
        await builder._append_runtime_system_notice(
            "[LLM_INPUT_GUARD] Provider required at least one user-role message; fallback user prompt was injected."
        )
    await sent(builder.agent, sent_study)
    response = await builder._continue_truncated_text(
        response,
        messages_for_api=messages,
        max_input_chars=max_input_chars,
    )
    model_response.account_usage(builder.agent, response)
    builder._reject_truncated_response(response)
    unexecuted = model_response.UNEXECUTED_TOOL_TEXT.match((response.content or "").lstrip())
    if active_image_answer(builder.agent) and (unexecuted or getattr(response, "tool_calls", None)):
        # Reuse the one malformed-output retry, with the same quarantined
        # observations. Do not dispatch, re-read or duplicate visible prose.
        if tool_arguments_retried or (streamed and not unexecuted):
            raise ProviderRequestError("未能根据识图结果生成文字回答，请换个问法后再试。")
        return await builder.call_llm([], _preflight_rebuilt=preflight_rebuilt, _tool_arguments_retried=True)
    if _side_chat(builder) and unexecuted:
        # Share the single malformed-call retry. No raw markup is added to
        # conversation history, used as evidence or offered to the predictor.
        if tool_arguments_retried:
            raise ProviderRequestError("抱歉，侧聊这次没能正常回复，请再试一次。")
        return await builder.call_llm(
            without_topic_tool(tools), _preflight_rebuilt=preflight_rebuilt, _tool_arguments_retried=True,
        )
    tool_calls, malformed_calls = model_response.decode_tool_calls(builder, response, tools)
    if tool_calls:
        tool_calls = consume_topic(response, tools, tool_calls, malformed_calls)
    native = getattr(response, "native_commentary", "")
    if native and not tool_calls and not response.commentary_only and not (response.content or "").strip():
        raise ProviderRequestError("模型仅返回了进度，没有给出操作或最终答复。")
    if (memory_delivery and not malformed_calls and getattr(response, "finish_reason", "") in (None, "", "stop", "end_turn", "tool_calls")
            and messages and messages[0].role == "system"
            and all(r.evidence in (messages[0].content or "") for r in memory_delivery.records)):
        if memory_delivery.kind == "conflict" or not tool_calls:
            from ...memory.service import ScopedMemoryService

            kind, text = memory_delivery.kind, memory_delivery.text
            if kind == "missing" and (
                len(messages) != 2 or messages[1].role != "user" or not builder.agent.messages
                or messages[1].content != builder.agent.messages[0].content
            ):
                # Extra evidence (e.g. a checkpoint or an attachment) may supply the format.
                return response.content, tool_calls, response
            if memory_delivery.records and not memory_delivery.override:
                service = ScopedMemoryService(builder.agent.workdir)
                if not await service.still_current(memory_delivery.records):
                    kind = "stale"
                    text = "当前项目记忆已变化或无法唯一核实这条约定。请重新确认适用的记录。"
            response.memory_check = {
                "kind": kind, "changed": text != response.content,
                "ids": [r.memory_id for r in memory_delivery.records],
            }
            return text, None, response
    if malformed_calls and not tool_arguments_retried:
        await builder._append_runtime_system_notice(
            model_response.argument_retry_notice(malformed_calls)
        )
        return await builder.call_llm(
            without_topic_tool(tools),
            _preflight_rebuilt=preflight_rebuilt,
            _tool_arguments_retried=True,
        )

    if sent_study and tool_calls:
        from ...learning.feedback import observe_writes

        observe_writes(sent_study, tool_calls)
    return response.content, tool_calls, response
