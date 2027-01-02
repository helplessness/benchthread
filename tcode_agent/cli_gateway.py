"""Explicit authenticated AG-UI transport for CLI and ACP. Never falls back to local execution."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
from contextlib import suppress
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from .cli_turn import CLIError, Turn, validate_id


def _endpoint(raw: str) -> str:
    try:
        url = urlsplit(raw)
        hostname = url.hostname or ""
        _ = url.port
    except ValueError:
        raise CLIError("invalid_gateway", "网关地址无效。") from None
    loopback = hostname == "localhost"
    with suppress(ValueError):
        loopback = ipaddress.ip_address(hostname).is_loopback
    if (not hostname or url.username is not None or url.password is not None or url.query
            or url.fragment or "\\" in raw or any(c.isspace() for c in raw)
            or not (url.scheme == "https" or url.scheme == "http" and loopback)):
        raise CLIError("invalid_gateway", "网关需要 HTTPS 或回环地址上的 HTTP，不能包含凭据或查询参数。")
    base = raw.rstrip("/")
    return base if base.endswith("/api/ag-ui/v1") else base + "/api/ag-ui/v1"


def _check(response: httpx.Response) -> None:
    if response.is_success:
        return
    status = response.status_code
    if status in (401, 403):
        raise CLIError("authentication_required", "网关鉴权失败，请检查令牌权限和工作区范围。", "failed")
    if status == 409:
        code = "gateway_conflict"
        with suppress(ValueError, AttributeError):
            reason = response.json().get("code")
            if reason in ("session_busy", "run_id_conflict", "run_already_active"):
                code = reason
        raise CLIError(code, "网关请求冲突，请检查运行 ID、会话占用和工作区。", "conflict")
    if status == 404 and "/threads/" in response.request.url.path:
        raise CLIError("session_not_found", "网关会话不存在或不可访问。")
    raise CLIError("gateway_error", f"网关请求失败 (HTTP {status})。", "failed")


class Gateway:
    def __init__(self, args):
        self.args = args
        self.base = _endpoint(args.gateway)
        self.workspace = args.workspace_id
        if (len(self.workspace) > 128 or self.workspace in {"", ".", ".."}
                or any(c in self.workspace for c in ("/", "\\", "\0"))):
            raise CLIError("invalid_workspace", "请指定服务端已有的工作区 ID。")
        token = os.environ.get("TCODE_AGUI_API_KEY", "").strip()
        if not token or not token.isascii() or not token.isprintable():
            raise CLIError("authentication_required", "请在进程环境中设置 TCODE_AGUI_API_KEY。", "failed")
        self.client = httpx.AsyncClient(
            headers={"Authorization": "Bearer " + token}, follow_redirects=False, trust_env=False,
            timeout=httpx.Timeout(20, connect=10),
        )

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        await self.client.aclose()

    async def request(self, method: str, path: str, **options) -> dict[str, Any]:
        try:
            response = await self.client.request(method, self.base + path, **options)
            _check(response)
            body = response.json()
            if isinstance(body, dict):
                return body
        except (httpx.HTTPError, ValueError):
            pass
        raise CLIError("gateway_unavailable", "无法连接网关或网关响应无效。", "failed")

    async def check(self) -> None:
        info = await self.request("GET", "/threads", params={"workspaceId": self.workspace, "check": "true"})
        if info.get("runtimeId") != "tcode-native" or info.get("workspaceId") != self.workspace:
            raise CLIError("gateway_incompatible", "网关未确认所选工作区和原生运行时。", "failed")

    async def list_sessions(self):
        rows = await self.request("GET", "/threads", params={"workspaceId": self.workspace})
        return rows["threads"]

    async def create_session(self):
        row = await self.request("POST", "/threads", params={"workspaceId": self.workspace})
        return validate_id(row.get("sessionId"))

    async def get_session(self, sid: str):
        return await self.request("GET", "/threads/" + validate_id(sid), params={"workspaceId": self.workspace})

    async def cancel(self, turn: Turn):
        # A disconnected stream also has disconnectPolicy=cancel. Never
        # resubmit the prompt or retry a side effect when transport fails.
        with suppress(CLIError):
            await self.request("POST", "/runs/" + turn.run_id + "/cancel",
                               json={"threadId": turn.session_id}, timeout=5)

    async def resolve(self, turn: Turn, handler: Any, event: dict[str, Any]):
        if (event.get("session_id") != turn.session_id or event.get("run_id") != turn.run_id):
            raise CLIError("gateway_protocol", "交互不属于当前会话和运行。", "failed")
        interaction = event.get("interaction_id") or event.get("interactionId")
        payload = event.get("payload") or {}
        if (not isinstance(interaction, str) or not interaction or interaction in {".", ".."}
                or "/" in interaction or "\\" in interaction):
            raise CLIError("gateway_protocol", "网关交互缺少标识。", "failed")
        if event.get("kind") == "permission":
            approved = await turn.permit(handler, payload.get("tool_name") or "Tool",
                                         payload.get("arguments") or {})
            resolution = {"decision": "allow" if approved else "deny"}
        elif event.get("kind") == "question":
            resolution = {"answer": await turn.ask(handler, payload or {"question": event.get("prompt")})}
        else:
            raise CLIError("unsupported_interaction", "网关请求了不支持的交互。", "failed")
        await self.request("POST", "/interactions/" + quote(interaction, safe="") + "/resolve",
                           json={"resolution": resolution})

    def payload(self, turn: Turn, prompt: str) -> dict[str, Any]:
        options = {
            "workspaceId": self.workspace, "runtimeId": "tcode-native", "modelId": self.args.model,
            "executionProfile": self.args.execution_profile, "schedulerMode": self.args.scheduler_mode,
            "reasoningEffort": self.args.reasoning_effort, "disconnectPolicy": "cancel",
            "clientCapabilities": {"images": False, "files": False},
        }
        return {
            "threadId": turn.session_id, "runId": turn.run_id,
            "nativeThreadOnly": True,
            "requireExistingThread": self.args.resume or self.args.acp,
            "messages": [{"role": "user", "id": "u-" + turn.run_id, "content": prompt}],
            "forwardedProps": {"tcode": options},
        }

    async def run(self, turn: Turn, prompt: str, handler: Any) -> dict[str, Any]:
        accepted = False
        finished = False
        try:
            async with self.client.stream(
                "POST", self.base + "/agents/default/run", json=self.payload(turn, prompt),
                headers={"Accept": "text/event-stream"}, timeout=httpx.Timeout(90, connect=10),
            ) as response:
                if not response.is_success:
                    await response.aread()
                    _check(response)
                if not response.headers.get("content-type", "").startswith("text/event-stream"):
                    raise CLIError("gateway_protocol", "网关未返回 SSE 流。", "failed")
                events = _Events(turn)
                async for line in response.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    event = json.loads(line[5:].strip())
                    if not isinstance(event, dict):
                        raise ValueError
                    if event.get("name") == "tcode.interaction.requested" and event.get("type") == "CUSTOM":
                        if not accepted:
                            raise CLIError("gateway_protocol", "网关在确认运行前请求交互。", "failed")
                        await self.resolve(turn, handler, event["value"])
                    else:
                        result = events.consume(event)
                        if event.get("type") == "RUN_STARTED":
                            accepted = True
                        if result is not None:
                            finished = True
                            return result
        except asyncio.CancelledError:
            raise
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
            pass
        finally:
            if accepted and not finished:
                await self.cancel(turn)
        raise CLIError("gateway_disconnected", "网关未返回完整的结束事件，请按原运行 ID 查询结果。", "failed")


class _Events:
    def __init__(self, turn: Turn):
        self.turn = turn
        self.messages: dict[str, str] = {}
        self.snapshot: list[dict[str, Any]] | None = None
        self.roles: dict[str, str] = {}

    def _replay(self, receipt):
        messages = self.snapshot or []
        mid = receipt.get("messageId")
        if mid:
            chosen = next((msg for msg in messages if msg.get("id") == mid
                           and msg.get("role") == "assistant"), None)
        else:
            # Backwards-compatible replays, bounded by the original user turn.
            chosen = None
            active = False
            for msg in messages:
                if msg.get("role") == "user":
                    if active:
                        break
                    active = msg.get("id") == "u-" + self.turn.run_id
                elif active and msg.get("role") == "assistant":
                    chosen = msg
        if chosen is None:
            raise CLIError("run_unavailable", "原回复已不可用，未重新执行任务。", "conflict")
        self.turn.content = chosen.get("content") or ""
        self.turn.event("message.delta", message_id=chosen["id"], delta=self.turn.content)

    def consume(self, event: dict[str, Any]) -> dict[str, Any] | None:
        turn = self.turn
        kind = event.get("type")
        meta = (event.get("metadata") or {}).get("tcode", {})
        mid = event.get("messageId")
        if kind in {"RUN_STARTED", "RUN_FINISHED"}:
            if event.get("threadId") != turn.session_id or event.get("runId") != turn.run_id:
                raise CLIError("gateway_protocol", "运行标识不匹配。", "failed")
        if kind == "RUN_STARTED":
            turn.event("run.started")
        elif kind == "MESSAGES_SNAPSHOT":
            self.snapshot = event["messages"]
        elif kind == "TEXT_MESSAGE_START":
            self.roles[mid] = event.get("role") or "assistant"
        elif kind == "TEXT_MESSAGE_CONTENT" and self.roles.get(mid) == "assistant":
            delta = event["delta"]
            self.messages[mid] = self.messages.get(mid, "") + delta
            turn.content = self.messages[mid]
            turn.event("message.delta", message_id=mid, delta=delta)
        elif kind == "TOOL_CALL_START":
            key, name = event["toolCallId"], event["toolCallName"]
            turn.tools[key] = name
            turn.event("tool.started", tool_call_id=key, tool=name)
        elif kind == "TOOL_CALL_RESULT":
            key = event["toolCallId"]
            name = turn.tools.pop(key, "") or meta.get("toolName") or "Tool"
            status = "completed" if meta.get("toolState") == "completed" else "failed"
            turn.event("tool.result", tool_call_id=key, tool=name, status=status)
        elif kind == "RUN_ERROR":
            code = event.get("code", "run_failed")
            status = "conflict" if code in {"run_already_active", "session_busy", "run_id_conflict"} else "failed"
            return turn.finish(status, code=code, error="网关未完成此任务。")
        elif kind == "RUN_FINISHED":
            result = event.get("result") or {}
            receipt = result.get("nativeTurn") or {}
            if result.get("status") == "cancelled":
                return turn.finish("cancelled")
            if (event.get("outcome") or {}).get("type") == "interrupt":
                return turn.finish("awaiting_input")
            if self.snapshot is not None:
                self._replay(receipt)
            elif receipt.get("messageId") in self.messages:
                turn.content = self.messages[receipt["messageId"]]
            turn.denied |= bool(receipt.get("permissionDenied"))
            status = meta.get("outcome", "completed")
            if status not in ("completed", "partial", "blocked"):
                raise CLIError("gateway_protocol", "网关任务状态无法识别。", "failed")
            if receipt.get("awaitingInput"):
                status = "awaiting_input"
            return turn.finish(status, replayed=self.snapshot is not None)
        return None
