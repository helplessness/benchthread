"""Host-authorized Go-only profile. Never resolve credentials from a project or an agent."""
from __future__ import annotations

import argparse
import asyncio
from contextlib import closing
from dataclasses import dataclass, field
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import time
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

from ..atomic_storage import atomic_write_json, file_transaction
from .base import ProviderRequestError
from . import subscriptions

PROVIDER = "opencode-go"
ORIGIN = "https://opencode.ai"
ROOT = ORIGIN + "/inference/go"
BASE_URL = ROOT + "/openai/v1"
METERS = ("rolling", "weekly", "monthly")
USER_AGENT = "BenchThread/1.0"
MODEL = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}")
CONFIRM_SECONDS = 24 * 60 * 60


class GoBlocked(subscriptions.SubscriptionBlocked):
    """Messages from here may be shown in settings. Never include upstream bodies or keys."""


class GoRateLimited(GoBlocked):
    """No inference accepted. Never use this for ambiguous transport errors."""


def profile_dir() -> Path | None:
    return subscriptions.directory()


def active() -> bool:
    return subscriptions.selected() == PROVIDER


def require_normal() -> None:
    if subscriptions.active():
        raise GoBlocked("当前使用订阅，已阻止其他模型。请在订阅与模型中切回我的模型。")


def login_database() -> Path:
    root = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    return Path(os.getenv("TCODE_GO_CLI_DB") or root / "opencode/opencode.db")


@dataclass(frozen=True)
class Login:
    account: str
    workspace: str
    key: str = field(repr=False)
    label: str = field(default="", repr=False, compare=False)


def _login() -> Login:
    """Read only the selected OpenCode credential. Leave token refresh and account switching to OpenCode."""
    label = ""
    try:
        if not subscriptions.desktop() and (key_file := os.getenv("TCODE_GO_KEY_FILE")):
            f = Path(key_file)
            if not f.is_absolute() or f.is_symlink() or not f.is_file() or f.stat().st_size > 8192:
                raise GoBlocked("Go 专用密钥文件无效")
            if os.name != "nt" and (f.stat().st_uid != os.getuid() or f.stat().st_mode & 0o077):
                raise GoBlocked("请将 Go 专用密钥文件设为仅当前用户可读")
            key = f.read_text(encoding="utf-8").strip()
            account = "key:" + key
            binding = account
        else:
            db = login_database()
            if not db.is_absolute() or db.is_symlink() or not db.is_file():
                raise GoBlocked("未找到本机 OpenCode V2 登录，请在 OpenCode 中连接 OpenCode 账户。")
            with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=2)) as con:
                con.execute("PRAGMA query_only = ON")
                rows = con.execute("""SELECT id, json_extract(value,'$.access'),json_extract(value,'$.expires'),
                    json_extract(value,'$.metadata.accountID'), json_extract(value,'$.metadata.orgID'),
                    json_extract(value,'$.metadata.server'),json_extract(value,'$.metadata.orgName'),
                    json_extract(value,'$.metadata.email')
                    FROM credential WHERE integration_id='opencode' AND active=1
                    AND json_extract(value,'$.type')='oauth' LIMIT 2""").fetchall()
            if len(rows) != 1:
                raise GoBlocked("需要一个已登录的 OpenCode 账户，请先在 OpenCode 中选择工作区。")
            identity, key, expires, user, org, server, org_name, email = rows[0]
            label = subscriptions.account_label(email, org_name)
            if (not all(isinstance(v, str) and v for v in (identity, user, org, server))
                    or urlsplit(server).scheme != "https" or urlsplit(server).netloc != "opencode.ai"):
                raise GoBlocked("未能核对 OpenCode 官方账户及工作区，请重新登录。")
            if not isinstance(expires, (float, int)) or expires <= (time.time() + 30) * 1000:
                raise GoBlocked("本机 OpenCode 授权已过期，请回到 OpenCode 续期后重试。")
            account = "cli:" + str(identity)
            binding = json.dumps([identity, user, org, server])
        if not isinstance(key, str) or not key or len(key) > 8192 or not re.fullmatch(r"[!-~]+", key):
            raise GoBlocked("OpenCode 授权无效")
        return Login(sha256(account.encode()).hexdigest(), sha256(binding.encode()).hexdigest(), key, label)
    except (OSError, sqlite3.Error, ValueError):
        raise GoBlocked("无法读取本机 OpenCode 账户，请检查登录状态和凭证存储版本。") from None


