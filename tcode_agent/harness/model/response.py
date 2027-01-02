"""Handle model output limits, token accounting and tool argument decoding."""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

from ...providers.base import (
    ChatMessage,
    ChatResponse,
    ModelOutputBudgetError,
    ToolDefinition,
)

if TYPE_CHECKING:
    from ..prompt_builder import AgentPromptBuilder


# A text envelope is not a provider tool call. Never interpret its contents.
UNEXECUTED_TOOL_TEXT = re.compile(r"<[｜|]+DSML[｜|]+\s*(?:calls|invoke|function_calls)\b")


def reject_truncated_response(response: Any) -> None:
    """Never execute partial calls or synthesize success from a cut-off response."""

    reason = str(getattr(response, "finish_reason", "") or "").strip().lower()
    if reason in {"length", "max_tokens"}:
        raise ModelOutputBudgetError(
            "LLM output budget exhausted "
            f"(finish_reason={reason}); no tool from this response was executed. "
            "Check reasoning effort and output size before rerunning; "
            "do not repeat the unchanged request."
        )


def append_without_repeated_boundary(current: str, continuation: str) -> str:
    """Join continuation text without duplicating an exact boundary."""

    left = str(current or "")
    right = str(continuation or "")
    overlap_limit = min(2_000, len(left), len(right))
    for size in range(overlap_limit, 0, -1):
        if left[-size:] == right[:size]:
            return left + right[size:]
    if left and right and not left.endswith(("\n", " ")) and not right.startswith(("\n", " ")):
        return left + "\n" + right
    return left + right


async def continue_truncated_text(
    builder: AgentPromptBuilder,
    response: ChatResponse,
    *,
    messages_for_api: list[ChatMessage],
    max_input_chars: int,
) -> ChatResponse:
    """Continue cut-off prose; partial tool calls remain forbidden."""

    reason = str(getattr(response, "finish_reason", "") or "").strip().lower()
    if reason not in {"length", "max_tokens"}:
        return response
    if getattr(response, "tool_calls", None):
        builder._reject_truncated_response(response)

    rounds = builder._env_int("TCODE_LLM_OUTPUT_CONTINUATION_ROUNDS", 2, minimum=0)
    rounds = min(rounds, 5)
    max_chars = builder._env_int("TCODE_LLM_OUTPUT_CONTINUATION_MAX_CHARS", 80_000, minimum=4_000)
    combined = str(getattr(response, "content", "") or "")
    usage = dict(getattr(response, "usage", None) or {})
    latest = response

    for _ in range(rounds):
        if len(combined) >= max_chars:
            break
        continuation_input = builder._trim_chat_messages_for_retry(
            [
                *messages_for_api[-8:],
                ChatMessage(role="assistant", content=combined[-16_000:]),
                ChatMessage(
                    role="user",
                    content=(
                        "Continue exactly where the previous answer stopped. "
                        "Do not repeat earlier text. Do not call tools. Finish the answer concisely."
                    ),
                ),
            ],
            max_total_chars=max(4_000, int(max_input_chars * 0.65)),
        )
        latest = await builder._provider_chat(
            messages=builder._ensure_user_role_for_provider(continuation_input),
            tools=None,
            temperature=builder.agent.agent_info.temperature,
            reasoning_effort=builder.agent._reasoning_effort,
            max_tokens=builder._configured_max_output_tokens() or None,
        )
        if getattr(latest, "tool_calls", None):
            raise ModelOutputBudgetError(
                "LLM returned a tool call while continuing truncated prose; "
                "no tool from this response was executed."
            )
        combined = builder._append_without_repeated_boundary(
            combined,
            str(getattr(latest, "content", "") or ""),
        )[:max_chars]
        for key, value in dict(getattr(latest, "usage", None) or {}).items():
            if isinstance(value, (int, float)):
                usage[key] = int(usage.get(key, 0) or 0) + int(value)
        if str(getattr(latest, "finish_reason", "") or "").strip().lower() not in {
            "length",
            "max_tokens",
        }:
            return ChatResponse(
                content=combined,
                tool_calls=None,
                finish_reason=getattr(latest, "finish_reason", None),
                usage=usage or None,
                reasoning_content=getattr(response, "reasoning_content", None),
                reasoning_blocks=getattr(response, "reasoning_blocks", None),
            )

    marker = "\n\n[输出因累计预算达到上限而停止；以上为已保留的部分结果。]"
    return ChatResponse(
        content=combined.rstrip() + marker,
        tool_calls=None,
        finish_reason="partial_output_budget",
        usage=usage or None,
        reasoning_content=getattr(response, "reasoning_content", None),
        reasoning_blocks=getattr(response, "reasoning_blocks", None),
    )


