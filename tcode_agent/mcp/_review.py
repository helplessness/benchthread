"""Human review queue helpers for MCP tool calls."""

from __future__ import annotations

import os
import uuid
from pathlib import Path
from typing import Any, Optional

import aiohttp

from ..tools.base import ToolContext
from ._utils import (
    _build_review_session_data,
    _build_review_workspace_hint,
    _context_control_workdir,
    _extract_preview_ports,
)


def _record_human_review_runtime(
    *,
    issue_id: str,
    identifier: str,
    status: str,
    server_name: str,
    tool_name: str,
    args: dict,
    context: Optional[ToolContext],
    review_check: dict,
    tracker: str,
) -> None:
    try:
        from ..runtime.task_runtime import (
            TaskRuntimeStore,
            task_runtime_id_for_human_review,
        )

        TaskRuntimeStore.record_event(
            runtime_id=task_runtime_id_for_human_review(identifier),
            runtime_kind="human_review",
            status="waiting_review",
            phase=status or "pending_review",
            source="human_review",
            session_id=str(getattr(context, "session_id", "") or "").strip(),
            title=f"{server_name}.{tool_name}",
            external_id=identifier,
            tool_name=tool_name,
            metadata={
                "id": issue_id,
                "identifier": identifier,
                "tracker": tracker,
                "server_name": server_name,
                "tool_name": tool_name,
                "args": args,
                "reason": review_check.get("reason", ""),
                "trigger": review_check.get("trigger", ""),
                "check_type": review_check.get("check_type", ""),
                "supports_resume": True,
                "interrupt_behavior": "human_review",
            },
            workdir=_context_control_workdir(context) or None,
        )
    except Exception:
        pass


def _store_review_mirror(
    *,
    issue_id: str,
    identifier: str,
    status: str,
    server_name: str,
    tool_name: str,
    args: dict,
    context: Optional[ToolContext],
    review_check: dict,
    payload: dict[str, Any],
) -> None:
    from ..runtime.shared_tracker import SharedTracker

    stored = SharedTracker.upsert_review(
        {
            "id": issue_id,
            "identifier": identifier,
            "status": status or "pending_review",
            "tool_server": server_name,
            "tool_name": tool_name,
            "tool_args": args,
            "reason": review_check.get("reason", "需要人工确认"),
            "review_data": payload.get("review_data", {}),
        },
        _context_control_workdir(context),
    )
    if (stored.get("id"), stored.get("identifier"), stored.get("status")) != (issue_id, identifier, status):
        raise ValueError("无有效的本地审核回执")