def _get(client: httpx.Client, path: str, key: str):
    from .go_metering import require_admission
    require_admission()
    if path not in (ROOT + "/v1/usage", ROOT + "/v1/models", ORIGIN + "/console/api/v2/budget-policies"):
        raise GoBlocked("Go 请求地址无效")
    try:
        headers = {"Authorization": "Bearer " + key, "User-Agent": USER_AGENT}
        try:
            response = client.get(path, headers=headers, timeout=8)
        except httpx.TransportError:
            # Only an idempotent read can be retried. Never replay inference.
            require_admission()
            response = client.get(path, headers=headers, timeout=8)
        if response.status_code == 429:
            raise GoRateLimited("Go 订阅检查已限流，未发送推理请求。")
        if response.status_code != 200:
            raise GoBlocked(f"Go 订阅检查失败（HTTP {response.status_code}），请检查登录、权限或套餐额度。")
        return response.json()
    except (httpx.HTTPError, ValueError):
        raise GoBlocked("无法核实 OpenCode Go 订阅，已暂停请求。") from None


def _check_budget(client: httpx.Client, key: str):
    _validate_budget(_get(client, ORIGIN + "/console/api/v2/budget-policies", key))


def _validate_budget(policies):
    for policy in policies if isinstance(policies, list) else ():
        if (not isinstance(policy, dict) or policy.get("audience") != {"mode": "workspace"}
                or policy.get("enabled", True) is not True or policy.get("disabled")
                or not isinstance(policy.get("rules"), list)):
            continue
        for rule in policy.get("rules") or ():
            if (isinstance(rule, dict) and rule.get("kind") == "budget"
                    and rule.get("enabled", True) is True and not rule.get("disabled")
                    and type(rule.get("limitDollars")) in (int, float) and rule["limitDollars"] == 0
                    and rule.get("scope") == "combined" and rule.get("period") in ("day", "month")
                    and rule.get("per", "set") == "set" and not rule.get("endsAt")
                    and rule.get("selector") in ({}, {"includeUnknownPrice": True}, {"includeUnknownPrice": False})):
                return
    raise GoBlocked("未查到覆盖整个工作区、全部支出的 $0 预算，已暂停。")


def meters(client: httpx.Client, key: str) -> dict:
    return _parse_meters(_get(client, ROOT + "/v1/usage", key))


def _parse_meters(data) -> dict:
    values = data.get("usage") if isinstance(data, dict) else None
    result = {}
    for name in METERS:
        item = values.get(name) if isinstance(values, dict) else None
        if (not isinstance(item, dict) or item.get("status") not in ("ok", "rate-limited")
                or type(item.get("percent")) is not int or not 0 <= item["percent"] <= 100
                or not isinstance(item.get("resetsAt"), str)):
            raise GoBlocked("Go 额度信息不完整，已暂停。")
        result[name] = {k: item[k] for k in ("status", "percent", "resetsAt")}
    return result


def available(usage: dict):
    for name, item in usage.items():
        if item["status"] != "ok" or item["percent"] >= 100:
            window = {"rolling": "5 小时", "weekly": "本周", "monthly": "本账期"}.get(name, "")
            raise GoRateLimited(f"Go {window}额度已用完，请等额度重置后再继续。")


