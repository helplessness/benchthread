"""Construct an assistant row and publish its usage and pending tool checkpoint."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ...presentation.action_commentary import action_update
from ...types import Message, Usage

if TYPE_CHECKING:
    from ..engine import AgentHarnessEngine


def _goal_evidence(
    engine: AgentHarnessEngine,
    response_content: str,
    turn_start_index: int | None,
    goal_chat: bool,
) -> tuple[str, dict[str, Any]]:
    from ...tools.builtin.goal_checkpoint import goal_checkpoint_active

    goal_metadata = {}
    if goal_chat or goal_checkpoint_active.get():
        from ...runtime.goal_evidence import is_observed_record, split_goal_evidence

        ids = set()
        if turn_start_index is not None and '"call_id"' in (response_content or ""):
            ids = {
                c.call_id
                for m in engine.agent.messages[turn_start_index:]
                if m.role == "tool"
                for c in m.tool_calls or []
                if c.call_id and is_observed_record(c)
            }
            ids.update(getattr(engine.agent, "_goal_async_result_ids", ()) or ())
        response_content, bindings, malformed = split_goal_evidence(
            response_content or "", observed_ids=ids
        )
        if bindings or malformed:
            goal_metadata = {
                "goal_evidence": bindings,
                "goal_evidence_malformed": malformed,
            }
    return response_content, goal_metadata


def _handoff_notice(messages: list[Message]) -> str:
    from ...message_context import pending_guidance_handoff

    # Steering takes priority over a generic activity update.
    response_content = ""
    handoffs = pending_guidance_handoff(messages)
    if handoffs:
        handoff = handoffs[-1].metadata["guidance_handoff"]
        outcome = handoff["previous_tool"].get("outcome")
        previous = {
            "stop_confirmed": "刚才的步骤已停止；已经发生的变更不会自动撤回。",
            "stop_unconfirmed": "我尝试停止了刚才的步骤，但还没确认它是否完全停下。",
            "background_continues": "我不再等待刚才的步骤，但它仍可能在后台运行。",
            "returned": "刚才的步骤已经返回，我会按你的新要求判断它的结果还能不能用。",
        }.get(outcome, "")
        skipped = (
            "旧计划里尚未开始的步骤先不跑。" if handoff["skipped_tool_count"] else ""
        )
        response_content = f"收到你的修改。{previous}{skipped}"
    return response_content


async def record(
    engine: AgentHarnessEngine,
    *,
    response_content: str,
    tool_calls: Any,
    model_response: Any,
    stream_message_id: str,
    streamed: bool,
    turn_id: str,
    user_message_id: str,
    iteration: int,
    goal_chat: bool = False,
    host_tool_dispatch: bool = False,
    image_answer: bool = False,
    turn_start_index: int | None = None,
) -> Message:
    """Project model output, advance usage counters and persist the message."""
    response_content, goal_metadata = _goal_evidence(
        engine, response_content, turn_start_index, goal_chat
    )
    has_prose = bool(str(response_content or "").strip())
    note_only = bool(getattr(model_response, "commentary_only", False))
    action_metadata = {}
    parsed_tool_calls = []
    if tool_calls:
        parsed_tool_calls = [engine.agent._parse_tool_call(tc) for tc in tool_calls]
        if not has_prose:
            response_content = _handoff_notice(engine.agent.messages)
    # A goal checkpoint can carry a verbatim deliverable, not a caption.
    checkpoint = bool(goal_chat and has_prose and parsed_tool_calls
                      and all(call.tool_name == "goal_checkpoint" for call in parsed_tool_calls))
    if (parsed_tool_calls or note_only) and not checkpoint and not getattr(engine, "approved_context", False):
        response_content, action_metadata = action_update(
            engine.agent.messages[turn_start_index or 0:], parsed_tool_calls,
            prose=getattr(model_response, "native_commentary", "") or response_content or "",
            structured=getattr(model_response, "action_commentary", ""),
        )
    is_commentary = bool(note_only or (parsed_tool_calls and response_content))
    if is_commentary or streamed:
        await engine._emit_model_output_event(
            status="completed",
            iteration=iteration,
            message_id=stream_message_id,
            content=response_content,
            presentation="commentary" if is_commentary or parsed_tool_calls else "image_answer" if image_answer else "final",
        )

    # 统一入口允许最小合同测试桩省略 Usage；真实 Agent 仍使用累计值。
    total_usage = getattr(engine.agent, "total_usage", None) or Usage()
    turn_usage = Usage(
        prompt_tokens=total_usage.prompt_tokens
        - getattr(engine.agent, "_prev_prompt_tokens", 0),
        completion_tokens=total_usage.completion_tokens
        - getattr(engine.agent, "_prev_completion_tokens", 0),
        total_tokens=total_usage.total_tokens
        - getattr(engine.agent, "_prev_total_tokens", 0),
    )

    assistant_msg = Message(
        role="assistant",
        content=response_content,
        tool_calls=parsed_tool_calls,
        id=stream_message_id,
        parent_id=user_message_id,
        usage=turn_usage if turn_usage.total_tokens > 0 else None,
        presentation="commentary" if is_commentary else "image_answer" if image_answer else None,
        metadata={
            **goal_metadata,
            **action_metadata,
            **({"commentary_only": True} if note_only else {}),
            **({"memory_check": model_response.memory_check}
               if isinstance(getattr(model_response, "memory_check", None), dict) else {}),
            **(
                {"host_tool_dispatch": True}
                if host_tool_dispatch and parsed_tool_calls
                else {}
            ),
            "stream_epoch": int(
                getattr(engine.agent, "_guidance_stream_epoch", 0) or 0
            ),
            **(
                {"reasoning_content": model_response.reasoning_content}
                if getattr(model_response, "reasoning_content", None) is not None
                else {}
            ),
            **(
                {"reasoning_blocks": model_response.reasoning_blocks}
                if getattr(model_response, "reasoning_blocks", None)
                else {}
            ),
        },
    )

    # Stage the candidate only on the exact, unmodified answer. It stays off
    # the transcript until the server checks the final reply and chat scope.
    hint = getattr(model_response, "composer_suggestion", None)
    if hint and not parsed_tool_calls and has_prose and response_content == getattr(model_response, "composer_source", None):
        assistant_msg._composer_suggestion = (response_content, hint)

    engine.agent._prev_prompt_tokens = total_usage.prompt_tokens
    engine.agent._prev_completion_tokens = total_usage.completion_tokens
    engine.agent._prev_total_tokens = total_usage.total_tokens

    engine.agent.messages.append(assistant_msg)
    if checkpoint:
        assistant_msg._goal_checkpoint_prose = True
    await engine._persist_turn_state(
        turn_id=turn_id,
        state="assistant_ready" if tool_calls or note_only else "finalizing",
        user_message_id=user_message_id,
        assistant_message_id=assistant_msg.id,
        iteration=iteration,
        pending_tool_calls=assistant_msg.tool_calls if tool_calls else None,
    )
    return assistant_msg
