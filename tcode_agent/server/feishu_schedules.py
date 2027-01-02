"""Route existing scheduler notifications to the owner's bound Feishu DM."""

from __future__ import annotations

import re
import sqlite3
import time
from pathlib import Path

from ..runtime.telemetry import redact_telemetry_text
from ..scheduled_tasks.schedule import ScheduleValidationError
from ..scheduled_tasks.store import get_scheduled_task_store
from .server_discovery import configured as named_site


def _destination(tenant: str, user: str) -> tuple[str, str, str]:
    from . import feishu_api

    if named_site():
        return "", "", "当前站点未提供飞书接入"
    manager = feishu_api._manager
    owner = feishu_api.owner_key(tenant, user)
    # An unreadable binding is not a revoked binding. Let the outbox retry.
    data = manager.get(owner) if manager else {}
    if not data or (data["tenant_id"], data["user_id"]) != (tenant, user):
        return "", "", "请先在「设置 → 飞书接入」连接机器人并完成私聊绑定"
    workspace = data["workspace_id"]
    if not re.fullmatch(r"ou_[A-Za-z0-9_-]+", data.get("sender", "")):
        return "", workspace, "请先在「设置 → 飞书接入」完成私聊绑定"
    service = manager.services.get(owner)
    scope = manager.scope(data)
    if (not data.get("enabled") or not service or service.diagnostic_scope != scope
            or service.config.app_id != data["app_id"] or service.config.bot_id != data["bot_id"]
            or not service.config.direct_messages or set(service.config.users) != {data["sender"]}):
        return "", workspace, "请在「设置 → 飞书接入」启动已绑定的连接"
    return scope, workspace, ""


def _channel_choice(tenant: str, user: str) -> tuple[str, str, str]:
    try:
        return _destination(tenant, user)
    except (sqlite3.Error, ValueError):
        return "", "", "飞书连接暂时不可用，请在「设置 → 飞书接入」检查连接"


def channel_state(tenant: str, user: str) -> dict:
    from .feishu_runtime import stable_id

    scope, workspace, hint = _channel_choice(tenant, user)
    # The UI compares an opaque version. It cannot supply a recipient or a delivery scope.
    return {"workspace_id": workspace, "hint": hint,
            "revision": stable_id("scheduled-choice:" + scope) if scope else ""}


def check_choice(payload: dict, tenant: str, user: str, *, current: bool = False) -> None:
    if payload.get("expected_notify_feishu", current) is not current:
        raise RuntimeError("任务的飞书通知设置已变更，请关闭编辑框并重新打开任务")
    if payload.get("notify_feishu") is True and not current and "feishu_revision" in payload:
        state = channel_state(tenant, user)
        if not state["revision"] or payload["feishu_revision"] != state["revision"]:
            raise RuntimeError("飞书绑定已变更，请核对连接后重新勾选飞书通知")


def workspace_path(tenant: str, user: str, workspace: str, workdir: str | None) -> Path:
    from .state import ServerState
    from .workdirs import resolve_user_workdir_path

    path = resolve_user_workdir_path(ServerState.get_workdir(), workspace, tenant_id=tenant, user_id=user)
    if workdir and Path(workdir).resolve() != path:
        raise ScheduleValidationError("飞书通知任务只能访问绑定的工作区")
    return path


def require_scope(tenant: str, user: str, workspace: str, workdir: str = "") -> str:
    scope, current, hint = _channel_choice(tenant, user)
    if hint:
        raise ScheduleValidationError(hint)
    if not scope or current != workspace:
        raise ScheduleValidationError("该任务的工作区与飞书绑定的工作区不一致")
    workspace_path(tenant, user, workspace, workdir)
    return scope


def revoke_binding(manager, data: dict) -> None:
    if data.get("sender"):
        get_scheduled_task_store().revoke_feishu(data["tenant_id"], data["user_id"], manager.scope(data))


def notification_text(row: dict) -> str:
    # Do not send raw errors, tool traces, instructions or local file paths to IM.
    body = {
        "task_failed": "执行失败，请在 BenchThread 的执行记录中查看原因。",
        "task_uncertain": "本次结果尚未确认，请在 BenchThread 的执行记录中核对。",
        "task_blocked": "任务受阻，请在 BenchThread 的执行记录中查看原因。",
        "task_partial": "任务仅部分完成，请在 BenchThread 的执行记录中核对。",
        "task_interrupted": "执行中断，未自动重跑。请先在 BenchThread 核对本次执行记录。",
    }.get(row["kind"], row["content"])
    reason = {"first": "首次检查", "changed": "检查结果有变化",
              "no_comparison": "无法可靠比较"}.get(row["notification_reason"])
    title = str(row["title"]).strip()
    text = f"{title} · {reason}" if reason else title
    from ..runtime.harness_context import redact_handoff_text
    text = redact_telemetry_text(redact_handoff_text(f"{text}\n\n{body.strip()}"))
    text = re.sub(r"""(?i)(?<![\w-])["']?(?:[\w-]{0,48}(?:token|secret|password|authorization)|api[_-]?key)["']?"""
                  r"""\s*[:=]\s*(?:"[^"\n]*"|'[^'\n]*'|[^\s,;]+)""", "[已隐藏]", text)
    text = re.sub(r'(?i)(?:[a-z]:[\\/]|/(?:Users|home|private|tmp|var)/)[^\s，。；]+', "[本地路径]", text)
    text = re.sub(r'(?i)(?:/bind\s+|sk-)[a-z0-9_-]{8,}', "[已隐藏]", text)
    return text if len(text) <= 1800 else text[:1760].rstrip() + "\n…请在 BenchThread 查看完整结果。"


