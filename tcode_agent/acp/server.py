"""ACP v1 agent. The transport never treats a protocol frame as a model prompt."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
from contextlib import AsyncExitStack, aclosing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TextIO

from .. import __version__
from ..cli import _configure_environment, local_chat, local_runtime, write_json
from ..cli_turn import CLIError, Turn, find_session, new_id, question_text, session_info, sessions, transcript, validate_id
from .stdio import decode, lines


class RPCError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


def _prompt(blocks: Any) -> str:
    if not isinstance(blocks, list):
        raise RPCError(-32602, "prompt must be an array")
    pieces = []
    for block in blocks:
        if not isinstance(block, dict):
            raise RPCError(-32602, "Invalid content block")
        kind = block.get("type")
        if kind == "text":
            value = block.get("text")
        elif kind == "resource_link":
            # A link is text. Never dereference a client-supplied path or URL.
            value = block.get("uri")
        elif kind == "resource" and isinstance(block.get("resource"), dict):
            value = block["resource"].get("text")
        else:
            raise RPCError(-32602, "Only text and text resources are supported")
        if not isinstance(value, str):
            raise RPCError(-32602, "Missing text")
        pieces.append(value)
    text = "\n".join(pieces).strip()
    if not text:
        raise RPCError(-32602, "Empty prompt")
    return text


def _session_info(row: dict[str, Any], cwd: str) -> dict[str, str]:
    return {
        "sessionId": row["session_id"], "cwd": cwd,
        "title": row.get("title") or row["session_id"],
        "updatedAt": datetime.fromtimestamp(row["updated_at"], timezone.utc).isoformat(),
    }


class _Interaction:
    def __init__(self, server: Server, turn: Turn):
        self.server = server
        self.turn = turn
        self.sent: set[str] = set()
        self.pending: dict[str, str] = {}
        self.approving: set[str] = set()
        self.chunks: list[str] = []

    def update(self, session_update: str, **fields: Any) -> None:
        self.server.send(method="session/update", params={
            "sessionId": self.turn.session_id, "update": {"sessionUpdate": session_update, **fields}
        })

    def chunk(self, text: str, *, user: bool = False) -> None:
        if text:
            self.update("user_message_chunk" if user else "agent_message_chunk",
                        content={"type": "text", "text": text})

    def tool(self, key: str, name: str, status: str) -> None:
        if key not in self.sent:
            self.sent.add(key)
            self.update("tool_call", toolCallId=key, title=name, kind="other", status="pending")
            self.pending[key] = name
        if status != "pending":
            self.update("tool_call_update", toolCallId=key, status=status)
            if status in {"failed", "completed"}:
                self.pending.pop(key, None)

    def event(self, event: dict[str, Any]) -> None:
        kind = event["type"]
        if kind == "message.delta":
            self.chunks.append(event["delta"])
            self.chunk(event["delta"])
        elif kind in {"tool.started", "tool.result"}:
            self.tool(event["tool_call_id"], event.get("tool") or "Tool", event.get("status", "pending"))

    async def __call__(self, payload: dict[str, Any]) -> str:
        # Limit forms to ordinary choices. Never ask a client to type a secret
        # into a model-provided form or conflate a question with tool consent.
        if not self.server.forms:
            return ""
        batch = payload.get("type") == "batch"
        items = payload.get("questions") if batch else [payload]
        if not isinstance(items, list) or not 1 <= len(items) <= 20:
            return ""
        properties = {}
        for i, item in enumerate(items):
            if not isinstance(item, dict) or (batch and not item.get("id")):
                return ""
            options = item.get("options") or []
            if (item.get("type") not in {"single", "multiple"} or not 2 <= len(options) <= 100
                    or not all(isinstance(v, str) and v.strip() for v in options)
                    or len(set(options)) != len(options)):
                return ""
            description = str(item.get("question") or item.get("header") or "请选择")
            if re.search(r"password|passphrase|secret|api[ _-]?key|private[ _-]?key|token|"
                         r"密码|口令|密钥|令牌|验证码|支付|https?://", description + " ".join(options), re.I):
                return ""
            choice = {"type": "string", "enum": options}
            if item.get("type") == "multiple":
                choice = {"type": "array", "items": choice, "minItems": 1}
            properties[f"answer{i}"] = {"title": description, "description": description, **choice}

        response = await self.server.ask("elicitation/create", {
            "sessionId": self.turn.session_id, "mode": "form",
            "message": str(payload.get("question") or "请补充信息") if not batch else "请选择各项答案",
            "requestedSchema": {"type": "object", "properties": properties, "required": list(properties)},
        }, timeout=min(600, max(1, int(payload.get("timeout_seconds") or 300))))
        content = response.get("content")
        if response.get("action") != "accept" or not isinstance(content, dict):
            return ""
        answers = {}
        for i, item in enumerate(items):
            answer = content.get(f"answer{i}")
            choices = [answer] if item.get("type") == "single" else answer
            if not isinstance(choices, list) or not choices or any(c not in item["options"] for c in choices):
                return ""
            normalized = ",".join(dict.fromkeys(str(item["options"].index(c) + 1) for c in choices))
            if not batch:
                return normalized
            answers[str(item["id"])] = normalized
        return json.dumps(answers, ensure_ascii=False)

    async def permission(self, name: str, arguments: dict[str, Any]) -> bool:
        call_id = next((key for key, tool in self.pending.items()
                        if tool == name and key not in self.approving), "")
        synthetic = not call_id
        call_id = call_id or new_id()
        self.approving.add(call_id)
        self.tool(call_id, name, "pending")
        approved = False
        try:
            response = await self.server.ask("session/request_permission", {
                "sessionId": self.turn.session_id,
                "toolCall": {"toolCallId": call_id, "title": name, "kind": "other",
                             "status": "pending", "rawInput": arguments},
                "options": [
                    {"optionId": "allow-once", "name": "允许本次", "kind": "allow_once"},
                    {"optionId": "reject-once", "name": "拒绝本次", "kind": "reject_once"},
                ],
            })
            outcome = response.get("outcome")
            approved = (isinstance(outcome, dict) and outcome.get("outcome") == "selected"
                        and outcome.get("optionId") == "allow-once")
            return approved
        finally:
            self.approving.discard(call_id)
            if synthetic:
                self.tool(call_id, name, "completed" if approved else "failed")

    def replay(self, history: list[dict[str, str]]) -> None:
        for msg in history:
            if msg["role"] == "tool":
                self.tool(msg["tool_call_id"], msg["tool"], msg["status"])
            elif msg["role"] in {"user", "assistant"}:
                self.chunk(msg["content"], user=msg["role"] == "user")

    def finish(self, result: dict[str, Any]) -> dict[str, Any]:
        for key, name in list(self.pending.items()):
            self.tool(key, name, "failed")
        status = result["status"]
        if status in {"failed", "conflict", "invalid_request"}:
            raise CLIError(result.get("code", status), result.get("error") or status, status)
        if not self.chunks and result.get("content"):
            self.chunk(result["content"])
        if status == "awaiting_input" and result.get("question"):
            question = question_text(result["question"])
            if question not in "".join(self.chunks) and question not in result.get("content", ""):
                self.chunk("\n" + question)
        reason = {"cancelled": "cancelled", "permission_denied": "refusal",
                  "blocked": "refusal"}.get(status, "end_turn")
        return {"stopReason": reason, "_meta": {"benchthread": {
            "runId": self.turn.run_id, "status": status,
        }}}


class Server:
    def __init__(self, args: argparse.Namespace, output: TextIO, gateway: Any = None):
        self.args = args
        self.output = output
        self.gateway = gateway
        self.cwd = Path(args.workdir).resolve()
        self.initialized = False
        self.opened: set[str] = set()
        self.forms = False
        self.pending: dict[str, asyncio.Future] = {}
        self.active: dict[str, asyncio.Task] = {}
        self.requests: dict[int | str, asyncio.Task] = {}
        self.cancelled: set[str] = set()
        self.serial = asyncio.Lock()

    def send(self, **packet: Any) -> None:
        write_json(self.output, {"jsonrpc": "2.0", **packet})

    def error(self, rid, code: int, message: str, **details: Any):
        value = {"code": code, "message": message}
        if details:
            value["data"] = details
        self.send(id=rid, error=value)

    async def ask(self, method: str, params: dict[str, Any], *, timeout: float = 300) -> dict[str, Any]:
        request_id = "request-" + new_id()
        reply = asyncio.get_running_loop().create_future()
        self.pending[request_id] = reply
        try:
            self.send(id=request_id, method=method, params=params)
            return await asyncio.wait_for(reply, timeout)
        except TimeoutError:
            return {}
        finally:
            self.pending.pop(request_id, None)

    async def initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        if type(params.get("protocolVersion")) is not int or params["protocolVersion"] < 1:
            raise RPCError(-32602, "protocolVersion must be a positive integer")
        if self.gateway:
            await self.gateway.check()
        caps = params.get("clientCapabilities") or {}
        if not isinstance(caps, dict):
            raise RPCError(-32602, "Invalid client capabilities")
        forms = caps.get("elicitation")
        self.forms = isinstance(forms, dict) and isinstance(forms.get("form"), dict)
        self.initialized = True
        return {
            "protocolVersion": 1,
            "agentInfo": {"name": "benchthread", "title": "BenchThread", "version": __version__},
            "authMethods": [],
            "agentCapabilities": {
                "loadSession": True,
                "sessionCapabilities": {"list": {}, "resume": {}, "close": {}},
                "promptCapabilities": {"image": False, "audio": False, "embeddedContext": True},
                "mcpCapabilities": {"stdio": False, "http": False, "sse": False},
            },
        }

    def check_directory(self, params: dict[str, Any], *, optional: bool = False) -> bool:
        cwd = params.get("cwd")
        if optional and cwd is None:
            return True
        if not isinstance(cwd, str) or not Path(cwd).is_absolute() or "\0" in cwd:
            raise RPCError(-32602, "An absolute cwd is required")
        if Path(cwd).resolve() != self.cwd:
            if optional:
                return False
            raise RPCError(-32602, "cwd must match the launch directory or explicit --workdir")
        if params.get("additionalDirectories"):
            raise RPCError(-32602, "Additional workspace roots are not supported")
        return True

    async def list_sessions(self, params: dict[str, Any]) -> dict[str, Any]:
        if not self.check_directory(params, optional=True):
            return {"sessions": []}
        cursor = params.get("cursor") or "0"
        if not isinstance(cursor, str) or not cursor.isdecimal() or len(cursor) > 10:
            raise RPCError(-32602, "Invalid cursor")
        start = int(cursor)
        if self.gateway:
            rows = await self.gateway.list_sessions()
        else:
            async with local_runtime(self.args):
                rows = [session_info(s) for s in await sessions(str(self.cwd), cli_only=True)]
        page = {"sessions": [_session_info(r, str(self.cwd)) for r in rows[start:start + 100]]}
        if start + 100 < len(rows):
            page["nextCursor"] = str(start + 100)
        return page

    async def open(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.check_directory(params)
        if params.get("systemPrompt") is not None or params.get("configOptions"):
            raise RPCError(-32602, "Client system prompts and session options are unsupported")
        if not isinstance(params.get("mcpServers", []), list):
            raise RPCError(-32602, "mcpServers must be an array")
        new = method == "session/new"
        sid = new_id() if new else validate_id(params.get("sessionId"))
        result = {"sessionId": sid} if new else {}
        if params.get("mcpServers"):
            # Never allow a remote JSON-RPC peer to inject commands or env.
            result["_meta"] = {"benchthread": {"clientMcpServers": "unsupported"}}
        turn = Turn(sid, new_id())
        if self.gateway:
            if new:
                sid = await self.gateway.create_session()
                result["sessionId"] = sid
            else:
                row = await self.gateway.get_session(sid)
                if method == "session/load":
                    _Interaction(self, turn).replay(row["messages"])
        else:
            async with local_runtime(self.args):
                if new:
                    await local_chat(self.args, turn, None, create_only=True)
                else:
                    session = await find_session(str(self.cwd), sid, required=True, cli_only=True)
                    if method == "session/load":
                        _Interaction(self, turn).replay(transcript(session))
        self.opened.add(sid)
        return result

    async def prompt(self, sid: str, params: dict[str, Any]) -> dict[str, Any]:
        if sid not in self.opened:
            raise RPCError(-32002, "Session not found")
        text = _prompt(params.get("prompt"))
        turn = Turn(sid, new_id())
        interaction = _Interaction(self, turn)
        turn.emit = interaction.event
        try:
            if self.gateway:
                result = await self.gateway.run(turn, text, interaction)
            else:
                options = argparse.Namespace(**vars(self.args))
                options.prompt, options.resume, options.once = text, True, True
                async with local_runtime(options):
                    result = await local_chat(options, turn, interaction)
        except asyncio.CancelledError:
            result = turn.finish("cancelled")
        return interaction.finish(result)

    async def dispatch(self, rid: int | str, method: str, params: dict[str, Any], sid: str):
        try:
            async with self.serial:
                if method == "initialize":
                    result = await self.initialize(params)
                elif not self.initialized:
                    raise RPCError(-32600, "Initialize the connection first")
                elif method == "session/close":
                    self.opened.discard(sid)
                    result = {}
                elif method == "session/list":
                    result = await self.list_sessions(params)
                elif method in {"session/new", "session/load", "session/resume"}:
                    result = await self.open(method, params)
                elif method == "session/prompt":
                    if sid in self.cancelled:
                        raise asyncio.CancelledError
                    result = await self.prompt(sid, params)
                else:
                    raise RPCError(-32601, "Method not found")
            self.send(id=rid, result=result)
        except asyncio.CancelledError:
            if method == "session/prompt":
                self.send(id=rid, result={"stopReason": "cancelled"})
        except RPCError as exc:
            self.error(rid, exc.code, str(exc))
        except CLIError as exc:
            code = {"session_not_found": -32002, "authentication_required": -32000,
                    "invalid_id": -32602}.get(exc.code, -32603)
            self.error(rid, code, str(exc), codeName=exc.code)
        except Exception as exc:
            self.error(rid, -32603, "BenchThread operation failed", reason=type(exc).__name__)
        finally:
            self.requests.pop(rid, None)
            if method == "session/prompt":
                self.active.pop(sid, None)
                self.cancelled.discard(sid)

    def receive(self, frame: Any):
        if not isinstance(frame, dict) or frame.get("jsonrpc") != "2.0":
            self.error(None, -32600, "Invalid request")
            return
        rid = frame.get("id")
        if "id" in frame and type(rid) not in (str, int):
            self.error(None, -32600, "Invalid request id")
            return
        if "method" not in frame:
            if "result" not in frame and "error" not in frame:
                self.error(rid, -32600, "Invalid request")
                return
            future = self.pending.get(rid)
            if future and not future.done():
                result = frame.get("result")
                future.set_result(result if isinstance(result, dict) and "error" not in frame else {})
            return
        method = frame["method"]
        if not isinstance(method, str):
            self.error(rid, -32600, "Invalid method")
            return
        params = frame.get("params", {})
        if not isinstance(params, dict):
            if rid is not None:
                self.error(rid, -32602, "params must be an object")
            return
        sid = params.get("sessionId")
        if method in {"session/prompt", "session/close", "session/cancel"} and (not isinstance(sid, str) or not sid):
            if rid is not None:
                self.error(rid, -32602, "Missing sessionId")
            return
        if rid in self.requests:
            self.error(rid, -32600, "Duplicate request id")
            return
        if method == "session/cancel" or (method == "session/close" and rid is not None):
            active = self.active.get(sid)
            if active and sid not in self.cancelled:
                self.cancelled.add(sid)
                # A request and its cancellation can arrive in the same read.
                # Let dispatch install its cleanup before delivering cancellation.
                asyncio.get_running_loop().call_soon(active.cancel)
            if method == "session/cancel":
                if rid is not None:
                    self.send(id=rid, result={})
                return
        if rid is None:
            return  # Never run a prompt from a notification.
        if len(self.requests) >= 64:
            self.error(rid, -32603, "Too many pending requests")
            return
        if method == "session/prompt":
            if sid in self.active:
                self.error(rid, -32603, "Session is busy", codeName="session_busy")
                return
        task = asyncio.create_task(self.dispatch(rid, method, params, sid))
        self.requests[rid] = task
        if method == "session/prompt":
            self.active[sid] = task

    async def run(self):
        try:
            async with aclosing(lines()) as source:
                async for line in source:
                    try:
                        frame = decode(line)
                    except (ValueError, RecursionError):
                        self.error(None, -32700, "Parse error")
                        continue
                    self.receive(frame)
                    await asyncio.sleep(0)
        except ValueError:
            self.error(None, -32700, "Frame too large")
        finally:
            pending = list(self.requests.values())
            for task in pending:
                if not task.done() and not task.cancelling():
                    task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)


async def serve(args: argparse.Namespace, output: TextIO) -> None:
    """One launch directory maps to exactly one local or authorized remote workspace."""
    args.workdir = str(Path(args.workdir).resolve())
    if not Path(args.workdir).is_dir():
        raise CLIError("invalid_workdir", "ACP 工作目录不存在。")
    async with AsyncExitStack() as stack:
        gateway = None
        if args.gateway:
            from ..cli_gateway import Gateway

            gateway = await stack.enter_async_context(Gateway(args))
        else:
            _configure_environment(args.workdir)
            os.environ["TCODE_CLI_SHOW_TOOL_INIT_LOGS"] = "0"
        await Server(args, output, gateway).run()
