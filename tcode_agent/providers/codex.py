"""One model step via an isolated Codex App Server thread. BenchThread owns the tool loop.

The server's dynamic tool request ends our model step. Never answer it in the CLI:
the host performs its normal validation, permission checks and execution, then supplies
the verified output in the transcript of the next ephemeral step.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
from contextlib import aclosing
import json
import re
from uuid import uuid4

from ..runtime.model_calls import observe_http_attempt, observe_model_response, observe_model_text
from .base import ChatResponse, LLMProvider
from .codex_server import CodexBlocked, server
from .codex_subscription import PROVIDER, Profile, current_profile, inspect_client, inspect_limits
from .go_metering import require_admission
from .openai_responses import build_responses_payload
from .subscriptions import claim


def _verify_images(messages, profile):
    """Only accept host-assembled inline evidence. Never ask the CLI to read files or fetch URLs."""
    computer_image = False
    for message in messages:
        if not isinstance(message.content, (str, type(None))):
            raise CodexBlocked("Codex 无法处理此消息格式。")
        if not message.images:
            continue
        if not profile.spec.get("supports_images"):
            raise CodexBlocked("所选 Codex 模型不支持图片，请更换模型。")
        if message.role != "user" or len(message.images) > 2:
            raise CodexBlocked("Codex 需要由工作台整理后的图片输入，每条最多两张。")
        for image in message.images:
            url = image.get("data_url") if isinstance(image, dict) else None
            if (not isinstance(url, str) or len(url) > 28_000_000 or
                    not re.match(r"^data:image/(?:png|jpeg|webp|gif);base64,.", url) or
                    image.get("detail") not in (None, "auto", "low", "high", "original")):
                raise CodexBlocked("Codex 只接收本轮提供的内嵌图片。")
            try:
                base64.b64decode(url.partition(",")[2], validate=True)
            except (ValueError, binascii.Error):
                raise CodexBlocked("图片数据无效，已停止。") from None
            computer_image |= image.get("source") == "computer_observation"
    if any(m.requires_computer_image for m in messages) and not computer_image:
        raise CodexBlocked("当前步骤缺少必要的桌面截图，已停止。")


def _turn_input(prompt):
    if isinstance(prompt, str):
        return [{"type": "text", "text": prompt, "text_elements": []}]
    return [{"type": "image", "url": part["image_url"], "detail": part["detail"]}
            if part["type"] == "input_image" else
            {"type": "text", "text": part["text"], "text_elements": []} for part in prompt]


def _turn(messages, tools, profile, options):
    if options.keys() - {"reasoning_effort", "tool_choice", "response_format", "parallel_tool_calls",
                        "allow_protocol_fallback", "api_mode"}:
        raise CodexBlocked("Codex 不支持此参数或请求目标覆盖。")
    if options.get("tool_choice") not in (None, "auto", "none"):
        raise CodexBlocked("Codex 隔离会话不支持强制指定工具。")
    _verify_images(messages, profile)
    payload = build_responses_payload(messages, tools, model=profile.model, temperature=None, max_tokens=None,
                                      reasoning_effort=None, supports_reasoning_effort=False)
    history = payload["input"]
    prompt = "Continue from the host tool results in the transcript. Do not repeat completed actions."
    if history and history[-1].get("role") == "user":
        prompt = history.pop()["content"]
    items = []
    for item in history:
        if item.get("type") in ("function_call", "function_call_output"):
            if not item.get("call_id"):
                raise CodexBlocked("工具记录缺少调用标识，已停止。")
            items.append(item)
        elif (role := item.get("role")) in ("user", "assistant", "developer"):
            parts = item["content"]
            if isinstance(parts, str):
                parts = [{"type": "output_text" if role == "assistant" else "input_text", "text": parts}]
            items.append({"type": "message", "role": role, "content": parts})
        else:
            raise CodexBlocked("Codex 隔离会话不支持此消息类型。")
    dynamic = [{"type": "function", "name": t["name"], "description": t["description"],
                "inputSchema": t["parameters"]} for t in payload.get("tools", [])]
    if len({t["name"] for t in dynamic}) != len(dynamic):
        raise CodexBlocked("工具名重复，无法安全映射到本机工具。")
    start = {"ephemeral": True, "isolatedDynamicTools": True, "dynamicTools": dynamic, "environments": [],
             "allowProviderModelFallback": False, "modelProvider": "openai", "model": profile.model,
             "useSearchMcp": False, "serviceTier": None,
             "baseInstructions": payload.get("instructions") or "Act as a BenchThread assistant.",
             "developerInstructions": "Only request the supplied dynamic tools. The host executes them after approval."}
    turn = {"input": _turn_input(prompt)}
    if (effort := options.get("reasoning_effort")) and effort in profile.spec["efforts"]:
        turn["effort"] = effort
    fmt = options.get("response_format")
    if fmt:
        if fmt.get("type") == "json_schema" and isinstance((fmt.get("json_schema") or {}).get("schema"), dict):
            turn["outputSchema"] = fmt["json_schema"]["schema"]
        elif fmt.get("type") == "json_object":
            start["developerInstructions"] += " Reply in JSON object format without Markdown fences."
        else:
            raise CodexBlocked("此 Codex 会话无法保证所选输出格式。")
    return start, items, turn


def _tool(params, names):
    call, name, args = params.get("callId"), params.get("tool"), params.get("arguments")
    if (name not in names or params.get("namespace") or not isinstance(args, dict)
            or not isinstance(call, str) or not re.fullmatch(r"[\w.:-]{1,256}", call)):
        raise CodexBlocked("Codex 请求了本轮未提供的工具或返回了无效参数。")
    return {"id": call, "type": "function", "function": {
        "name": name, "arguments": json.dumps(args, ensure_ascii=False, allow_nan=False),
    }}


class CodexProvider(LLMProvider):
    requires_verified_response = True
    supports_text_delta_stream = True
    supports_commentary_events = True

    def __init__(self, profile: Profile, *, session_id=None, timeout_seconds=None):
        super().__init__("")
        self.profile = profile
        self.provider_id, self.model_ref = PROVIDER, profile.ref
        self._session_id = session_id or uuid4().hex
        self._model, self._base_url = profile.model, ""
        self._timeout_seconds = min(3600, max(5, float(timeout_seconds or 180)))
        self.context_window = profile.spec.get("context_window")

    @property
    def name(self):
        return PROVIDER

    def clone(self):
        return type(self)(self.profile, session_id=self._session_id, timeout_seconds=self._timeout_seconds)

    async def close(self):
        # Each invocation owns and closes its subprocess, including cancelled iterators.
        pass

    async def chat(self, messages, tools=None, model=None, temperature=None, max_tokens=None, **kwargs):
        callback = kwargs.pop("on_text_delta", None)
        on_note = kwargs.pop("on_public_commentary", None)
        text = []
        async with aclosing(self.chat_stream(messages, tools, model, temperature, max_tokens, **kwargs)) as parts:
            async for part in parts:
                if part.native_commentary and not part.finish_reason and callable(on_note):
                    await on_note(part.native_commentary)
                if part.content:
                    text.append(part.content)
                    if callable(callback):
                        result = callback(part.content)
                        if hasattr(result, "__await__"):
                            await result
                if part.finish_reason:
                    part.content = "".join(text) if part.content_override is None else part.content_override
                    return part
        raise CodexBlocked("未收到完整 Codex 回复。")

    async def chat_stream(self, messages, tools=None, model=None, temperature=None, max_tokens=None, **kwargs):
        if model and model not in (self._model, self.model_ref):
            raise CodexBlocked("请在本机设置中切换 Codex 模型。")
        start, items, turn = _turn(messages, tools, self.profile, kwargs)
        names = {row["name"] for row in start["dynamicTools"]}
        require_admission()
        with claim(self.profile):
            try:
                async with asyncio.timeout(self._timeout_seconds), server() as cli:
                    info = await inspect_client(cli)
                    self.profile.check(info)
                    reply = await cli.call("thread/start", start)
                    if (reply.get("isolatedDynamicTools") is not True or reply.get("model") != self._model
                            or reply.get("modelProvider") != "openai"
                            or reply.get("serviceTier") not in (None, "default", "standard")):
                        raise CodexBlocked("当前 Codex CLI 不满足工具隔离、标准速度或模型锁定要求。")
                    tid = reply["thread"]["id"]
                    if items:
                        await cli.call("thread/inject_items", {"threadId": tid, "items": items})
                    # Validate the actual login again after setting up the ephemeral thread.
                    # A CLI may change account while model discovery or injection is in progress.
                    latest = await inspect_limits(cli)
                    require_admission()
                    self.profile.check({**latest, "models": info["models"]})
                    if any(m.get("method") == "account/updated" for m in cli.queued):
                        raise CodexBlocked("Codex 会话初始化时账号发生变化，请重新核对。")
                    observe_http_attempt(0)
                    result = await cli.call("turn/start", {"threadId": tid, **turn})
                    turn_id = result["turn"]["id"]
                    usage, streamed, calls = None, set(), []
                    notes: dict[str, str] = {}
                    # Older servers may only expose the phase in item/completed.
                    chunks: dict[str, list[str]] = {}
                    while True:
                        msg = await cli.event()
                        method, p = msg["method"], msg.get("params") or {}
                        if (method in {"error", "model/rerouted", "account/updated", "thread/closed"}
                                or ("id" in msg and method != "item/tool/call")):
                            raise CodexBlocked("Codex 中断、账号变更或请求了额外权限。未执行工具。")
                        if method not in {"item/agentMessage/delta", "item/started", "item/completed", "item/tool/call",
                                          "thread/tokenUsage/updated", "turn/completed"}:
                            continue
                        if p.get("threadId") != tid or p.get("turnId", turn_id) != turn_id:
                            raise CodexBlocked("Codex 返回了其他会话的结果，已停止。")
                        observe_model_response()
                        if method == "item/tool/call":
                            if "id" not in msg or p.get("turnId") != turn_id:
                                raise CodexBlocked("Codex 工具请求缺少当前轮次标识。")
                            calls.append(_tool(p, names))
                            break
                        if method == "thread/tokenUsage/updated":
                            tokens = p["tokenUsage"]["last"]
                            usage = {k: int(tokens[v]) for k, v in (("prompt_tokens", "inputTokens"),
                                     ("completion_tokens", "outputTokens"), ("total_tokens", "totalTokens"))}
                        elif method == "item/started":
                            item = p["item"]
                            if item["type"] == "agentMessage" and item.get("phase") == "commentary":
                                notes[item["id"]] = ""
                        elif method == "item/agentMessage/delta":
                            if delta := p.get("delta"):
                                if p["itemId"] in notes:
                                    notes[p["itemId"]] += delta
                                    continue
                                chunks.setdefault(p["itemId"], []).append(delta)
                                streamed.add(p["itemId"])
                                observe_model_text()
                                yield ChatResponse(content=delta, reported_model=reply["model"])
                        elif method == "item/completed":
                            item = p["item"]
                            if item["type"] == "agentMessage" and (item["id"] in notes or item.get("phase") == "commentary"):
                                old = chunks.pop(item["id"], [])
                                notes[item["id"]] = item.get("text") or notes.get(item["id"]) or "".join(old)
                                yield ChatResponse(content="", reported_model=reply["model"],
                                                   native_commentary="\n\n".join(filter(None, notes.values())))
                            elif item["type"] == "agentMessage" and item["id"] not in streamed and item.get("text"):
                                chunks[item["id"]] = [item["text"]]
                                observe_model_text()
                                yield ChatResponse(content=item["text"], reported_model=reply["model"])
                            elif item["type"] not in {"agentMessage", "userMessage", "reasoning", "plan",
                                                      "contextCompaction"}:
                                raise CodexBlocked("Codex 返回了隔离范围外的操作，已停止。")
                        elif method == "turn/completed":
                            if p["turn"]["id"] != turn_id or p["turn"]["status"] != "completed" or p["turn"].get("error"):
                                raise CodexBlocked("Codex 未完整结束，已停止。")
                            break
            except TimeoutError:
                raise CodexBlocked("Codex 本轮超时，已停止，不会自动重发。") from None
            if current_profile() != self.profile:
                raise CodexBlocked("本机授权已更改，未执行工具。")
        # Close the CLI before handing the tool to the host, even for consumers
        # which stop reading immediately after finish_reason.
        yield ChatResponse(content="", tool_calls=calls or None, reported_model=reply["model"], usage=usage,
                           content_override=("".join(piece for pieces in chunks.values() for piece in pieces)
                                             if streamed.intersection(notes) else None),
                           native_commentary="\n\n".join(filter(None, notes.values())),
                           finish_reason="tool_calls" if calls else "stop")
