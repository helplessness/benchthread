"""Single-use site inference for the native Agent. No key, URL or fallback provider."""
from __future__ import annotations

import asyncio
import os
import socket
import uuid
from contextlib import suppress

from ..protocol.inference import LIMIT, Completion, RequestBody, canonical, decode, digest
from .base import ChatResponse, LLMProvider

REASONS = {
    "credential_expired": "站点授权已过期，请重新登录原站点",
    "authorization_revoked": "站点已撤销此模型的使用权限，请重新选择",
    "state_lock_busy": "本机会话正忙，请稍后查看本次结果。不会自动重发",
    "context_stale": "账号、模型或发送内容已变更，请重新核对",
    "quota_exceeded": "文件空间不足",
    "rate_limited": "站点或上游的限额已用尽，请稍后查看",
    "upstream_unavailable": "站点无法连接模型服务，请稍后再试或联系站点管理员",
    "unavailable": "无法连接所选站点，请检查网络或手动更换模型",
    "outcome_unknown": "推理中断，结果待核实。不会自动重新发送",
    "cancelled": "已停止本次推理",
    "unsupported_input": "所选模型不支持此输入",
    "too_large": "内容过大，请缩小发送范围",
    "not_found": "未找到原推理回执，请核对站点和账号",
    "duplicate": "此请求已有回执，请查看原会话",
    "permission_denied": "未批准本次外发或操作",
}


class InferenceError(RuntimeError):
    def __init__(self, code="outcome_unknown"):
        self.code = code if isinstance(code, str) and code in REASONS else "outcome_unknown"
        super().__init__(REASONS[self.code])


class Channel:
    """Bound to the desktop server's event loop, with independently cancellable streams."""
    def __init__(self, fd):
        self.socket = socket.socket(fileno=fd)
        self.socket.set_inheritable(False)
        self.socket.setblocking(False)
        self.pid = os.getpid()
        self.start = asyncio.Lock()
        self.writer = None
        self.reader_task = None
        self.pending = {}

    def close(self):
        if self.reader_task:
            self.reader_task.cancel()
        self.socket.close()

    async def _read(self, reader):
        try:
            while line := await reader.readline():
                item = decode(line)
                q = self.pending.get(item["id"])
                if q is not None:
                    q.put_nowait(item)
        except (ValueError, KeyError, TypeError, OSError, asyncio.QueueFull, RecursionError):
            pass
        finally:
            self.writer.close()
            for q in self.pending.values():
                while not q.empty():
                    q.get_nowait()
                q.put_nowait({"error": "outcome_unknown"})

    async def call(self, action, *, frame=None, **params):
        if os.getpid() != self.pid:
            raise InferenceError("unavailable")
        key = uuid.uuid4().hex
        finished = False
        try:
            async with self.start:
                if self.writer is None:
                    reader, self.writer = await asyncio.open_connection(sock=self.socket, limit=8*1024*1024)
                    self.reader_task = asyncio.create_task(self._read(reader))
                if self.writer.is_closing() or len(self.pending) >= 24:
                    raise InferenceError("unavailable")
                q = self.pending[key] = asyncio.Queue(maxsize=4096)
                self.writer.write(canonical(dict(id=key, action=action, **params)) + b"\n")
            async with asyncio.timeout(215 if action == "send" else 60):
                await self.writer.drain()
                while True:
                    item = await q.get()
                    if "frame" in item and frame:
                        await frame(item["frame"])
                        continue
                    finished = True
                    if "result" not in item:
                        raise InferenceError(item.get("error"))
                    return item["result"]
        except InferenceError:
            raise
        except (OSError, RuntimeError, ValueError):
            raise InferenceError("outcome_unknown" if action == "send" else "unavailable") from None
        finally:
            if self.pending.pop(key, None) is not None and not finished and not self.writer.is_closing():
                with suppress(OSError, RuntimeError):
                    self.writer.write(canonical({"id": key, "action": "abort"}) + b"\n")


_channel: Channel | None = None


def attach(fd):
    global _channel
    if _channel:
        _channel.close()
    _channel = Channel(fd) if fd is not None else None


def available():
    return _channel is not None and _channel.pid == os.getpid()


async def call(action, **kwargs):
    if not available():
        raise InferenceError("unavailable")
    return await _channel.call(action, **kwargs)


class SiteProvider(LLMProvider):
    """Verify approved bytes again at the provider boundary. Tools commit only
    after the end frame AND the clean end of the transport have both arrived.
    """
    def __init__(self, target, approved: RequestBody, signature, *, transport=None):
        super().__init__("")
        self.target = target
        self.model_ref = target["ref"]
        self.model_name = approved.model
        self.request = approved
        self.signature = signature
        self.transport = transport or call
        self.used = False

    @property
    def name(self):
        return "site"

    async def chat(self, messages, tools=None, model=None, temperature=None, max_tokens=None, **kwargs):
        return await self.chat_stream(messages, tools, model, temperature, max_tokens, **kwargs)

    async def chat_stream(self, messages, tools=None, model=None, temperature=None, max_tokens=None,
                          *, on_delta=None, **kwargs):
        from .go_profile import require_normal
        require_normal()
        body, target = self.request, self.target
        wire = body.model_dump(exclude_none=True)
        if (self.used or kwargs or digest(wire) != self.signature or temperature is not None
                or model not in (None, target["ref"]) or max_tokens not in (None, body.max_tokens)
                or (body.model, body.version) != (target["id"], target["version"])
                or messages != [m.chat_message() for m in body.messages]
                or (tools or []) != [t.definition() for t in body.tools]):
            raise InferenceError("context_stale")
        raw = canonical(wire)
        if len(raw) > LIMIT:
            raise InferenceError("too_large")
        self.used = True
        result = Completion(t.name for t in body.tools)
        text = []
        seq = 0
        proposed = False

        async def frame(item):
            nonlocal seq, proposed
            seq += 1
            if (not isinstance(item, dict) or type(item.get("seq")) is not int or item.get("seq") != seq
                    or item.get("inference_id") != body.inference_id or result.reason):
                raise InferenceError()
            kind = item.get("type")
            if kind == "error":
                raise InferenceError(item.get("reason_code"))
            if seq == 1:
                if kind != "accepted":
                    raise InferenceError()
                return
            if kind == "text" and not proposed and isinstance(item.get("text"), str):
                result.feed(ChatResponse(item["text"]))
                text.append(item["text"])
                if on_delta:
                    await on_delta(item["text"])
            elif kind == "suggestions" and not proposed and item.get("calls"):
                proposed = True
                calls = [dict(c, index=i) for i, c in enumerate(item["calls"])]
                result.feed(ChatResponse("", tool_calls=calls))
            elif kind == "end" and item.get("finish_reason"):
                result.feed(ChatResponse("", finish_reason=item["finish_reason"], usage=item.get("usage")))
            else:
                raise InferenceError()

        try:
            response = await self.transport("send", rid=body.inference_id, target=target, body=raw.decode(), frame=frame)
            if response.get("prior"):
                raise InferenceError("duplicate")
            suggestions = result.finish()
        except asyncio.CancelledError:
            with suppress(InferenceError, TimeoutError):
                async with asyncio.timeout(3):
                    await self.transport("cancel", target=target, rid=body.inference_id)
            raise
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
            raise InferenceError() from None
        return ChatResponse("".join(text), tool_calls=suggestions or None, finish_reason=result.reason,
                            usage=result.usage)
