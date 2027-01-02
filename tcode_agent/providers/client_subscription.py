"""Short-lived, desktop-only authorization for installed tool clients."""
from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import re
import time

from . import subscriptions as sub
from .client_acp import allowed_model, connect
from .client_catalog import CLIENTS
from .client_process import Blocked, Launch, capture, prepare

GRANT_SECONDS = 3600
CLAUDE_MODELS = ("sonnet", "opus", "haiku")
EMAIL = re.compile(r"[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}")
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def _digest(values):
    return sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def _read_metadata(path: Path) -> dict:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 1_000_000:
        raise Blocked("请先在 Gemini CLI 使用有效的 Google 组织账号登录。")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise Blocked("无法核对 Gemini CLI 配置。")
    return data


async def _identity(launch: Launch):
    """Only accessed after an explicit user action. Never open an OAuth/token store."""
    if not launch.official:
        return None
    if launch.kind == "claude":
        raw = json.loads(await capture(launch, launch.route.args, limit=32768))
        plan = str(raw.get("subscriptionType") or "").lower()
        if (raw.get("loggedIn") is not True or raw.get("authMethod") not in ("claude.ai", "claudeAi", "oauth")
                or raw.get("apiProvider") != "firstParty" or raw.get("apiKeySource") not in (None, "", "none")
                or raw.get("extraUsageEnabled") or plan not in ("pro", "max", "ultra")):
            raise Blocked("仅允许 Claude Code 本人订阅登录。请在官方客户端核对登录方式和额外用量。")
        email = raw.get("email")
        org = raw.get("orgId") or raw.get("organizationId")
        title = "Claude " + plan.capitalize()
    elif launch.kind == "cursor":
        status = ANSI.sub("", await capture(launch, ("--disable-auto-update", "status"), limit=32768))
        match = re.search(r"logged in as\s+([^\s]+)", status, re.I)
        if not match or re.search(r"api[-_ ]?key|logged out|not logged in|on-demand enabled", status, re.I):
            raise Blocked("请先在 Cursor CLI 登录并关闭按量付费。需要能显示登录身份的版本。")
        email, org, title = match[1], "", "Cursor"
    else:
        folder = launch.login_home / ".gemini"
        settings = _read_metadata(folder / "settings.json")
        auth = (settings.get("security") or {}).get("auth") or {}
        # The official CLI defaults to an API route if no explicit login was selected.
        if (auth.get("selectedType") != "oauth-personal" or auth.get("useExternal")
                or any((folder / f).exists() for f in (".env", ".env.local"))
                or settings.get("mcpServers") or settings.get("hooks")):
            raise Blocked("需要单独的 Google 登录，不能使用 API、网关、环境文件、外部工具或钩子。")
        email = _read_metadata(folder / "google_accounts.json").get("active")
        org, title = "", "Gemini CLI"
        if str(email).lower().endswith(("@gmail.com", "@googlemail.com")):
            raise Blocked("Gemini CLI 个人服务已停止。请核对组织资格，或单独连接 Antigravity。")
    if not isinstance(email, str) or not EMAIL.fullmatch(email):
        raise Blocked("客户端没有返回可核对的账号。请先在官方客户端完成登录。")
    return email, org, title


def _account(info):
    value = info.get("account") or {}
    if not isinstance(value, dict):
        return None
    return (value.get("email"), value.get("id"), value.get("plan")) if value.get("id") or value.get("email") else None


@asynccontextmanager
async def session(launch):
    identity = await _identity(launch)
    if launch.route.mode == "claude":
        # Official model aliases, not a live list of entitlements.
        models = {m: {"name": m, "supports_images": True, "default": m == "sonnet"} for m in CLAUDE_MODELS}
        yield None, _info(launch, identity, None, models, "claude-cli")
    else:
        async with connect(launch) as peer:
            models, agent, data = await peer.start(launch.kind if launch.official else "")
            if identity != await _identity(launch):
                raise Blocked("客户端账号已改变，请重新核对。")
            yield peer, _info(launch, identity, _account(data), models, agent)


def _info(launch, identity, session_account, models, agent):
    if identity and session_account and session_account[0] and (
            str(session_account[0]).strip().casefold() != identity[0].casefold()):
        raise Blocked("客户端会话与登录账号不一致，请在官方客户端核对后再连接。")
    who = identity or session_account
    title = identity[2] if identity else CLIENTS[launch.kind].name
    tag = sub.account_label(who[0]) if who else ""
    workspace = _digest([launch.stamp, str(launch.profile), str(launch.login_home) if launch.official else "",
                         agent, identity, session_account])
    return {"workspace": workspace, "plan": title, "label": tag or "客户端未提供账号",
            "meters": {}, "blocked": "", "chat": models, "embedding": {}, "decision": {},
            "launch_id": launch.stamp, "transport": "Claude Code CLI" if launch.route.mode == "claude" else "ACP"}


async def inspect_client(kind, launch_id):
    async with session(prepare(kind, launch_id)) as (_, info):
        return info


@dataclass(frozen=True)
class Profile:
    kind: str
    workspace: str
    model: str
    spec: dict
    revision: str
    expires: float
    launch_id: str

    @property
    def provider_id(self):
        return sub.provider_id(self.kind)

    @property
    def ref(self):
        return self.provider_id + "/" + self.model

    def check(self, info):
        if current_profile() != self or self.expires <= time.time():
            raise Blocked("客户端授权已变化或过期，请重新确认。")
        if info["workspace"] != self.workspace:
            raise Blocked("客户端账号、登录目录或程序已变化，请重新授权。")
        spec = info["chat"].get(self.model)
        if spec is None or self.spec["supports_images"] != spec["supports_images"]:
            raise Blocked("客户端模型或图片能力已变化，请重新核对。")
        if info["blocked"]:
            raise Blocked(info["blocked"])

    def apply(self, config):
        config.update(model=self.ref, vision_model=self.ref if self.spec["supports_images"] else "",
                      embeddings={"enabled": False}, provider={self.provider_id: {
                          "npm": "benchthread/client", "name": CLIENTS[self.kind].name,
                          "models": {self.model: dict(self.spec)}, "options": {"clientRevision": self.revision}}})
        for key in ("decision_model", "desktop_model_services", "desktop_embedding_default"):
            config.pop(key, None)


def parse_profile(kind, data):
    try:
        profile = Profile(kind=kind, **data)
        if (kind not in sub.CLIENTS or not allowed_model(profile.model)
                or profile.spec["name"] != profile.model or type(profile.spec["supports_images"]) is not bool
                or not re.fullmatch("[0-9a-f]{64}", profile.launch_id)
                or not re.fullmatch("[0-9a-f]{64}", profile.workspace)
                or not re.fullmatch("[0-9a-f]{32}", profile.revision)
                or type(profile.expires) not in (float, int) or not 0 < profile.expires <= time.time() + GRANT_SECONDS):
            raise ValueError
        return profile
    except (ValueError, TypeError, KeyError, AttributeError):
        raise Blocked("客户端授权无效，请重新授权。") from None


def current_profile():
    state = sub.read_state()
    kind = state["selected"]
    if kind not in sub.CLIENTS:
        raise Blocked("客户端未授权或已切换。")
    return parse_profile(kind, state["grants"][kind].get("profile", {}))
