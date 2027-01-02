"""Explicit ChatGPT plan grants. Never read auth.json, export a token, or issue a model probe."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
import re
import time

from . import subscriptions
from .codex_server import CodexBlocked, server

PROVIDER = subscriptions.CODEX
NPM = "benchthread/codex-chatgpt"
MODEL = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}")
PERSONAL = {"plus", "pro", "prolite", "promax"}
GRANT_SECONDS = 24 * 3600


def _meters(snapshot):
    meters = {}
    for key in ("primary", "secondary"):
        entry = snapshot.get(key)
        if entry is None:
            continue
        used = entry.get("usedPercent")
        duration = entry.get("windowDurationMins")
        reset = entry.get("resetsAt")
        if (type(used) not in (int, float) or not 0 <= used <= 100 or
                type(duration) is not int or duration <= 0 or
                type(reset) is not int or not 0 < reset < 253402300800):
            raise CodexBlocked("Codex 额度窗口信息不完整。")
        meters[key] = {"percent": used, "minutes": duration,
                       "resetsAt": datetime.fromtimestamp(reset, timezone.utc).isoformat()}
    return meters


def _guard(plan, snapshot, meters):
    if plan not in PERSONAL or snapshot.get("planType") not in (None, plan):
        return "暂时只能核对个人 Plus 和 Pro 套餐。请检查当前 ChatGPT 工作区。"
    credits = snapshot.get("credits")
    if not isinstance(credits, dict) or credits.get("hasCredits") is not False or credits.get("unlimited") is not False:
        return "Codex 可能使用额外点数，或当前 CLI 未返回点数状态。为了避免额外消费，暂不启用。"
    amount = credits.get("balance")
    if amount is not None:
        try:
            if Decimal(str(amount)) != 0:
                return "Codex 有可用的额外点数，无法确保仅消耗套餐额度。"
        except InvalidOperation:
            return "无法确认 Codex 额外点数。"
    if (not meters or snapshot.get("rateLimitReachedType") or snapshot.get("spendControlReached")
            or any(item["percent"] >= 100 for item in meters.values())):
        return "无法确认可用的 Codex 订阅额度，请等重置后再试。"
    return ""


async def inspect_limits(client):
    reply = await client.call("account/read", {"refreshToken": False})
    account = reply.get("account") or {}
    if account.get("type") != "chatgpt":
        raise CodexBlocked("请先用 ChatGPT 登录官方 Codex CLI。不会使用 API Key 登录。")
    plan = str(account.get("planType") or "unknown")
    limits = await client.call("account/rateLimits/read", {})
    snapshot = limits.get("rateLimits") or {}
    routing = reply.get("workspaceRouting") or {}
    user = reply.get("userId") or account.get("email")
    account_id, routed = limits.get("accountId"), routing.get("chatgptAccountId")
    if account_id and routed and account_id != routed:
        raise CodexBlocked("Codex 登录和用量所属工作区不一致，请重新核对。")
    workspace = account_id or routed or account.get("workspaceName")
    if not all(isinstance(value, str) and value.strip() for value in (user, workspace)):
        raise CodexBlocked("无法核实 Codex 账号和工作区，请更新 CLI 后重试。")
    binding = sha256(json.dumps([user, workspace, plan]).encode()).hexdigest()
    meters = _meters(snapshot)
    barrier = _guard(plan, snapshot, meters)
    if limits.get("ordinaryUsageAllowed") is not True:
        barrier = barrier or "Codex 未确认可使用套餐内额度。请核对账户或更新 CLI 后重试。"
    masked = subscriptions.account_label(account.get("email"), account.get("workspaceName"))
    return {"workspace": binding, "plan": plan, "label": masked, "meters": meters, "blocked": barrier}


async def inspect_client(client):
    identity = await inspect_limits(client)
    catalog = {}
    cursor = None
    for _ in range(6):
        page = await client.call("model/list", {"includeHidden": False, "limit": 100, "cursor": cursor})
        for row in page.get("data") or []:
            name = row.get("model")
            if row.get("hidden") or not isinstance(name, str) or not MODEL.fullmatch(name):
                continue
            if row.get("modelSpecialty") or row.get("defaultServiceTier") not in (None, "", "default", "standard"):
                continue
            modalities = row.get("inputModalities")
            catalog[name] = {"name": name, "supports_images": isinstance(modalities, list) and "image" in modalities,
                             "efforts": [o["reasoningEffort"] for o in row.get("supportedReasoningEfforts") or []
                                         if isinstance(o, dict) and isinstance(o.get("reasoningEffort"), str)],
                             "default": row.get("isDefault") is True}
        cursor = page.get("nextCursor")
        if not cursor:
            break
    if not catalog:
        raise CodexBlocked("Codex 没有返回可用的标准模型。")
    return {**identity, "models": catalog}


async def inspect_account():
    try:
        async with asyncio.timeout(22):
            async with server() as client:
                return await inspect_client(client)
    except TimeoutError:
        raise CodexBlocked("读取 Codex 登录或额度超时，没有发起推理。") from None


@dataclass(frozen=True)
class Profile:
    workspace: str
    model: str
    spec: dict
    revision: str
    expires: float

    @property
    def ref(self):
        return PROVIDER + "/" + self.model

    def check(self, info):
        if current_profile() != self or time.time() >= self.expires:
            raise CodexBlocked("Codex 授权已变化或过期，请重新确认。")
        if info["workspace"] != self.workspace:
            raise CodexBlocked("Codex 账号或工作区已切换，请核对后重新授权。")
        if info["blocked"]:
            raise CodexBlocked(info["blocked"])
        spec = info["models"].get(self.model)
        if not spec or (self.spec.get("supports_images") and not spec.get("supports_images")):
            raise CodexBlocked("Codex 已无法使用当前模型或图片能力，请重新选择。")

    def apply(self, config):
        config["model"] = self.ref
        config["provider"] = {PROVIDER: {"npm": NPM, "name": "Codex · ChatGPT",
                                        "models": {self.model: dict(self.spec)},
                                        "options": {"codexRevision": self.revision}}}
        config["vision_model"] = self.ref if self.spec.get("supports_images") else ""
        # No embedding API and no independent classifier in a ChatGPT login.
        config["embeddings"] = {"enabled": False}
        for key in ("decision_model", "desktop_model_services", "desktop_embedding_default"):
            config.pop(key, None)


def parse_profile(data):
    try:
        value = Profile(**data)
        if (not MODEL.fullmatch(value.model) or value.spec["name"] != value.model
                or type(value.spec.get("supports_images")) is not bool
                or not re.fullmatch("[0-9a-f]{64}", value.workspace)
                or not re.fullmatch("[0-9a-f]{32}", value.revision)
                or type(value.expires) not in (float, int) or not 0 < value.expires <= time.time() + GRANT_SECONDS):
            raise ValueError
        return value
    except (ValueError, TypeError, KeyError, AttributeError):
        raise CodexBlocked("本机 Codex 订阅授权无效。") from None


def current_profile():
    state = subscriptions.read_state()
    if state["selected"] != PROVIDER:
        raise CodexBlocked("本机未授权使用 Codex 或已切换模型。")
    return parse_profile(state["grants"][PROVIDER].get("profile", {}))
