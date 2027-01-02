"""Denied calls, parent handoffs, approval and revocation before sandbox routing."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any

from ...runtime.desktop_permissions import ApprovalReview
from ...runtime.tool_pipeline import ToolPipelineStage, advance_tool_pipeline_stage
from ...tools.base import ToolContext
from ...types import ToolCall, ToolResult, ToolState
from ..policy import ToolPolicyDecision
from .admission import NATIVE_SANDBOX_TOOLS

if TYPE_CHECKING:
    from ..tool_executor import AgentToolExecutor


def _mark_denied(
    metadata: dict[str, Any], tool_call: ToolCall, policy: ToolPolicyDecision, *, terminal: bool
) -> None:
    metadata.update(
        {
            "retryable": False,
            # 被拒绝的操作本身不可重试，但 Agent 仍需保留一次推理边界，
            # 用于说明已完成工作、选择允许的替代方案或在最终回答中报告阻塞。
            "terminal_tool_error": terminal,
            "permission_denied": True,
            "denied_tool": str(tool_call.tool_name or ""),
            "policy_source": policy.source,
            "should_end_turn": False,
            "requires_final_summary": True,
            "termination_scope": "agent",
            "execution_environment": {
                "location": "not_executed",
                "label": "Not executed",
                "sandboxed": False,
            },
        }
    )


async def _await_parent(
    executor: AgentToolExecutor, tool_call: ToolCall, context: ToolContext, policy: ToolPolicyDecision
) -> ToolResult:
    # 被拒绝的子 Agent 提问属于可恢复交互边界，不是执行失败；保留
    # Policy 决定，同时把所需输入交还父任务。
    tool_call.state = ToolState.COMPLETED
    tool_call.end_time = executor.agent._current_time()
    metadata = dict(policy.metadata or {})
    metadata.update(
        {
            "awaiting_input": True,
            "waiting_for_user": True,
            "question_permission_denied": True,
            "question_payload": dict(tool_call.arguments or {}),
            "denied_tool": "question",
            "policy_source": policy.source,
            "retryable": True,
            "should_end_turn": True,
            "termination_scope": "agent",
            "execution_environment": {
                "location": "not_executed",
                "label": "Not executed",
                "sandboxed": False,
            },
        }
    )
    question_text = str((tool_call.arguments or {}).get("question") or "").strip()
    return await executor._finalize_and_record(
        tool_call=tool_call,
        result=ToolResult(
            title="Awaiting Parent Input",
            output=(
                "当前子任务需要父会话补充输入，但该 Agent 无权直接询问用户。\n"
                f"- question: {question_text or '未提供具体问题'}\n"
                "- next_action: 由父 Agent 根据已有上下文回答，或通过前端询问用户后恢复任务。"
            ),
            metadata=metadata,
        ),
        context=context,
        source="builtin",
    )


async def deny(
    executor: AgentToolExecutor, tool_call: ToolCall, context: ToolContext, policy: ToolPolicyDecision
) -> ToolResult:
    advance_tool_pipeline_stage(
        ToolPipelineStage.ROUTE_SELECTED,
        route="deny",
        outcome="blocked",
    )
    parent_session_id = str(
        getattr(getattr(executor.agent, "_existing_session", None), "parent_id", "") or ""
    ).strip()
    if str(tool_call.tool_name or "").strip() == "question" and parent_session_id:
        return await _await_parent(executor, tool_call, context, policy)
    tool_call.state = ToolState.ERROR
    tool_call.end_time = executor.agent._current_time()
    tool_call.error = policy.reason
    metadata = dict(policy.metadata or {})
    if metadata.get("goal_action_confirmation_required"):
        notify = (context.extra or {}).get("__goal_authorization_blocked__")
        if callable(notify):
            notify()
    _mark_denied(
        metadata, tool_call, policy, terminal=bool(metadata.get("goal_action_confirmation_required"))
    )
    return await executor._finalize_and_record(
        tool_call=tool_call,
        result=ToolResult(
            title=tool_call.tool_name,
            output="",
            error=policy.reason,
            metadata=metadata,
        ),
        context=context,
        source="sandbox-policy" if policy.source == "sandbox-policy" else "builtin",
    )


async def request(
    executor: AgentToolExecutor, tool_call: ToolCall, context: ToolContext, policy: ToolPolicyDecision
) -> ToolPolicyDecision | ToolResult:
    """A grant must still be current after the user responds."""
    advance_tool_pipeline_stage(
        ToolPipelineStage.APPROVAL_REQUESTED,
        route="ask",
    )
    approved = await executor.agent._ask_tool_permission(tool_call.tool_name, tool_call.arguments)
    advance_tool_pipeline_stage(
        ToolPipelineStage.APPROVAL_RESOLVED,
        route="ask",
        outcome="approved" if approved else "rejected",
    )
    revoked = bool(approved) and executor.agent._resolve_permission_action(tool_call.tool_name) == "deny"
    if not approved or revoked:
        tool_call.state = ToolState.ERROR
        tool_call.end_time = executor.agent._current_time()
        tool_call.error = (
            "等待审批期间工具权限已撤销，未执行本次调用。"
            if revoked
            else approved.refusal_message()
            if isinstance(approved, ApprovalReview)
            else f"Permission rejected for tool: {tool_call.tool_name}"
        )
        metadata = dict(policy.metadata or {})
        _mark_denied(metadata, tool_call, policy, terminal=False)
        return await executor._finalize_and_record(
            tool_call=tool_call,
            result=ToolResult(
                title=tool_call.tool_name,
                output="",
                error=tool_call.error,
                metadata=metadata,
            ),
            context=context,
            source="builtin",
        )

    sandbox = policy.sandbox_decision
    route_sandbox = bool(
        sandbox and sandbox.run_in_sandbox and tool_call.tool_name not in NATIVE_SANDBOX_TOOLS
    )
    policy = replace(policy, action="route_sandbox" if route_sandbox else "allow")
    executor._set_tool_policy_metadata(tool_call, policy)
    return policy