def _catalog(data):
    result = {"chat": {}, "embedding": {}, "decision": {}}
    if not isinstance(data, dict) or not isinstance(data.get("data"), list):
        raise GoBlocked("无法核对 Go 订阅模型目录。")
    for row in data["data"]:
        name = row.get("id") if isinstance(row, dict) else None
        if not isinstance(name, str) or not MODEL.fullmatch(name) or name.endswith("-free"):
            continue
        go, kind = row.get("go"), row.get("type")
        if not isinstance(go, dict) or not isinstance(go.get("monthly_usage"), dict):
            continue
        # /usage does not identify the plan. Require explicit base Go
        # coverage rather than admitting a Plus-only or unpriced model.
        cap = go["monthly_usage"].get("go")
        if (type(cap) not in (int, float) or not 0 < cap < math.inf or go.get("unavailable_in_region")
                or not isinstance(kind, str) or kind not in result):
            continue
        caps = row.get("capabilities") or {}
        limit = row.get("limit") or {}
        modalities = row.get("modalities") or {}
        if not all(isinstance(v, dict) for v in (caps, limit, modalities)):
            continue
        tools, reasoning = caps.get("tools") or {}, caps.get("reasoning") or {}
        if not isinstance(tools, dict) or not isinstance(reasoning, dict):
            continue
        inputs, efforts = modalities.get("input") or [], reasoning.get("effort") or []
        if not isinstance(inputs, list) or not isinstance(efforts, list):
            continue
        # Embedding models can advertise zero generated text tokens.
        if any(type(limit[k]) is not int or limit[k] < minimum
               for k, minimum in (("context", 1), ("output", 0 if kind == "embedding" else 1))
               if limit.get(k) is not None):
            continue
        if kind == "embedding" and row.get("recommended_api") != "embeddings":
            continue
        if kind == "decision" and row.get("recommended_api") != "systemone":
            continue
        if kind == "chat" and (row.get("recommended_api") != "chat-completions"
                               or tools.get("supported") is not True):
            continue
        result[kind][name] = {
            "name": name,
            "supports_images": "image/png" in inputs,
            "context_window": limit.get("context"), "max_output_tokens": limit.get("output"),
            "temperature": caps.get("temperature") is True,
            "efforts": [v for v in efforts if isinstance(v, str)],
        }
    return result


def inspect_account():
    login = _login()
    with httpx.Client(timeout=12, trust_env=False, follow_redirects=False) as client:
        usage = meters(client, login.key)
        catalog = _catalog(_get(client, ROOT + "/v1/models", login.key))
    return login.workspace, usage, catalog


def prepare(model: str, *, balance_disabled: bool, embedding: str, decision: str, expected_account: str):
    binding, usage, catalog = inspect_account()
    login = _login()
    if login.workspace != binding or (expected_account and binding != expected_account):
        raise GoBlocked("OpenCode 账户已切换，请重新核对超额扣费设置。")
    if (model not in catalog["chat"] or (embedding and embedding not in catalog["embedding"])
            or (decision and decision not in catalog["decision"])):
        raise GoBlocked("所选模型不在此账户的 Go 可用目录内，或不支持所需协议和工具。")
    if not balance_disabled:
        with httpx.Client(timeout=12, trust_env=False, follow_redirects=False) as client:
            _check_budget(client, login.key)
    selection = dict(account=login.account, workspace=binding, model=model, spec=catalog["chat"][model],
                     embedding=embedding, decision=decision)
    return selection, usage


def connect(model: str, *, balance_disabled: bool = False, embedding: str = "", decision: str = "",
            expected_account: str = "") -> dict:
    directory = profile_dir()
    if subscriptions.desktop() or not directory or directory.is_symlink():
        raise GoBlocked("请从桌面设置连接，或显式指定独立的 TCODE_GO_PROFILE 目录。")
    selection, usage = prepare(model, balance_disabled=balance_disabled, embedding=embedding, decision=decision,
                               expected_account=expected_account)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / "profile.json"
    with file_transaction(path):
        revision = uuid4().hex
        if path.exists():
            previous = current_profile()
            if os.getenv("TCODE_GO_PROFILE") and (previous.account != selection["account"] or previous.workspace != selection["workspace"]):
                raise GoBlocked("此独立目录已绑定其他 OpenCode 工作区。请切回原工作区，或使用新的空目录。")
            if ((previous.balance_disabled_at is not None) == balance_disabled
                    and all(getattr(previous, k) == v for k, v in selection.items())):
                # Renewing the same cost protection must not revoke research grants.
                revision = previous.revision
            else:
                from .go_metering import audit
                status = audit(previous)
                if status["pending"] or status["sending"]:
                    raise GoBlocked("仍有进行中或未核实的 Go 请求，不可切换模型或工作区。")
        atomic_write_json(directory / "go-only", {"version": 1})
        atomic_write_json(path, {
            "version": 1, "revision": revision, **selection,
            "balance_disabled_at": time.time() if balance_disabled else None,
        })
    return usage


