"""User-authorized inference with already running loopback servers. Never pull or start models."""
from __future__ import annotations

from contextlib import aclosing
import asyncio
from dataclasses import dataclass
from hashlib import sha256
import json
import re
from uuid import uuid4

import httpx

from . import subscriptions as sub
from .client_catalog import CLIENTS, LOCAL_ENDPOINTS as SERVICES
from .openai import OpenAIProvider

_NAME = re.compile(r"[\w][\w.:/@+-]{0,179}")


def _remote(row):
    return any(row.get(k) for k in ("remote_host", "remote_model", "remote", "cloud"))


def _models(kind, data):
    models = {}

    def add(name, signature, vision=False, context=None, tools=None):
        if (not isinstance(name, str) or not _NAME.fullmatch(name) or ".." in name
                or re.search(r"(?i)(?:^|[-:/])cloud(?:$|[-:/])", name) or tools is False):
            return
        spec = {"name": name, "supports_images": vision is True, "supports_tools": tools is True,
                "identity": sha256(json.dumps([name, signature], sort_keys=True).encode()).hexdigest()}
        if type(context) is int and context > 0:
            spec["context_window"] = context
        models[name] = spec

    for row in data.get("data" if kind == "local-llamacpp" else "models", []):
        if _remote(row):
            continue
        if kind == "local-ollama":
            if isinstance(row.get("digest"), str) and row["digest"] and row.get("size", 0) > 0:
                caps = row.get("capabilities")
                add(row.get("name") or row.get("model"), row["digest"],
                    "vision" in (caps or []), row.get("context_length"),
                    "tools" in caps if isinstance(caps, list) and caps else None)
        elif kind == "local-lmstudio" and row.get("type") == "llm":
            for instance in row.get("loaded_instances", []):
                caps = row.get("capabilities") or {}
                add(instance.get("id"), row.get("key"), caps.get("vision"),
                    (instance.get("config") or {}).get("context_length"), caps.get("trained_for_tool_use"))
        elif kind == "local-llamacpp":
            status = row.get("status")
            if isinstance(status, dict):
                status = status.get("value")
            meta = row.get("meta") or {}
            if (status == "loaded" or (not status and row.get("owned_by") == "llamacpp" and meta)):
                inputs = (row.get("architecture") or {}).get("input_modalities") or []
                caps = row.get("capabilities") or []
                # Training context (n_ctx_train) is not the current server window.
                add(row.get("id"), meta, "image" in inputs or "vision" in caps or row.get("vision") is True,
                    meta.get("n_ctx"), "tools" in caps or None)
    return models


async def _read(client, url, model=None):
    method, options = ("POST", {"json": {"model": model}}) if model else ("GET", {})
    async with client.stream(method, url, **options) as response:
        response.raise_for_status()
        data = bytearray()
        async for block in response.aiter_bytes():
            data.extend(block)
            if len(data) > 2_000_000:
                raise ValueError
    return json.loads(data)


async def _ollama_capabilities(client, base, data):
    # /api/ps reports resident model digests. /api/show reads metadata, never loads a model.
    safe = _models("local-ollama", data)
    for row in data["models"]:
        key = row.get("name") or row.get("model")
        if (key not in safe or row.get("capabilities") or _remote(row)
                or not row.get("digest") or row.get("size", 0) <= 0):
            continue
        details = await _read(client, base + "/api/show", key)
        if _remote(details):
            row["remote"] = True
        else:
            row["capabilities"] = details.get("capabilities") or []


async def inspect_local(kind):
    base, route = SERVICES[kind]
    try:
        async with asyncio.timeout(10), httpx.AsyncClient(timeout=4, trust_env=False, follow_redirects=False) as client:
            data = await _read(client, base + route)
            if kind == "local-ollama":
                await _ollama_capabilities(client, base, data)
            elif kind == "local-llamacpp" and len(data.get("data", [])) == 1:
                row = data["data"][0]
                # For a single, already loaded instance, GET /props has the actual slot size.
                # Never request model loading or submit a router selection.
                if row.get("owned_by") == "llamacpp" and not row.get("status") and not _remote(row):
                    try:
                        properties = await _read(client, base + "/props")
                    except httpx.HTTPStatusError as exc:
                        if exc.response.status_code not in (404, 405):
                            raise
                    else:
                        row["vision"] = (properties.get("modalities") or {}).get("vision")
                        if context := (properties.get("default_generation_settings") or {}).get("n_ctx"):
                            row["meta"] = {**(row.get("meta") or {}), "n_ctx": context}
        catalog = _models(kind, data)
    except (TimeoutError, httpx.HTTPError, KeyError, TypeError, ValueError, AttributeError):
        raise sub.SubscriptionBlocked(f"无法读取 {base} 上的模型。请检查本机服务及端口。") from None
    if not catalog:
        raise sub.SubscriptionBlocked("未找到已加载的本机模型。请先在客户端中加载一个支持工具的模型。")
    return {"workspace": kind, "plan": "本机", "label": base.removeprefix("http://"), "meters": {},
            "blocked": "", "chat": catalog, "embedding": {}, "decision": {}}