class ScheduledDelivery:
    """Use the managed service's outbox, without creating a chat session or storing a second result."""

    def __init__(self, service):
        self.service = service

    def _binding(self):
        service = self.service
        if not service.config.direct_messages or len(service.config.users) != 1 or not service.diagnostic_scope:
            return None
        sender, binding = next(iter(service.config.users.items()))
        from .feishu_runtime import receipt_scope
        from . import feishu_api
        owner = feishu_api.owner_key(binding.tenant_id, binding.user_id)
        manager = feishu_api._manager
        if not manager or manager.services.get(owner) is not service:
            return None
        scope, _, _ = _destination(binding.tenant_id, binding.user_id)
        if scope != service.diagnostic_scope or scope != receipt_scope(service.namespace, binding, sender):
            return None
        return sender, binding, scope

    def enqueue(self) -> None:
        bound = self._binding()
        if not bound:
            return
        _, binding, scope = bound
        schedules = get_scheduled_task_store()
        outbox = self.service.store
        for row in schedules.pending_feishu(binding.tenant_id, binding.user_id, binding.workspace_id, scope):
            run_id = row["run_id"]
            key = "scheduled:" + run_id
            existing = outbox.rows("SELECT status FROM outbox WHERE id=? AND conversation=?",
                                   (key, scope))
            if not existing:
                outbox.execute("""INSERT OR IGNORE INTO outbox(id,conversation,target,text,stage,request_id)
                                  VALUES (?,?,'','','scheduled',?)""", (key, scope, run_id))
            elif existing[0]["status"] != "pending":
                # Repair a crash between the outbox commit and the scheduler acknowledgement.
                status = existing[0]["status"]
                schedules.settle_feishu(run_id, scope, status)

    def prepare(self, item: dict) -> dict | None:
        # Re-check the live binding, run and user's opt-in immediately before every attempt.
        bound = self._binding()
        if not bound or bound[2] != item["conversation"]:
            return None
        sender, binding, scope = bound
        rows = get_scheduled_task_store().pending_feishu(
            binding.tenant_id, binding.user_id, binding.workspace_id, scope, item["request_id"])
        if not rows or item["id"] != "scheduled:" + rows[0]["run_id"]:
            return None
        return {"key": self.service.namespace + item["id"], "sender": sender,
                "binding": binding.model_dump_json(), "direct": True,
                "notify_open_id": sender, "text": notification_text(rows[0])}

    async def send(self, item: dict) -> None:
        from .feishu_runtime import TCodeBackend

        service = self.service
        conversation = self.prepare(item)
        if not conversation or not service.allowed(conversation):
            self.finish(item, "cancelled")
            return
        if isinstance(service.backend, TCodeBackend):
            from fastapi import HTTPException
            from .agui_api import _workspace_path
            from .auth import require_current_user

            try:
                user = require_current_user(service.backend.request(conversation))
                _workspace_path(user, service.config.users[conversation["sender"]].workspace_id)
            except (HTTPException, ValueError):
                self.finish(item, "failed")
                return
        # Persist before POST. After an ambiguous timeout or crash, keep retries
        # inside Feishu's UUID deduplication window, even across restarts.
        now = time.time()
        if not item["first_attempt_at"]:
            if not get_scheduled_task_store().begin_feishu_attempt(item["request_id"], item["conversation"]):
                self.finish(item, "cancelled")
                return
            service.store.execute("UPDATE outbox SET first_attempt_at=? WHERE id=?", (now, item["id"]))
        elif not 0 <= now - item["first_attempt_at"] < 50 * 60:
            self.finish(item, "uncertain")
            return
        mid = await service.transport.status_message(conversation, conversation["text"], item["id"])
        self.finish(item, "sent", mid)

    def finish(self, item: dict, status: str, mid: str = "") -> None:
        self.service.store.execute(
            "UPDATE outbox SET status=?,remote_message_id=?,sent_at=?,retry_at=0 WHERE id=?",
            (status, mid, time.time() if mid else 0, item["id"]))
        get_scheduled_task_store().settle_feishu(item["request_id"], item["conversation"], status)