@dataclass(frozen=True)
class Profile:
    directory: Path
    revision: str
    account: str
    workspace: str
    balance_disabled_at: float | None = field(compare=False)
    model: str
    spec: dict
    embedding: str
    decision: str

    @property
    def ref(self):
        return PROVIDER + "/" + self.model

    def _authorized_key(self) -> str:
        current = current_profile()
        if current != self:
            raise GoBlocked("Go 配置已变更，请重新确认当前模型后继续。")
        login = _login()
        if login.account != self.account or login.workspace != self.workspace:
            raise GoBlocked("OpenCode 账户已切换，请重新连接，防止使用其他账户的额度。")
        if ((self.balance_disabled_at is None) != (current.balance_disabled_at is None)
                or (current.balance_disabled_at is not None
                    and not 0 <= time.time() - current.balance_disabled_at < CONFIRM_SECONDS)):
            raise GoBlocked("请重新确认此工作区的 Use balance 已关闭，再继续使用 Go。")
        return login.key

    def _check_model(self, catalog, kind):
        name = self.model if kind == "chat" else getattr(self, kind, "")
        spec = catalog.get(kind, {}).get(name)
        if not spec or (kind == "chat" and self.spec.get("supports_images") and not spec.get("supports_images")):
            raise GoBlocked("所选模型的 Go 订阅资格或能力已变更。请核对模型设置，未发送推理请求。")

    def preflight(self, client: httpx.Client | None = None, *, kind: str = "") -> tuple[str, dict]:
        if client is None:
            with httpx.Client(timeout=12, trust_env=False, follow_redirects=False) as owned:
                return self.preflight(owned, kind=kind)
        key = self._authorized_key()
        if self.balance_disabled_at is None:
            _check_budget(client, key)
        usage = meters(client, key)
        available(usage)
        if kind:
            self._check_model(_catalog(_get(client, ROOT + "/v1/models", key)), kind)
        return key, usage

    async def preflight_async(self, client: httpx.AsyncClient, *, kind: str = "chat") -> tuple[str, dict]:
        """Keep the verified TLS connection for the following one-shot POST."""
        key = await asyncio.to_thread(self._authorized_key)

        async def read(url):
            from .go_metering import require_admission
            require_admission()
            headers = {"Authorization": "Bearer " + key, "User-Agent": USER_AGENT}
            try:
                try:
                    response = await client.get(url, headers=headers, timeout=12)
                except httpx.TransportError:
                    require_admission()
                    response = await client.get(url, headers=headers, timeout=12)
                if response.status_code == 429:
                    raise GoRateLimited("Go 订阅检查已限流，未发送推理请求。")
                if response.status_code != 200:
                    raise GoBlocked(f"Go 订阅检查失败（HTTP {response.status_code}），未发送推理请求。")
                return response.json()
            except (httpx.HTTPError, ValueError):
                raise GoBlocked("无法核实 OpenCode Go 订阅，未发送推理请求。") from None

        if self.balance_disabled_at is None:
            _validate_budget(await read(ORIGIN + "/console/api/v2/budget-policies"))
        raw_usage, raw_models = await asyncio.gather(
            read(ROOT + "/v1/usage"), read(ROOT + "/v1/models"), return_exceptions=True,
        )
        for value in (raw_usage, raw_models):
            if isinstance(value, BaseException):
                raise value
        usage = _parse_meters(raw_usage)
        available(usage)
        self._check_model(_catalog(raw_models), kind)
        return key, usage

    def apply(self, config):
        config["provider"] = {PROVIDER: {
            "name": "OpenCode Go", "npm": "benchthread/opencode-go",
            "options": {"baseURL": BASE_URL, "goRevision": self.revision},
            "models": {self.model: dict(self.spec)},
        }}
        config["model"] = self.ref
        config["vision_model"] = self.ref if self.spec.get("supports_images") else ""
        config["embeddings"] = {"enabled": bool(self.embedding), "provider": PROVIDER, "model": self.embedding,
                                "options": {"baseURL": BASE_URL, "goRevision": self.revision,
                                            "modelRevision": self.embedding}}
        for name in ("desktop_model_services", "desktop_embedding_default", "decision_model"):
            config.pop(name, None)


