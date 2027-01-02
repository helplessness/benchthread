"""Native OpenCode Go chat. Reuse the platform's OpenAI wire mapping, never SDK credentials or retries."""
from __future__ import annotations

import asyncio
from contextlib import aclosing
import json
from uuid import uuid4

import httpx

from ..runtime.model_calls import observe_model_response, observe_model_text
from .base import ChatResponse, LLMProvider
from .go_metering import new_attempt
from .go_profile import BASE_URL, PROVIDER, GoBlocked, Profile
from .openai import OpenAIProvider, _chat_usage


class GoProvider(OpenAIProvider):
    supports_commentary_events = False
    supports_admission_timeout = True
    # Stateless chat replays only the actions and receipts the host actually recorded.
    coalesce_duplicate_file_reads = True
    # The browser and desktop can stream observations to the UI but must wait
    # for a verified completion before dispatching a command.
    requires_verified_response = True

    def __init__(self, profile: Profile, *, session_id=None, timeout_seconds=None):
        # Deliberately avoid constructing a vendor SDK (it also reads organization,
        # project, API mode and transport settings from the ambient environment).
        LLMProvider.__init__(self, "")
        self.profile = profile
        self.provider_id, self.model_ref = PROVIDER, profile.ref
        self._model, self._base_url = profile.model, BASE_URL
        self._session_id = session_id or uuid4().hex
        self._api_mode = "chat_completions"
        self._timeout_seconds = min(3600.0, max(5.0, float(timeout_seconds or 120)))
        self._gui_http = None
        self._gui_cold = False
        self.context_window = profile.spec.get("context_window")
        # httpcore retries only connection establishment (TCP/TLS), never a submitted POST.
        transport = httpx.AsyncHTTPTransport(trust_env=False, retries=1)
        self._http = httpx.AsyncClient(timeout=self._timeout_seconds, trust_env=False,
                                       follow_redirects=False, transport=transport)

    @property
    def name(self):
        return PROVIDER

    def clone(self):
        return type(self)(self.profile, session_id=self._session_id, timeout_seconds=self._timeout_seconds)

    async def close(self):
        await self._http.aclose()

    def _supports_reasoning_effort(self, model_name):
        return bool(self.profile.spec.get("efforts"))

    def _payload(self, messages, tools, model, temperature, max_tokens, kwargs):
        if model and model not in (self._model, self.model_ref):
            raise GoBlocked("Go 模型已锁定，不允许临时覆盖。")
        kwargs.pop("allow_protocol_fallback", None)
        if kwargs.pop("api_mode", None) not in (None, "chat", "chat_completions"):
            raise GoBlocked("此 Go 连接仅支持 Chat Completions")
        extra = kwargs.pop("extra_body", {}) or {}
        if (not isinstance(extra, dict) or extra.keys() - {"thinking"}
                or kwargs.keys() - {"reasoning_effort", "tool_choice", "response_format", "parallel_tool_calls", "stop"}):
            raise GoBlocked("Go 不支持此请求参数或目标覆盖。")
        if kwargs.get("reasoning_effort") not in (self.profile.spec.get("efforts") or []):
            kwargs.pop("reasoning_effort", None)
        payload = self._request_kwargs(messages=messages, tools=tools, model=self._model,
                                       temperature=temperature if self.profile.spec.get("temperature") else None,
                                       max_tokens=max_tokens, extra={**kwargs, "extra_body": extra})
        payload.pop("timeout", None)
        payload.update(payload.pop("extra_body", {}))
        if self._has_image_parts(payload["messages"]) and not self.profile.spec.get("supports_images"):
            raise GoBlocked("所选 Go 模型不支持图片，未将图片发送给其他服务。")
        return payload

    async def chat(self, messages, tools=None, model=None, temperature=None, max_tokens=None, **kwargs):
        callback = kwargs.pop("on_text_delta", None)
        if callable(callback):
            async with aclosing(self.chat_stream(messages, tools, model, temperature, max_tokens, **kwargs)) as parts:
                return await self._accumulate_stream(parts, callback)
        admission_timeout = kwargs.pop("admission_timeout", None)
        payload = self._payload(messages, tools, model, temperature, max_tokens, kwargs)
        return await self._complete(payload, admission_timeout=admission_timeout)

    async def research_chat(self, request_id, authorize, *, messages, max_tokens, **options):
        """Run subscription checks first, then revalidate consent right at the send boundary."""
        from .base import is_deepseek_v4
        if is_deepseek_v4(self._model):
            options.setdefault("extra_body", {"thinking": {"type": "disabled"}})
        payload = self._payload(messages, None, None, 0, max_tokens, options)
        return await self._complete(payload, request_id, authorize)

    async def _complete(self, payload, research_id=None, authorize=None, *, admission_timeout=None):
        # A slow read-only subscription check must not leave a fraction of a
        # second to receive the bill for a submitted request. Once admitted,
        # keep the transport timeout and ordinary cancellation semantics.
        async with asyncio.timeout(admission_timeout):
            key, usage = await self.profile.preflight_async(self._http)
        request = new_attempt(self.profile, "chat", research_id or self._session_id,
                              "research" if research_id else "", usage)
        try:
            with request:
                if authorize:
                    try:
                        await authorize()
                    except BaseException:
                        request.finish("not_sent")
                        raise
                response = await self._http.post(request.url, headers=request.headers(key), json=payload,
                                                 extensions={"trace": request.trace_async})
                request.start(response.status_code, response.headers)
                observe_model_response()
                try:
                    body = response.json()
                except ValueError:
                    body = None
                # A complete but malformed HTTP 200 is not a cut stream.
                if not isinstance(body, dict):
                    body = {}
                request.verify(body.get("usage"), body.get("model"))
            choice = body["choices"][0]
            message, finish = choice["message"], choice.get("finish_reason")
            calls = message.get("tool_calls")
            if not finish or (calls and finish not in ("tool_calls", "stop")):
                raise GoBlocked("Go 回复未完整结束，已丢弃未确认的工具调用。")
            self._record_accepted_image_count(payload)
            return ChatResponse(content=message.get("content") or "", reported_model=body.get("model"),
                                reasoning_content=message.get("reasoning_content"), tool_calls=calls,
                                finish_reason=finish, usage=_chat_usage(body["usage"]))
        except (httpx.HTTPError, KeyError, ValueError, IndexError, TypeError, AttributeError):
            raise GoBlocked("Go 回复异常，已停止，不会自动重发。") from None

    async def chat_stream(self, messages, tools=None, model=None, temperature=None, max_tokens=None, **kwargs):
        payload = self._payload(messages, tools, model, temperature, max_tokens, kwargs)
        payload.update(stream=True, stream_options={"include_usage": True})
        key, meters = await self.profile.preflight_async(self._http)
        request = new_attempt(self.profile, "chat", self._session_id, "", meters)
        finish = usage = reported = None
        calls = []
        ended = False
        try:
            with request:
                async with self._http.stream("POST", request.url, json=payload, headers=request.headers(key),
                                             extensions={"trace": request.trace_async}) as resp:
                    request.start(resp.status_code, resp.headers)
                    async for line in resp.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        raw = line[5:].strip()
                        if raw == "[DONE]":
                            ended = True
                            break
                        event = json.loads(raw)
                        observe_model_response()
                        reported = event.get("model") or reported
                        if reported and reported != request.model:
                            request.verify(event.get("usage"), reported)
                        if event.get("usage"):
                            usage = event["usage"]
                            request.stream_usage = (usage, reported)
                        if event.get("error"):
                            raise GoBlocked("Go 流式请求失败，未执行工具。")
                        if not event.get("choices"):
                            continue
                        choice = event["choices"][0]
                        delta = choice.get("delta") or {}
                        text = delta.get("content") or ""
                        finish = choice.get("finish_reason") or finish
                        calls.extend(delta.get("tool_calls") or [])
                        if text:
                            observe_model_text()
                        if text or delta.get("reasoning_content"):
                            yield ChatResponse(content=text, reasoning_content=delta.get("reasoning_content"),
                                               reported_model=reported)
                if not ended or not finish:
                    raise GoBlocked("Go 响应中断，已暂停并保留待核对记录。")
                request.verify(usage, reported)
            if calls and finish not in ("tool_calls", "stop"):
                raise GoBlocked("Go 工具调用未完整结束，已停止。")
            self._record_accepted_image_count(payload)
            yield ChatResponse(content="", tool_calls=calls or None, reported_model=reported,
                               finish_reason=finish, usage=_chat_usage(usage))
        except (httpx.HTTPError, KeyError, ValueError, IndexError, TypeError, AttributeError):
            raise GoBlocked("Go 流式回复异常，已停止，不会自动重发。") from None