@dataclass(frozen=True)
class Profile:
    workspace: str
    model: str
    spec: dict
    revision: str

    @property
    def ref(self):
        return self.workspace + "/" + self.model

    def apply(self, config):
        config.update(model=self.ref, vision_model=self.ref if self.spec["supports_images"] else "",
                      embeddings={"enabled": False}, provider={self.workspace: {
                          "npm": "benchthread/loopback", "name": CLIENTS[self.workspace].name,
                          "models": {self.model: dict(self.spec)}, "options": {"localRevision": self.revision}}})
        for k in ("decision_model", "desktop_model_services", "desktop_embedding_default"):
            config.pop(k, None)


def parse_profile(kind, data):
    try:
        profile = Profile(**data)
        if (kind not in SERVICES or profile.workspace != kind or not _NAME.fullmatch(profile.model)
                or profile.spec["name"] != profile.model or type(profile.spec["supports_images"]) is not bool
                or not re.fullmatch("[0-9a-f]{64}", profile.spec["identity"])
                or not re.fullmatch("[0-9a-f]{32}", profile.revision)):
            raise ValueError
        return profile
    except (TypeError, ValueError, KeyError, AttributeError):
        raise sub.SubscriptionBlocked("本机模型授权无效，请重新授权。") from None


def current_profile():
    state = sub.read_state()
    kind = state["selected"]
    if kind not in SERVICES:
        raise sub.SubscriptionBlocked("本机模型未授权或已切换。")
    return parse_profile(kind, state["grants"][kind].get("profile", {}))


class LocalProvider(OpenAIProvider):
    """Keep the normal tool schema and stream decoder, with an isolated credential-free transport."""

    requires_verified_response = True

    def __init__(self, profile, *, session_id=None, timeout_seconds=None):
        self.profile = profile
        self.model_ref, self.provider_id = profile.ref, profile.workspace
        self.context_window = profile.spec.get("context_window")
        endpoint = SERVICES[profile.workspace][0] + "/v1"
        self._require_access()
        http = httpx.AsyncClient(trust_env=False, follow_redirects=False, event_hooks={"request": [self._check]})
        super().__init__(api_key="", base_url=endpoint, model=profile.model, timeout_seconds=timeout_seconds,
                         api_mode="chat_completions", session_id=session_id or uuid4().hex, http_client=http,
                         max_retries=0, use_env_key=False)

    @property
    def name(self):
        return self.provider_id

    def _require_access(self):
        if current_profile() != self.profile:
            raise sub.SubscriptionBlocked("授权已变更，未调用本机模型。")

    async def _check(self, request):
        base = SERVICES[self.provider_id][0]
        if (request.method != "POST" or str(request.url) != base + "/v1/chat/completions"
                or json.loads(request.content).get("model") != self.profile.model):
            raise sub.SubscriptionBlocked("仅能访问授权的本机端口和模型。")
        for key in list(request.headers):
            if key not in ("host", "accept", "content-type", "content-length", "accept-encoding", "user-agent"):
                del request.headers[key]
        self._require_access()

    async def _create_completion_with_image_fallback(self, request_kwargs, **_options):
        # Reject a changed catalog before the SDK can wrap it as a retryable connection error.
        if request_kwargs.get("model") != self.profile.model:
            raise sub.SubscriptionBlocked("只能调用已授权的本机模型。")
        if self._has_image_parts(request_kwargs["messages"]) and not self.profile.spec["supports_images"]:
            raise sub.SubscriptionBlocked("已选本机模型没有声明图片能力，请更换模型。")
        self._require_access()
        if (await inspect_local(self.provider_id))["chat"].get(self.profile.model) != self.profile.spec:
            raise sub.SubscriptionBlocked("本机模型已卸载或变更，请重新选择。")
        self._require_access()
        return await super()._create_completion_with_image_fallback(request_kwargs, allow_fallback=False)

    def _verify_reply(self, reply):
        self._require_access()
        if reply.reported_model and reply.reported_model != self.profile.model:
            raise sub.SubscriptionBlocked("本机服务返回了其他模型的结果，未执行工具。")
        return reply

    async def chat(self, *args, **kwargs):
        with sub.claim(self.profile):
            return self._verify_reply(await super().chat(*args, **kwargs))

    async def chat_stream(self, *args, **kwargs):
        with sub.claim(self.profile):
            async with aclosing(super().chat_stream(*args, **kwargs)) as parts:
                async for part in parts:
                    yield self._verify_reply(part)

    def clone(self):
        return type(self)(self.profile, session_id=self._session_id, timeout_seconds=self._timeout_seconds)