def current_profile() -> Profile:
    if subscriptions.desktop():
        state = subscriptions.read_state()
        if state["selected"] != PROVIDER:
            raise GoBlocked("此任务的 OpenCode Go 授权已暂停或解除。请重新选择模型。")
        return parse_profile(state["grants"][PROVIDER].get("profile", {}))
    return parse_profile()


def parse_profile(data: dict | None = None) -> Profile:
    folder = profile_dir()
    try:
        if not folder or folder.is_symlink():
            raise ValueError
        path = folder / "profile.json"
        if path.is_symlink():
            raise ValueError
        raw = dict(data) if data is not None else json.loads(path.read_text(encoding="utf-8"))
        if raw.pop("version") != 1:
            raise ValueError
        profile = Profile(directory=folder, **raw)
        if (not MODEL.fullmatch(profile.model) or profile.spec["name"] != profile.model
                or not re.fullmatch("[0-9a-f]{64}", profile.account)
                or not re.fullmatch("[0-9a-f]{64}", profile.workspace)
                or (profile.balance_disabled_at is not None and type(profile.balance_disabled_at) not in (int, float))
                or any(name.endswith("-free") for name in (profile.model, profile.embedding, profile.decision))
                or (profile.embedding and not MODEL.fullmatch(profile.embedding))
                or (profile.decision and not MODEL.fullmatch(profile.decision))
                or not re.fullmatch("[0-9a-f]{32}", profile.revision)):
            raise ValueError
        return profile
    except (KeyError, ValueError, OSError, TypeError, AttributeError):
        raise GoBlocked("Go 订阅配置缺失或无效，已禁止使用其他模型。") from None


def main():
    parser = argparse.ArgumentParser(description="Host-only OpenCode Go setup. No model requests.")
    parser.add_argument("action", choices=("list", "connect", "status", "audit", "retire"))
    parser.add_argument("--request-id", help="Local request from audit, not a secret")
    parser.add_argument("--reviewed-usage", action="store_true",
                        help="I reviewed Console usage. Permanently quarantine this failed session without replay.")
    parser.add_argument("--interrupted-stream", action="store_true",
                        help="I confirmed that a chat stream was interrupted after HTTP 200 and before its receipt.")
    parser.add_argument("--model")
    parser.add_argument("--embedding", default="")
    parser.add_argument("--decision", default="")
    parser.add_argument("--confirm-balance-disabled", action="store_true",
                        help="You checked Use balance is OFF in this account. Confirmation expires in 24h.")
    args = parser.parse_args()
    try:
        if args.action in ("audit", "retire"):
            from .go_metering import audit, quarantine
            from .go_profile import current_profile as loaded_profile
            profile = loaded_profile()
            if args.action == "retire":
                if not args.reviewed_usage or not args.request_id:
                    parser.error("请先核对 Console，再指定 --request-id 和 --reviewed-usage。")
                quarantine(profile, args.request_id, interrupted_stream=args.interrupted_stream)
            print(json.dumps(audit(profile), indent=2))
            return
        if args.action == "list":
            _, usage, catalog = inspect_account()
            print(json.dumps({k: list(v) for k, v in catalog.items()}, indent=2))
        elif args.action == "connect":
            usage = connect(args.model, embedding=args.embedding, decision=args.decision,
                            balance_disabled=args.confirm_balance_disabled)
        else:
            profile = current_profile()
            _, usage = profile.preflight()
            print(profile.ref)
        print(json.dumps(usage, indent=2))
    except ProviderRequestError as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
