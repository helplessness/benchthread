"""One public turn contract for the terminal, JSON consumers and ACP."""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from contextlib import aclosing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

EXIT_CODES = {
    "completed": 0, "failed": 1, "invalid_request": 2, "awaiting_input": 3,
    "permission_denied": 4, "partial": 5, "blocked": 5, "conflict": 6, "cancelled": 130,
}


class CLIError(Exception):
    """Expected input, admission or configuration error, safe to display."""

    def __init__(self, code: str, message: str, status: str = "invalid_request"):
        super().__init__(message)
        self.code = code
        self.status = status


def validate_id(value: str, name: str = "sessionId") -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,179}", value):
        raise CLIError("invalid_id", f"{name} 需要 1 到 180 个字母、数字、下划线、连字符或点，不能以点开头。")
    return value


def owner() -> dict[str, str]:
    from .session.manager import _default_tenant_id, _default_user_id, _default_workspace_id

    return dict(tenant_id=_default_tenant_id(), user_id=_default_user_id(),
                workspace_id=_default_workspace_id())


def same_workdir(session: Any, workdir: str) -> bool:
    return bool(session.workdir) and Path(session.workdir).resolve() == Path(workdir).resolve()


async def sessions(workdir: str, *, cli_only: bool = False) -> list[Any]:
    from .session.manager import SessionManager

    rows = await SessionManager.list(include_archived=False, **owner())
    return sorted(
        [s for s in rows if not s.parent_id and same_workdir(s, workdir)
         and (not cli_only or (s.metadata or {}).get("cli_chat"))],
        key=lambda s: s.last_active_at, reverse=True,
    )


async def find_session(workdir: str, sid: str, *, required: bool, cli_only: bool = False) -> Any:
    from .session.manager import SessionManager, SessionOwnerConflict

    validate_id(sid)
    try:
        session = await SessionManager.get(sid, reject_foreign=True, **owner())
    except SessionOwnerConflict:
        raise CLIError("session_not_found", "会话不存在或无权访问。") from None
    if session is None:
        if required:
            raise CLIError("session_not_found", f"会话不存在: {sid}")
        return None
    if (not same_workdir(session, workdir) or session.parent_id
            or SessionManager.is_archived_session(session)
            or (cli_only and not (session.metadata or {}).get("cli_chat"))):
        raise CLIError("session_not_found", "会话不存在或无权访问。")
    return session


def session_info(session: Any) -> dict[str, Any]:
    return {"session_id": session.id, "title": session.title, "agent": session.agent_name,
            "status": session.status, "updated_at": session.last_active_at}


def transcript(session: Any) -> list[dict[str, str]]:
    """Project conversation and tool states, never hidden prompts, arguments or raw tool outputs."""
    from .message_context import is_real_user_message
    from .session.manager import SessionManager
    from .session.transcript import without_legacy_native_agui_user_echoes

    messages = without_legacy_native_agui_user_echoes(
        SessionManager.visible_messages(session), session_metadata=session.metadata,
    )
    history: list[dict[str, str]] = []
    for msg in messages:
        if (msg.role not in {"user", "assistant", "tool"} or not public_message(msg)
                or (msg.role == "user" and not is_real_user_message(msg))):
            continue
        if msg.role != "tool" and msg.content:
            history.append({"role": msg.role, "content": str(msg.content)})
        for call in msg.tool_calls or []:
            if call.call_id:
                history.append({
                    "role": "tool", "tool_call_id": call.call_id, "tool": call.tool_name,
                    "status": "pending" if msg.role != "tool" else
                    "completed" if call.state.value == "completed" and not call.error else "failed",
                })
    return history


def public_message(msg: Any) -> bool:
    from .session.manager import SessionManager

    meta = getattr(msg, "metadata", None) or {}
    return not (SessionManager._is_compaction_context_message(msg)
                or getattr(msg, "_internal", False) or getattr(msg, "_hide_from_frontend", False)
                or meta.get("internal") or meta.get("superseded_by_guidance") or meta.get("hidden")
                or meta.get("visibility") in {"internal", "private"}
                or str(msg.content or "").lstrip().startswith(("[OUTCOME VALIDATION REPAIR]",
                                                               "[OUTCOME REVISION CONFIRMATION]")))


def public_question(payload: dict[str, Any]) -> dict[str, Any]:
    """Expose the answer form without the agent's context, defaults or internal metadata."""
    from .runtime.telemetry import redact_telemetry_value

    def fields(item):
        result = {key: item[key] for key in (
            "id", "type", "header", "question", "allow_custom", "required", "timeout_seconds",
            "recommendation", "recommended_option",
        ) if isinstance(item.get(key), (str, int, bool))}
        if isinstance(item.get("options"), list):
            result["options"] = [str(option) for option in item["options"]]
        return result

    result = fields(payload)
    if isinstance(payload.get("questions"), list):
        result["questions"] = [fields(item) for item in payload["questions"] if isinstance(item, dict)]
    if not result.get("question") and not result.get("questions"):
        result["question"] = str(payload.get("display") or "请补充信息")
    return redact_telemetry_value(result)