async def enqueue_human_review_issue(
    *,
    server_name: str,
    tool_name: str,
    args: dict,
    context: Optional[ToolContext],
    review_check: dict,
    description: str = "",
    input_schema: Optional[dict] = None,
    review_data_extra: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """将需要人工 review 的任务加入队列。"""
    from ..workspace.input_resources import input_file_contract
    contract = input_file_contract(context, server_name, tool_name)
    if contract is not None:
        review_data_extra = {**(review_data_extra or {}), "input_file_contract": contract}
    nonce = uuid.uuid4().hex
    issue_id, identifier = f"review-{nonce}", f"REVIEW-{nonce}"
    api_base = (os.environ.get("TCODE_HUMAN_REVIEW_API_BASE")
                or os.environ.get("SYMPHONY_API_BASE") or os.environ.get("TCODE_WEB_SELF_BASE")
                or "http://127.0.0.1:7890").rstrip("/")
    review_data = await _build_review_session_data(context)
    if context is not None:
        from ..runtime.async_resume import capture_task_context
        review_data["task_context"] = await capture_task_context(context)
    workspace = _build_review_workspace_hint(context=context, target_server=server_name,
        target_tool=tool_name, preview_ports=_extract_preview_ports(args), input_snapshot=args)
    workspace["issue_identifier"] = identifier
    payload = {
        "issue_id": issue_id, "issue_identifier": identifier,
        "tool_server": server_name, "tool_name": tool_name, "tool_args": args,
        "reason": review_check.get("reason", "需要人工确认"),
        "review_data": {"trigger": review_check.get("trigger", "unknown"), **review_data,
                        **(review_data_extra or {}), "workspace": workspace},
    }

    # Internal submissions use the same ownership checks as the HTTP handler.
    # A desktop always owns its queue. Goal approvals can be mandatory even
    # with no optional review rules or HTTP endpoint configured.
    local_desktop = os.environ.get("TCODE_DESKTOP_MANAGED") == "1"
    remote_accepted = False
    local_web = not local_desktop and api_base == os.environ.get("TCODE_WEB_SELF_BASE")
    if local_desktop or local_web:
        from ..server.human_review_api import _submit_scoped_review
        from ..server.schemas import HumanReviewSubmitRequest
        from ..server.workdirs import workspace_context_from_managed_path
        extra = (context.extra or {}) if context else {}
        owner = workspace_context_from_managed_path(os.environ["TCODE_WORKDIR"], _context_control_workdir(context))
        if not context or not owner or payload["review_data"].get("session_id") != context.session_id or any(
            (local_web or extra.get(k)) and extra.get(k) != getattr(owner, k) for k in ("tenant_id", "user_id", "workspace_id")
        ):
            raise RuntimeError("无法确认本机审核的会话归属，未入队")
        goal_request = callable(extra.get("__goal_checkpoint__")) and review_check.get("trigger") in {
            "goal_tool_execution", "goal_computation_request",
        }
        await _submit_scoped_review(HumanReviewSubmitRequest(**payload), owner, internal_goal=goal_request)
        _record_human_review_runtime(issue_id=issue_id, identifier=identifier, status="pending_review",
            server_name=server_name, tool_name=tool_name, args=args, context=context, review_check=review_check, tracker="human_review")
        return {"id": issue_id, "identifier": identifier, "status": "pending_review", "tracker": "human_review",
                "review_reason": review_check.get("reason", ""), "review_trigger": review_check.get("trigger", "")}
    try:
        async with aiohttp.ClientSession() as client:
            async with client.post(f"{api_base}/api/human-review/submit", json=payload,
                                   timeout=aiohttp.ClientTimeout(total=10), allow_redirects=False) as resp:
                if resp.status >= 500:
                    raise RuntimeError(f"审核服务异常（HTTP {resp.status}），入队状态待核对；不会重复提交")
                if not 200 <= resp.status < 300:
                    raise RuntimeError(f"审核服务未接受此申请（HTTP {resp.status}），未转入本地队列")
                result = await resp.json()
                if not isinstance(result, dict) or (result.get("id"), result.get("identifier"), result.get("status")) != (
                    issue_id, identifier, "pending_review"
                ):
                    raise RuntimeError("无法核对审核服务回执，请检查审核队列；不会重复提交")
                remote_accepted = True
    except aiohttp.ClientConnectorError as exc:
        if isinstance(exc, aiohttp.ClientSSLError):
            raise RuntimeError("审核服务 TLS 校验失败，未转入本地队列") from exc
        # No connection was established, so no request could be accepted.
    except (TimeoutError, aiohttp.ClientError, ValueError) as exc:
        raise RuntimeError("未能核对审核回执，请检查审核队列；不会重复提交") from exc

    tracker = "human_review" if remote_accepted else "sqlite"
    mirrored = False
    try:
        extra = (context.extra or {}) if context else {}
        if not context or not context.session_id or not (getattr(context, "workdir", "") or extra.get("workdir")
                or extra.get("control_workdir") or (extra.get("agent_workspace") or {}).get("control_workdir")):
            raise ValueError("缺少本地审核会话或工作区")
        root = Path(_context_control_workdir(context))
        if not root.is_absolute() or not root.is_dir():
            raise ValueError("本地审核工作区不可用")
        if any(extra.get(key) for key in ("tenant_id", "user_id", "workspace_id")):
            from ..session.manager import SessionManager
            from ..server.workdirs import same_resolved_path
            owner = {key: extra[key] for key in ("tenant_id", "user_id", "workspace_id") if extra.get(key)}
            persisted = await SessionManager.get(context.session_id, **owner)
            if not persisted or not same_resolved_path(persisted.workdir, str(root)):
                raise ValueError("本地审核会话与工作区不匹配")
        _store_review_mirror(issue_id=issue_id, identifier=identifier, status="pending_review",
            server_name=server_name, tool_name=tool_name, args=args, context=context, review_check=review_check, payload=payload)
        mirrored = True
    except Exception as exc:
        if not remote_accepted:
            raise RuntimeError("本地审核未能入队，操作未执行") from exc
    if mirrored and payload["review_data"].get("proxy_source") in ("goal_tool_execution", "job_protocol_submit"):
        from ..server.goal_decision import sync_review
        await sync_review({"id": issue_id, "review_data": payload["review_data"]}, str(root))
    _record_human_review_runtime(issue_id=issue_id, identifier=identifier, status="pending_review",
        server_name=server_name, tool_name=tool_name, args=args, context=context, review_check=review_check, tracker=tracker)
    return {"id": issue_id, "identifier": identifier, "status": "pending_review", "tracker": tracker,
            **({"mirror_tracker": "sqlite"} if remote_accepted and mirrored else {}),
            "review_reason": review_check.get("reason", ""), "review_trigger": review_check.get("trigger", "")}


async def _enqueue_human_review_issue(
    self, args: dict, context: Optional[ToolContext], review_check: dict
) -> dict[str, Any]:
    return await enqueue_human_review_issue(
        server_name=self.server_name,
        tool_name=self._tool_name,
        args=args,
        context=context,
        review_check=review_check,
    )
