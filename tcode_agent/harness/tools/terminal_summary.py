"""Prepare a final explanation without scheduling another tool execution."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from ...types import Message, ToolCall, ToolResult
from ..turn.policy import _PUBLIC_QUEUE_RECEIPT

if TYPE_CHECKING:
    from ..engine import AgentHarnessEngine


def goal_checkpoint_chat_delivery(
    engine: AgentHarnessEngine,
    report: Message,
    tool_call: ToolCall,
    result: ToolResult,
    *,
    user_message_id: str,
) -> Message | None:
    checkpoint = (result.metadata or {}).get("goal_checkpoint")
    stage = checkpoint.get("state") if isinstance(checkpoint, dict) else None
    if (
        tool_call.tool_name != "goal_checkpoint"
        or result.error
        or stage not in {"complete", "continue"}
        or not getattr(report, "_goal_checkpoint_prose", False)
        or report.metadata.get("output_budget_partial")
    ):
        return None
    final = Message(
        role="assistant",
        content=report.content,
        id=engine.agent._generate_id(),
        parent_id=user_message_id,
        metadata={
            key: report.metadata.pop(key)
            for key in ("goal_evidence", "goal_evidence_malformed")
            if key in report.metadata
        },
    )
    if stage == "complete":
        final._goal_chat_candidate = True
    else:
        final.metadata["goal_stage_result"] = True
    # Keep the original tool call in history, but deliver its prose once.
    report.content = ""
    return final


def build_terminal_turn_response(engine: AgentHarnessEngine, result: ToolResult) -> str:
    """Public terminal message; diagnostic details stay in tool records."""
    metadata = dict(result.metadata or {})
    if metadata.get("outcome_unknown") and metadata.get("computer_audit"):
        return "电脑控制连接中断，无法确认刚才的操作是否生效。已停止操作，没有自动重试。"
    if metadata.get("computer_feedback_error") and metadata.get("computer_dispatched"):
        if metadata["computer_feedback_error"] == "screen_locked":
            return "已向应用发出操作，回读窗口时屏幕已锁定，无法确认结果。已停止操作，没有重复执行。"
        if metadata["computer_feedback_error"] == "navigation_unverified":
            return (
                "已向应用发出操作，但无法核实当前页或选中的标签。已停止，未发送这张截图，也没有重复点击。"
            )
        if metadata["computer_feedback_error"] == "visual_readout_unavailable":
            return (
                "已向应用发出操作。回读窗口时截图识别失败，无法确认画面中的结果。已停止操作，没有重复执行。"
            )
        return "已向应用发出操作，未能重新读取原窗口，暂时无法确认结果。已停止电脑控制，没有重复操作。"
    if result.error == "screen_locked" and metadata.get("computer_audit"):
        return "屏幕已锁定，这一步未执行。解锁后可重新发起操作。"
    if metadata.get("accepted_async"):
        if metadata.get("identifier_kind") == "local_acceptance_id":
            return _PUBLIC_QUEUE_RECEIPT
        return result.output or "任务已提交，结果出来后会继续处理。"
    if metadata.get("human_review_required"):
        return "这一步需要审核，审核完成后才能继续。"
    if (
        str(metadata.get("status") or "") in {"blocked", "failed", "terminated"}
        or result.error
        or any(
            metadata.get(key)
            for key in (
                "browser_agent_required",
                "tool_call_limit_exceeded",
                "consecutive_tool_failure_limit_exceeded",
                "duplicate_retry_blocked",
            )
        )
    ):
        return engine._build_human_terminal_fallback(result)
    return result.output or "抱歉，处理时遇到了一点问题，暂时没能完成。"


def build_terminal_turn_diagnostic(engine: AgentHarnessEngine, result: ToolResult) -> str:
    metadata = dict(result.metadata or {})
    if bool(metadata.get("accepted_async")):
        return result.output or "任务已异步受理，请使用返回编号后续查询。"

    if bool(metadata.get("browser_agent_required")):
        return "\n".join(
            [
                "当前任务未完成。",
                "阻塞原因: 构建模式不能直接调用 browser，本次浏览器并未执行。",
                "下一步建议: 使用 task 工具并设置 subagent_type=agent-browser，"
                "由专用 Browser Agent 在 Sandbox 中执行。",
            ]
        )

    if bool(metadata.get("tool_call_limit_exceeded")):
        limit = int(metadata.get("tool_call_limit", 0) or 0)
        return "\n".join(
            [
                "当前任务未完成。",
                f"阻塞原因: 本回合已达到工具调用上限（{limit} 次）。",
                "下一步建议: 请检查前述错误后重新规划，避免继续试错。",
            ]
        )

    if bool(metadata.get("consecutive_tool_failure_limit_exceeded")):
        count = int(metadata.get("consecutive_tool_failures", 0) or 0)
        if tool_name := str(metadata.get("failed_task_tool_name") or ""):
            return (
                f"抱歉，当前平台暂时无法完成这项任务。{tool_name} 已失败 {count} 次，"
                "为避免反复报错，系统已停止自动尝试。请稍后重试；"
                "如果问题持续存在，请联系管理员并提供本次任务记录。"
            )
        lines = [
            "当前任务未完成。",
            f"阻塞原因: 已连续发生 {count} 次工具调用失败，系统已停止继续试错。",
        ]
        if str(result.error or "").strip():
            lines.append(f"最后错误: {str(result.error or '').strip()[:1200]}")
        lines.append("下一步建议: 请调整方案、改用合适的子代理，或修复环境配置后重试。")
        return "\n".join(lines)

    review = metadata.get("retry_review")
    if bool(metadata.get("duplicate_retry_blocked")):
        summary = str(review.get("summary", "") or "").strip() if isinstance(review, dict) else ""
        next_step = (
            str(review.get("recommended_next_step", "") or "").strip() if isinstance(review, dict) else ""
        )
        lines = ["当前任务未完成。"]
        if summary:
            lines.append(f"阻塞原因: {summary}")
        elif str(result.error or "").strip():
            lines.append(f"阻塞原因: {str(result.error or '').strip()[:1200]}")
        if next_step:
            lines.append(f"下一步建议: {next_step}")
        else:
            lines.append("下一步建议: 停止原样重试，改为重新规划或明确报告当前阻塞。")
        return "\n".join(lines)

    if bool(metadata.get("human_review_required")):
        lines = ["当前任务未完成。", "原因: 当前操作需要人工审核后才能继续。"]
        if str(result.output or "").strip():
            lines.append(f"详情: {str(result.output or '').strip()[:1200]}")
        return "\n".join(lines)

    if str(result.error or "").strip():
        lines = ["当前任务未完成。"]
        lines.append(f"阻塞原因: {str(result.error or '').strip()[:1200]}")
        if (
            str(result.output or "").strip()
            and str(result.output or "").strip() != str(result.error or "").strip()
        ):
            lines.append(f"详情: {str(result.output or '').strip()[:1200]}")
        return "\n".join(lines)

    return result.output or "任务已异步受理，请使用返回编号后续查询。"


def queue_terminal_summary_request(
    engine: AgentHarnessEngine,
    result: ToolResult,
    *,
    parent_id: str,
    try_alternative: bool = False,
) -> Message:
    """Ask the main model for one final, tool-free user-facing summary."""

    goal_stop = (result.metadata or {}).get("goal_tool_recovery_boundary")
    diagnostic = engine._build_terminal_turn_diagnostic(result)
    guidance = (
        "这是目标模式的部分汇报：从本轮成功读取的记录中说明已查到的线索并附可核验来源，"
        "区分已读证据、未核对的题录和仍缺的原文。不要把工具故障说成需要用户补充信息。"
        if goal_stop
        else "保留已完成的工作，说明哪一步受阻和还缺什么。不要把技术故障说成用户未提供需求。"
        if (result.metadata or {}).get("goal_method_recovery_boundary")
        else "遇到技术故障只需简短致歉并说明暂未完成；具体诊断仅供开发者使用。"
    )
    message = Message(
        role="user",
        content=(
            "[INTERNAL TERMINAL SUMMARY REQUEST]\n"
            "工具执行已经停止，本回合不得再调用任何工具。请结合原始用户请求、"
            "已经完成的步骤和下面的内部诊断，直接给用户一段自然、简洁、可操作的"
            "最终回复。说明实际完成了什么、什么没有完成、错误造成的影响，以及一个"
            "最合适的下一步。不要照抄内部诊断，不要使用“当前任务未完成 / 阻塞原因 / "
            "最后错误 / 下一步建议”这套运行时模板，也不要声称未发生的成功。\n\n"
            "不要展示工具名、错误次数、参数、Schema、英文异常或内部路径。"
            f"{guidance}\n\n"
            "如果已有已验收的阶段产物，仍须交付其中能回答用户的有效结果，"
            "明确缺失部分；不要只返回错误或计划。未验收的推断不能当作已完成结果。\n"
            "可用的部分结果："
            + json.dumps((result.metadata or {}).get("partial_result") or {}, ensure_ascii=False)[:14000]
            + "\n\n"
            f"内部诊断：\n{diagnostic[:2400]}"
        )
        if not try_alternative
        else (
            "当前方法没有提供推进任务所需的结果。根据前面的实际回执，判断是对象没找到、"
            "工具能力不适用，还是输入不完整。只从当前提供的工具中选一个相关的只读方法，"
            "核对同一任务所需的对象或信息，不重复失败调用，不扩大权限。找到了新线索就用它推进原目标；"
            "没有合适方法就说明已完成什么、还缺什么，不把技术受阻当成用户需要决定的选项。"
        ),
        id=engine.agent._generate_id(),
        parent_id=parent_id,
        metadata={
            "internal": True,
            "purpose": "goal_evidence_replan" if try_alternative else "terminal_summary",
        },
    )
    setattr(message, "_internal", True)
    setattr(message, "_hide_from_frontend", True)
    engine.agent.messages.append(message)
    return message


def build_human_terminal_fallback(result: ToolResult) -> str:
    """Do not leak internal exceptions through the deterministic fallback."""
    if (result.metadata or {}).get("gui_refused_rounds"):
        return "连续三轮界面操作均在执行前被拒绝。已停止重复尝试并保留之前的进度，未确认任务完成。"
    if (result.metadata or {}).get("goal_tool_recovery_boundary"):
        return "证据读取连续失败，已停止本轮自动尝试。已有检索记录保留；关键来源尚未核实，目标未完成。"
    if (result.metadata or {}).get("goal_method_recovery_boundary"):
        return "当前步骤未能推进，在现有权限和预算内没有可继续尝试的方法。已有工作已保留，目标未完成。"
    partial = (result.metadata or {}).get("partial_result") or {}
    completed = partial.get("completed_stages") or []
    if completed:
        progress = "、".join(str(stage.get("label") or "已完成步骤") for stage in completed)
        return (
            f"已完成：{progress}。已有结果已保留。\n\n抱歉，后续处理遇到了一点问题，剩余结果暂时未能生成。"
        )
    return "抱歉，处理时遇到了一点问题，暂时没能完成。你可以稍后再试。"


async def finalize_terminal_summary_fallback(
    engine: AgentHarnessEngine,
    *,
    result: ToolResult,
    user_message: str,
    turn_start_index: int,
    turn_id: str,
    user_message_id: str,
    parent_id: str,
    contract: Any,
    synthesis_error: BaseException | None = None,
) -> Message:
    content = engine._append_downloaded_pdf_paths(
        engine._build_human_terminal_fallback(result),
        turn_start_index=turn_start_index,
        contract=contract,
    )
    final_msg = Message(
        role="assistant",
        content=content,
        id=engine.agent._generate_id(),
        parent_id=parent_id,
    )
    engine.agent.messages.append(final_msg)
    engine.agent._last_outcome_status = "blocked"
    engine.agent._last_outcome_validation = {
        "verdict": "blocked",
        "failed_criteria": ["tool execution stopped before completion"],
        "warnings": ([str(synthesis_error)[:1000]] if synthesis_error is not None else []),
        "validator": "terminal_summary_fallback",
    }
    return await engine._finalize_turn(
        user_message=user_message,
        final_message=final_msg,
        turn_messages=engine.agent.messages[turn_start_index:],
        turn_id=turn_id,
        user_message_id=user_message_id,
        completion_state="blocked",
    )