def question_text(payload: dict[str, Any]) -> str:
    parts = [str(payload.get("question") or payload.get("display") or "请补充信息")]
    parts.extend(f"{i}. {option}" for i, option in enumerate(payload.get("options") or [], 1))
    parts.extend(question_text(q) for q in payload.get("questions") or [] if isinstance(q, dict))
    return "\n".join(parts)


@dataclass
class Turn:
    session_id: str
    run_id: str
    emit: Callable[[dict[str, Any]], None] | None = None
    content: str = ""
    question: dict[str, Any] | None = None
    denied: bool = False
    tools: dict[str, str] = field(default_factory=dict)
    _streamed: set[str] = field(default_factory=set)

    def event(self, name: str, **fields: Any) -> None:
        if self.emit:
            self.emit(dict(type=name, session_id=self.session_id, run_id=self.run_id, **fields))

    def finish(self, status: str = "completed", *, code: str = "", error: str = "",
               **extra: Any) -> dict[str, Any]:
        if status not in {"failed", "cancelled", "invalid_request", "conflict"}:
            if self.question is not None:
                status = "awaiting_input"
            elif self.denied:
                status = "permission_denied"
        result = dict(type="result", session_id=self.session_id, run_id=self.run_id,
                      status=status, exit_code=EXIT_CODES[status], content=self.content)
        result.update(extra)
        if code or error:
            result.update(code=code, error=error)
        if self.question is not None:
            result["question"] = self.question
        if self.denied:
            result["permission_denied"] = True
        return result

    def fail(self, exc: CLIError) -> dict[str, Any]:
        return self.finish(exc.status, code=exc.code, error=str(exc))

    async def ask(self, handler: Any, payload: dict[str, Any]) -> str:
        payload = public_question(payload)
        self.event("question.requested", question=payload)
        answer = await handler(payload) if handler else ""
        if not answer and payload.get("required", True):
            self.question = payload
        return answer

    async def permit(self, handler: Any, name: str, arguments: dict[str, Any]) -> bool:
        from .runtime.telemetry import redact_telemetry_value

        call_id = next((key for key, value in self.tools.items() if value == name), "")
        self.event("permission.requested", tool_call_id=call_id, tool=name)
        approved = (handler is not None
                    and await handler.permission(name, redact_telemetry_value(arguments)) is True)
        self.denied |= not approved
        self.event("permission.resolved", tool_call_id=call_id, tool=name, allowed=approved)
        return approved

    async def model_event(self, data: dict[str, Any]) -> None:
        if (data.get("kind") == "model_output" and data.get("visibility") == "public_summary"
                and data.get("status") == "streaming" and data.get("delta")):
            mid = str(data.get("message_id") or "")
            self._streamed.add(mid)
            self.event("message.delta", message_id=mid, delta=data["delta"])

    def on_message(self, message: Any) -> None:
        if message.role == "assistant":
            self.content = str(message.content or "")
            if self.content and message.id not in self._streamed:
                self.event("message.delta", message_id=message.id, delta=self.content)
            self._streamed.add(message.id)
        for tool in message.tool_calls or []:
            if not tool.call_id:
                continue
            if tool.call_id not in self.tools:
                self.tools[tool.call_id] = tool.tool_name
                self.event("tool.started", tool_call_id=tool.call_id, tool=tool.tool_name)
            if message.role == "tool":
                meta = tool.metadata or {}
                self.denied |= bool(meta.get("permission_denied") or meta.get("permission_rejected"))
                if meta.get("awaiting_input") or meta.get("waiting_for_user"):
                    payload = meta.get("question_payload")
                    self.question = self.question or public_question(payload if isinstance(payload, dict) else {})
                status = "completed" if not tool.error and tool.state.value == "completed" else "failed"
                self.event("tool.result", tool_call_id=tool.call_id, tool=tool.tool_name, status=status)
                self.tools.pop(tool.call_id, None)

    async def run(self, agent: Any, prompt: str, handler: Any) -> dict[str, Any]:
        from .harness.turn_driver import TurnDriver
        from .providers.base import ModelOutputBudgetError, ProviderRequestError

        session = getattr(agent, "_existing_session", None)
        previous = (getattr(session, "metadata", None) or {}).get("last_turn")
        agent.set_question_handler(lambda data: self.ask(handler, data))
        agent.set_permission_handler(lambda name, args: self.permit(handler, name, args))
        agent.set_agent_event_emitter(self.model_event if self.emit else None)
        agent._frontend_stream = self.emit is not None
        self.event("run.started")
        last = None
        try:
            async with aclosing(agent.run_stream(prompt)) as stream:
                async for message in stream:
                    if not public_message(message):
                        continue
                    self.on_message(message)
                    if message.role == "assistant":
                        last = message
        except asyncio.CancelledError as exc:
            agent.stop()
            if isinstance(exc.__cause__, Exception):
                raise exc.__cause__
            return self.finish("cancelled")
        except Exception as exc:
            # Some providers use generic SDK exceptions. Treat those as
            # normal failures only if this turn already recorded its failure.
            import sqlite3

            from .maintenance.paths import Blocked
            from .session.events import SessionEventIntegrityError

            current = (getattr(session, "metadata", None) or {}).get("last_turn")
            journal_failed = isinstance(current, dict) and current != previous and current.get("state") == "failed"
            if isinstance(exc, (Blocked, sqlite3.Error, SessionEventIntegrityError)):
                raise
            if isinstance(exc, OSError) and not isinstance(exc, (ConnectionError, TimeoutError)):
                raise
            if not journal_failed and not isinstance(
                exc, (ValueError, ConnectionError, TimeoutError, ModelOutputBudgetError, ProviderRequestError)
            ):
                raise
            return self.finish("failed", code="agent_error", error=f"Agent 运行失败 ({type(exc).__name__})")
        if last is None or not public_message(last):
            self.content = ""
            if not (self.question or self.denied):
                return self.finish("failed", code="empty_response", error="Agent 未返回回复。")
            return self.finish()
        status = (last.metadata.get("outcome_status") if last and last.metadata else None
                  ) or getattr(agent, "_last_outcome_status", "")
        if last and (last.error or status == "failed"):
            return self.finish("failed", code="agent_error", error="Agent 未能完成请求。")
        if status == "interrupted":
            status = "partial"
        status = status if status in {"partial", "blocked", "cancelled"} else "completed"
        projection = TurnDriver.project([last], outcome_status=status)
        self.content = projection.final_content
        return self.finish(projection.outcome_status)