def account_usage(agent: Any, response: ChatResponse) -> None:
    """Count all tokens for this response, including continuations and rejected batches."""
    if response.usage:
        try:
            from ...session.usage import normalize_usage
            from ...types import Usage

            normalized_usage = normalize_usage(response.usage)
            usage = Usage(**normalized_usage)
            agent.total_usage.prompt_tokens += usage.prompt_tokens
            agent.total_usage.completion_tokens += usage.completion_tokens
            agent.total_usage.total_tokens += usage.total_tokens

            billing = ("Go subscription · balance charged $0"
                       if getattr(agent.provider, "name", "") == "opencode-go"
                       else "Codex · ChatGPT plan, no per-request bill" if getattr(agent.provider, "name", "") == "codex-chatgpt"
                       else "Client-managed usage" if getattr(agent.provider, "client_managed", False)
                       else "Local model" if getattr(agent.provider, "provider_id", "").startswith("local-")
                       else f"est. cost: ${agent.total_usage.cost:.4f}")
            print(
                f"\n💰 This turn: {usage} | Total: {agent.total_usage} "
                f"({billing})\n"
            )
        except Exception as exc:  # noqa: BLE001 - usage reporting cannot fail a successful call
            print(f"\n⚠️  Usage tracking error: {exc}\n")


def decode_tool_calls(
    builder: AgentPromptBuilder,
    response: ChatResponse,
    tools: list[ToolDefinition],
) -> tuple[list[dict[str, Any]] | None, list[dict[str, Any]]]:
    """Keep each parse error on its call so a second malformed batch fails before dispatch."""
    if not response.tool_calls:
        return None, []
    tool_calls = []
    malformed_calls: list[dict[str, Any]] = []
    for tc in response.tool_calls:
        func = tc.function if hasattr(tc, "function") else tc.get("function", {})
        args = func.get("arguments", {}) if isinstance(func, dict) else func.arguments
        call_id = tc.id if hasattr(tc, "id") else tc.get("id", "")
        tool_name = func.get("name", "") if isinstance(func, dict) else func.name
        parameters = next((tool.parameters for tool in tools if tool.name == tool_name), None)
        normalized_args, argument_error = builder._normalize_tool_arguments(args, schema=parameters)
        normalized_call = {
            "id": call_id,
            "function": {
                "name": tool_name,
                "arguments": normalized_args,
            },
        }
        if argument_error is not None:
            normalized_call["_tcode_argument_parse_error"] = argument_error
            malformed_calls.append(
                {
                    "call_id": str(call_id or ""),
                    "tool_name": str(tool_name or ""),
                    **argument_error,
                }
            )
        tool_calls.append(normalized_call)
    return tool_calls, malformed_calls


def coalesce_file_reads(calls: list[dict[str, Any]], tools: list[ToolDefinition]) -> list[dict[str, Any]]:
    """Drop adjacent identical built-in reads in a single read-only proposal, before dispatch."""
    owners = {name: [getattr(t, "provider_id", None) for t in tools if t.name == name]
              for name in ("read", "inspect_file")}
    kept = []
    previous = None
    for call in calls:
        fn = call["function"]
        name, args = fn["name"], fn["arguments"]
        # Unknown tools, mixed batches, ambiguous ownership and malformed calls
        # must go through the normal validation and approval path unchanged.
        if (not isinstance(name, str) or owners.get(name) != ["tcode.builtin"]
                or not call.get("id") or "_tcode_argument_parse_error" in call
                or not isinstance(args, dict) or not isinstance(args.get("filePath"), str)
                or not args["filePath"].strip()):
            return calls
        key = (name, json.dumps(args, sort_keys=True))
        if key != previous:
            kept.append(call)
            previous = key
    return kept


def argument_retry_notice(malformed_calls: list[dict[str, Any]]) -> str:
    summaries = [
        {
            "tool_name": item.get("tool_name", ""),
            "code": item.get("code", ""),
            "line": item.get("line", 0),
            "column": item.get("column", 0),
        }
        for item in malformed_calls[:8]
    ]
    return (
        "[TOOL_ARGUMENT_JSON_GUARD] The provider returned malformed tool "
        "arguments, so no tool from that response was executed. Regenerate "
        "the intended tool call once with one complete JSON object per call. "
        "Do not copy a truncated argument fragment. Diagnostics: "
        + json.dumps(summaries, ensure_ascii=False)
    )
