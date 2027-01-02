"""Bind one unambiguous project-memory instruction to the normal tool pipeline."""
from __future__ import annotations

from ...memory.conventions import SaveRequest, save_request
from ...message_context import applied_turn_guidance, is_real_user_message
from ...runtime.async_resume import active_resume
from ...types import ToolState


def requested_save(turn, step) -> SaveRequest | None:
    if turn.iteration != 1 or not is_real_user_message(turn.user):
        return None
    request = save_request(turn.user.content)
    if request is None:
        return None
    from ...context.tool_router import ToolDefinitionRouter
    if ToolDefinitionRouter.forbids_tools(turn.user.content):
        return None
    from ...tools.builtin.goal_checkpoint import goal_checkpoint_active

    agent = turn.engine.agent
    session = getattr(agent, "_existing_session", None)
    meta = getattr(session, "metadata", {}) or {}
    if (turn.goal_id or turn.goal_preparation or turn.text_repair or turn.terminal_summary
            or turn.repair.attempts or turn.preparing_local or turn.tool_count or turn.user.input_images
            or step.browser_route or step.team_request or step.followup_action or step.lookup_active
            or step.image_request or step.desktop_fast or active_resume.get() or goal_checkpoint_active.get()
            or getattr(agent.agent_info, "name", "") != "build" or not agent.agent_info.native
            or meta.get("side_question") or meta.get("scheduled_task_session") or getattr(session, "parent_id", None)
            or getattr(agent, "_plan_mode", False) or getattr(agent, "_output_format", None)
            or getattr(agent, "_subtask_continuation", None) or getattr(agent, "_active_async_completion_receipt", None)
            or getattr(agent, "_selected_workflow_key", lambda: "")()
            or applied_turn_guidance(agent.messages[turn.start:], turn.turn_id)):
        return None
    return request


def bind(turn, step, reply) -> None:
    """Do not rely on a model to transcribe an opaque identifier or pick a revision."""
    from ...server import site_history

    agent = turn.engine.agent
    if (site_history.configured() or turn.max_tools < 1 or reply.partial
            or str(getattr(reply.response, "finish_reason", "") or "").lower()
            not in {"", "stop", "end_turn", "tool_calls", "tool_use", "function_call"}
            or not any(t.name == "memory" and t.provider_id == "tcode.builtin" for t in step.tools)
            or agent._resolve_permission_action("memory") == "deny"):
        reply.calls = None
        reply.content = "本轮无法写入项目记忆，未确认保存。"
        return
    # This is a new host-authored proposal, never a repair or replay of untrusted
    # arguments. It goes through approvals, budget and cancellation like other calls.
    reply.content = ""
    reply.calls = [{
        "id": agent._generate_id(),
        "function": {"name": "memory", "arguments": {
            "action": "write", "scope": "global", "content": step.memory_request.body,
        }},
    }]


def confirmation(request, receipt) -> tuple[str, bool]:
    result = receipt.result
    meta = result.metadata or {}
    if (receipt.call.tool_name == "memory" and receipt.call.state == ToolState.COMPLETED
            and not receipt.call.error and not result.error
            and meta.get("verified") is True and meta.get("scope") == "global"
            and meta.get("id") and meta.get("revision") and meta.get("content") == request.body):
        if meta.get("memory_operation") == "unchanged":
            return f"项目记忆中已有相同记录，已核对原文。{request.body}", True
        action = "已更新" if request.correct else "已记住"
        return f"{action}并核对了项目记忆。{request.body}", True
    if meta.get("memory_conflict"):
        return meta["memory_conflict"], False
    if meta.get("readback_failed"):
        return "已收到写入回执，但没能按原文和版本核实当前记录。请先检查项目记忆，避免重复写入。", False
    return "未能确认项目记忆已按原文保存。请检查写入权限或原记录是否已变化。", False