class RunReceipt:
    """Use the gateway's run store for explicit local retries under the workspace lease."""

    def __init__(self, args: Any, turn: Turn):
        from .runtime.agent_backend import NormalizedMessage, NormalizedRunInput
        from .runtime.run_coordinator import AgentRunStore, canonical_request_digest

        who = owner()
        self.key = f"{who['tenant_id']}:{who['user_id']}"
        self.workspace = who["workspace_id"]
        self.request = NormalizedRunInput(
            thread_id=turn.session_id, run_id=turn.run_id, agent_id=args.agent or "default",
            model_id=args.model, messages=[NormalizedMessage(id="u-" + turn.run_id,
                                                            role="user", content=args.prompt)],
            forwarded_props={
                "transport": "cli", "workspace": self.workspace, "title": args.title,
                "requestedAgent": args.agent,
                "executionProfile": args.execution_profile, "reasoningEffort": args.reasoning_effort,
                "schedulerMode": args.scheduler_mode, "questionPolicy": args.question_policy,
            },
        )
        self.digest = canonical_request_digest(self.request)
        self.store = AgentRunStore()
        self.ids = (self.key, turn.session_id, turn.run_id)

    def lookup(self) -> dict[str, Any] | None:
        row = self.store.get(*self.ids)
        if row is None:
            if self.store.active_for_session(*self.ids[:2]):
                raise CLIError("session_busy", "会话已有未完成的任务。", "conflict")
            return None
        if row["request_digest"] != self.digest or row["workspace_id"] != self.workspace:
            raise CLIError("run_id_conflict", "此 runId 已用于其他输入。", "conflict")
        result = json.loads(row["terminal_json"]).get("result")
        if not result or result.get("type") != "result":
            raise CLIError("run_unavailable", "任务尚无可回放的结果，请先确认执行状态。", "conflict")
        return dict(result, replayed=True)

    def begin(self) -> None:
        from .runtime.run_coordinator import RunConflictError

        try:
            kind, _ = self.store.reserve(
                owner_key=self.key, workspace_id=self.workspace, run_input=self.request,
                request_digest=self.digest, client_request_id=self.request.run_id,
            )
        except RunConflictError as exc:
            raise CLIError(exc.code, str(exc), "conflict") from None
        if kind != "new":
            raise CLIError("run_id_conflict", "任务已登记。", "conflict")

    def commit(self, result: dict[str, Any]) -> None:
        state, event = {
            "completed": ("succeeded", "run.finished"), "cancelled": ("cancelled", "run.cancelled"),
            "awaiting_input": ("interrupted", "run.interrupted"),
        }.get(result["status"], ("failed", "run.error"))
        self.store.update(*self.ids, status=state, last_sequence=1,
                          terminal={"type": event, "result": result, "code": result.get("code", "")})


def new_id() -> str:
    return str(uuid.uuid4())
