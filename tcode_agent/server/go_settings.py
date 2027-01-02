"""Native desktop consent. Only the desktop admin IPC can call these actions.

The first permission reads the account and limits once. The second grants inference
for that identity and model. A registry hit, an old login or a worktree never grants it.
"""
from __future__ import annotations

import asyncio
import copy
import re
import secrets
import sqlite3
import time
from contextlib import nullcontext
from uuid import uuid4

from fastapi import HTTPException

from ..atomic_storage import file_transaction
from ..config.manager import ConfigManager
from ..providers import codex_subscription as codex, go_profile as go, subscriptions as sub
from ..providers.client_catalog import discover
from ..providers.go_metering import audit, quarantine
from .state import ServerState

# Short-lived, one-use review tickets. The administrator channel is serialized by desktop_models.LOCK.
_reviews = {}
_REVIEW_SECONDS = 300


def _selection():
    """Compatibility view for web peers. Never include local clients, grant ids or login details."""
    if not go.active():
        return {"active": False, "source": sub.selected()}
    profile = go.current_profile()
    return {
        "active": True, "locked": not sub.desktop(),
        "model": profile.model, "vision": bool(profile.spec.get("supports_images")),
        "embedding": profile.embedding, "decision": profile.decision,
        "protection": "confirmation" if profile.balance_disabled_at is not None else "budget",
        "expires": (profile.balance_disabled_at + go.CONFIRM_SECONDS) if profile.balance_disabled_at else None,
    }


def _identity(kind, info):
    return dict(label=info.get("label", ""), plan=info["plan"], tag=info["workspace"][:8],
                meters=info["meters"], checked_at=time.time(), blocked=info.get("blocked", ""))


async def _inspect(kind, launch_id=None):
    if kind in sub.CLIENTS:
        from ..providers.client_subscription import inspect_client
        return await inspect_client(kind, launch_id)
    if kind in sub.LOCAL:
        from ..providers.local_subscription import inspect_local
        return await inspect_local(kind)
    if kind == sub.GO:
        workspace, usage, catalog = await asyncio.to_thread(go.inspect_account)
        block = ""
        try:
            go.available(usage)
        except go.GoRateLimited as exc:
            block = str(exc)
        login = await asyncio.to_thread(go._login)
        if login.workspace != workspace:
            raise sub.SubscriptionBlocked("OpenCode 登录已切换，请重新核对。")
        return {"workspace": workspace, "plan": "Go", "label": login.label,
                "meters": usage, "blocked": block, **catalog}
    info = await codex.inspect_account()
    return {**info, "chat": info["models"], "embedding": {}, "decision": {}}


async def _review(kind, state, launch_id=None):
    info = await _inspect(kind, launch_id)
    if not info["chat"]:
        raise sub.SubscriptionBlocked("没有符合套餐范围且支持原生工具的模型。")
    ticket = secrets.token_urlsafe(32)
    _reviews.clear()
    _reviews[ticket] = (time.monotonic() + _REVIEW_SECONDS, kind, state, info)
    old = state["grants"].get(kind, {}).get("profile", {})
    return {"review": {"id": kind, "ticket": ticket, **_identity(kind, info),
                       "changed": bool(old and old["workspace"] != info["workspace"]),
                       "models": {k: list(info[k]) for k in ("chat", "embedding", "decision")},
                       "recommended": next((n for n, v in info["chat"].items() if v.get("default")), ""),
                       "windows": {n: v["context_window"] for n, v in info["chat"].items() if v.get("context_window")},
                       "tools": [n for n, v in info["chat"].items() if kind not in sub.LOCAL or v.get("supports_tools")],
                       "vision": [n for n, v in info["chat"].items() if v.get("supports_images")]}}


def _grant_view(kind, grant):
    profile = grant["profile"]
    result = {k: grant[k] for k in ("label", "plan", "tag", "meters", "checked_at", "blocked")}
    unavailable = grant.get("unavailable", False)
    result["choices"] = grant.get("choices", [])
    if kind == sub.GO:
        p = go.parse_profile(profile)
        result.update(embedding=p.embedding, decision=p.decision, audit=audit(p),
                      auxiliary=grant.get("auxiliary"),
                      protection="confirmation" if p.balance_disabled_at is not None else "budget",
                      expires=p.balance_disabled_at + go.CONFIRM_SECONDS if p.balance_disabled_at is not None else None)
    elif kind in sub.LOCAL:
        from ..providers.local_subscription import parse_profile
        p = parse_profile(kind, profile)
        result.update(protection="local", expires=None)
    elif kind in sub.CLIENTS:
        from ..providers.client_subscription import parse_profile
        p = parse_profile(kind, profile)
        from ..providers.client_metering import snapshot
        meters, blocked = snapshot(p)
        if blocked:  # A billing/limit block takes precedence over a removed model.
            unavailable = False
        result.update(protection="client", expires=p.expires, transport=grant.get("transport", "ACP"),
                      meters=meters, blocked=blocked or result["blocked"])
    else:
        p = codex.parse_profile(profile)
        result.update(protection="included", expires=p.expires)
    return dict(result, unavailable=unavailable, id=kind, model=p.model,
                window=p.spec.get("context_window"), vision=bool(p.spec.get("supports_images")),
                tools=kind not in sub.LOCAL or bool(p.spec.get("supports_tools")),
                efforts=[e for e in p.spec.get("efforts", ()) if e in ("minimal", "low", "medium", "high")])


def _view(state):
    from .desktop_models import settings_view
    from .config_files import _load_tcode_config
    chosen = state["selected"]
    grants = {k: _grant_view(k, v) for k, v in state["grants"].items()}
    clients = discover(adapters=state.get("adapters", {}))
    for item in clients:
        if item.get("launch_id") and (item["id"] not in ("claude", "cursor", "gemini")
                                      or item["command"].startswith("benchthread-")):
            from ..providers.client_process import profile_path
            item["profile"] = str(profile_path(item["id"]))
    details = {"clients": clients, "selected": chosen, "grants": grants, "revision": state.get("revision", "")}
    if not chosen:
        return {**settings_view(_load_tcode_config(ServerState.get_workdir())), "subscriptions": details}
    current = grants.get(chosen, {})
    return {"subscriptions": details, "services": [], "default_chat": sub.current_profile().ref,
            "default_embedding": current.get("embedding", ""), "default_decision": current.get("decision", ""),
            "embedding_local_only": False, "embedding_enabled": bool(current.get("embedding"))}


def _fields(payload, allowed):
    if (set(payload) - {"action", "source", "revision", *allowed}
            or any(not isinstance(v, str) and type(v) is not bool for v in payload.values())):
        raise sub.SubscriptionBlocked("授权参数无效。请在桌面重新选择。")


async def _authorize(kind, state, payload):
    if kind in sub.CLIENTS:
        _fields(payload, ("ticket", "allow_inference", "model", "included_only"))
    else:
        _fields(payload, ("ticket", "allow_inference", "model", "embedding", "decision", "balance_disabled"))
    saved = _reviews.pop(payload.get("ticket"), None)
    if (not saved or saved[0] < time.monotonic() or saved[1] != kind or saved[2] != state
            or payload.get("allow_inference") is not True):
        raise sub.SubscriptionBlocked("需要重新读取并核对当前登录，然后明确授权调用。")
    info = saved[3]
    model, embedding, decision = (payload.get(k, "") for k in ("model", "embedding", "decision"))
    if (info["blocked"] or model not in info["chat"] or (embedding and embedding not in info["embedding"])
            or (decision and decision not in info["decision"])):
        raise sub.SubscriptionBlocked(info["blocked"] or "请从本次核对的模型目录中选择。")
    previous = state["grants"].get(kind, {}).get("profile", {})
    if kind == sub.GO:
        confirm = payload.get("balance_disabled")
        if type(confirm) is not bool:
            raise sub.SubscriptionBlocked("请先核对超额计费保护。")
        selection, usage = await asyncio.to_thread(
            go.prepare, model, balance_disabled=confirm, embedding=embedding, decision=decision,
            expected_account=info["workspace"],
        )
        go.available(usage)
        if selection["spec"] != info["chat"][model]:
            raise sub.SubscriptionBlocked("模型能力已变化，请重新选择。")
        info["meters"] = usage
        # Renew only the same active binding so approved Go research jobs can resume.
        renewing = (state["selected"] == kind and all(previous.get(k) == v for k, v in selection.items())
                    and (previous.get("balance_disabled_at") is not None) == confirm)
        revision = previous["revision"] if renewing else uuid4().hex
        profile = dict(version=1, **selection, revision=revision,
                       balance_disabled_at=time.time() if confirm else None)
        go.parse_profile(profile)
    elif kind in sub.LOCAL:
        from ..providers.local_subscription import parse_profile
        current = await _inspect(kind)
        if current["chat"].get(model) != info["chat"][model]:
            raise sub.SubscriptionBlocked("本机模型已变更，请重新选择。")
        profile = dict(workspace=kind, model=model, spec=current["chat"][model], revision=uuid4().hex)
        parse_profile(kind, profile)
    elif kind in sub.CLIENTS:
        from ..providers.client_subscription import GRANT_SECONDS, parse_profile
        if payload.get("included_only") is not True:
            raise sub.SubscriptionBlocked("请在客户端核实订阅、额外付费和工具权限。")
        current = await _inspect(kind, info["launch_id"])
        if current["workspace"] != info["workspace"] or current["chat"].get(model) != info["chat"][model]:
            raise sub.SubscriptionBlocked("客户端、账号或可选模型已变化，请重新核对。")
        info = current
        profile = dict(workspace=info["workspace"], model=model, spec=info["chat"][model],
                       revision=uuid4().hex, expires=time.time() + GRANT_SECONDS, launch_id=info["launch_id"])
        parse_profile(kind, profile)
    else:
        if "balance_disabled" in payload or embedding or decision:
            raise sub.SubscriptionBlocked("Codex 授权不接受其他服务的参数。")
        current = await _inspect(kind)
        if (current["workspace"] != info["workspace"] or current["chat"].get(model) != info["chat"][model]):
            raise sub.SubscriptionBlocked("ChatGPT 登录、工作区或模型已变化，请重新核对。")
        if current["blocked"]:
            raise sub.SubscriptionBlocked(current["blocked"])
        info = current
        profile = dict(workspace=info["workspace"], model=model, spec=info["chat"][model],
                       revision=uuid4().hex, expires=time.time() + codex.GRANT_SECONDS)
        codex.parse_profile(profile)
    return {"profile": profile, **_catalog_view(kind, info), "transport": info.get("transport", ""),
            **_identity(kind, info)}


async def _refresh(kind, grant, selecting):
    profile = grant["profile"]
    _current(kind, grant)
    info = await _inspect(kind, profile.get("launch_id"))
    if info["workspace"] != profile["workspace"]:
        raise sub.SubscriptionBlocked("客户端登录或工作区已改变。请重新授权，或解除旧绑定。")
    grant.update(**_catalog_view(kind, info), **_identity(kind, info))
    spec = info["chat"].get(profile["model"])
    if not spec or (kind in sub.LOCAL and spec != profile["spec"]) or (profile["spec"].get("supports_images") and not spec.get("supports_images")):
        if not grant["blocked"]:
            grant["unavailable"] = True
            grant["blocked"] = "所选模型或图片能力已不可用，请切换模型。"
    if selecting:
        view = await asyncio.to_thread(_grant_view, kind, grant)
        if view["expires"] and view["expires"] <= time.time():
            raise sub.SubscriptionBlocked("授权已过期，请重新确认。")
        if view["blocked"]:
            raise sub.SubscriptionBlocked(view["blocked"])
        if kind == sub.GO and profile["balance_disabled_at"] is None:
            await asyncio.to_thread(go.prepare, profile["model"], balance_disabled=False,
                                    embedding=profile["embedding"], decision=profile["decision"],
                                    expected_account=profile["workspace"])
        # Old cached turns cannot become valid again when switching back.
        profile["revision"] = uuid4().hex


def _catalog_view(kind, info):
    # Public names and capabilities only. A cached entry never authorizes a request.
    choices = [dict(id=model, vision=bool(spec.get("supports_images")), window=spec.get("context_window"))
               for model, spec in info["chat"].items()]
    view = dict(choices=choices, unavailable=False)
    if kind == sub.GO:
        view["auxiliary"] = {k: list(info[k]) for k in ("embedding", "decision")}
    return view


def _current(kind, grant):
    view = _grant_view(kind, grant)
    if view.get("expires") and view["expires"] <= time.time():
        raise sub.SubscriptionBlocked("授权已过期，请重新确认。")
    return view


async def _switch(kind, grant, model, auxiliary=None):
    """Explicit local choice on the SAME live binding. Never renew a fee confirmation."""
    view = _current(kind, grant)
    old = grant["profile"]
    if auxiliary is not None:
        # A separate explicit choice cannot silently replace the chat model or extend consent.
        if kind != sub.GO or any(not isinstance(v, str) for v in auxiliary.values()):
            raise sub.SubscriptionBlocked("请选择同一 Go 套餐内的辅助模型。")
        if all(old[k] == v for k, v in auxiliary.items()):
            raise sub.SubscriptionBlocked("辅助模型设置没有变化。")
        model = old["model"]
    elif not isinstance(model, str) or not model or model == old["model"]:
        raise sub.SubscriptionBlocked("请选择不同的模型。")
    if view.get("audit", {}).get("pending"):
        raise sub.SubscriptionBlocked("请先在订阅设置处理未完成的回执。")
    info = await _inspect(kind, old.get("launch_id"))
    spec = info["chat"].get(model)
    if info["workspace"] != old["workspace"] or not spec or info["blocked"]:
        raise sub.SubscriptionBlocked(info["blocked"] or "登录或可用模型发生变化，请刷新后重新选择。")
    profile = dict(old, model=model, spec=spec, revision=uuid4().hex)
    if kind == sub.GO:
        if auxiliary is not None:
            if spec != old["spec"] or any(v and v not in info[k] for k, v in auxiliary.items()):
                raise sub.SubscriptionBlocked("可用模型已变化，请刷新后重新选择。")
            profile.update(auxiliary)
        selection, usage = await asyncio.to_thread(
            go.prepare, model, balance_disabled=old["balance_disabled_at"] is not None,
            embedding=profile["embedding"], decision=profile["decision"], expected_account=old["workspace"])
        go.available(usage)
        if selection["account"] != old["account"] or selection["spec"] != spec:
            raise sub.SubscriptionBlocked("OpenCode 账号或模型已更改，保留原有选择。")
        info["meters"] = usage
    target = _current(kind, {**grant, "profile": profile, "blocked": ""})
    if target["blocked"]:
        raise sub.SubscriptionBlocked(target["blocked"])
    grant.update(profile=profile, **_catalog_view(kind, info), **_identity(kind, info))


async def _live(kind, grant):
    """Read-only composer refresh. No grant replacement, ticket revocation or model prompt."""
    _current(kind, grant)
    await _refresh(kind, grant, False)
    return _current(kind, grant)


def _busy(state):
    if sub.busy() or any(ServerState._running.values()):
        raise sub.SubscriptionBlocked("请先停止正在运行的任务，或等任务结束后再切换。")
    if state["selected"] == sub.GO:
        status = audit(go.current_profile())
        if status["sending"] > sum(item["status"] == "sending" for item in status["pending"]):
            raise sub.SubscriptionBlocked("还有 Go 请求正在发送，请等回执返回后再切换。")


def _commit(before, after, action, stage=None):
    folder = sub.directory()
    folder.mkdir(parents=True, mode=0o700, exist_ok=True)
    with file_transaction(folder / "profile.json"):
        if before != sub.read_state():
            raise sub.SubscriptionBlocked("订阅状态已更新，请刷新页面后重试。")
        if action not in ("subscription_refresh", "subscription_revoke"):
            _busy(before)
        # An explicit switch to a site has two stores. Stage the exact
        # session choice under the same grant lock. Roll it back if saving
        # the profile fails and restore the grant on a failed SQLite commit.
        published = False
        try:
            with stage() if stage else nullcontext():
                after["revision"] = uuid4().hex
                sub.write_state(after)
                published = True
        except Exception:
            if published:
                sub.write_state(before)
            raise


async def _checked(operation):
    # Leave time for the native IPC response (30 s). A timed-out identity or
    # permission check must not continue to a late grant behind the dialog.
    try:
        async with asyncio.timeout(24):
            return await operation
    except TimeoutError:
        raise sub.SubscriptionBlocked("核对超时，授权没有改变。请检查客户端和网络后重试。") from None


async def desktop_subscription_settings(payload, *, actor=None):
    try:
        if not sub.desktop() or not sub.directory():
            raise sub.SubscriptionBlocked("仅本机桌面可管理订阅。")
        action, kind = payload.get("action"), payload.get("source")
        before = sub.read_state()
        if action == "list":
            return await asyncio.to_thread(_view, before)
        if payload.get("revision", "") != before.get("revision", ""):
            raise sub.SubscriptionBlocked("页面已过期，请刷新并重新确认。")
        if action in ("subscription_site_catalog", "subscription_site_select"):
            from .desktop_inference import subscription_catalog
            if not actor or not before["selected"]:
                raise sub.SubscriptionBlocked("模型来源已变化，请重新选择。")
            selecting = action == "subscription_site_select"
            if selecting:
                _busy(before)
            result = await _checked(subscription_catalog(
                actor, {key: value for key, value in payload.items() if key != "action"}, selecting=selecting))
            if not selecting:
                return {"site_catalog": result, "revision": before["revision"]}
            after = {**before, "selected": ""}
            await asyncio.to_thread(_commit, before, after, action, result)
            _reviews.clear()
            ConfigManager.reload(ServerState.get_workdir())
            return {**await asyncio.to_thread(_view, after), "site_ref": payload["ref"]}
        if not (kind in sub.KINDS or (kind == "" and action == "subscription_select")):
            raise sub.SubscriptionBlocked("此客户端尚未开放订阅调用。")
        if action == "subscription_inspect":
            if kind in sub.CLIENTS:
                _fields(payload, ("allow_read", "launch_id", "allow_launch"))
                if payload.get("allow_launch") is not True or not payload.get("launch_id"):
                    raise sub.SubscriptionBlocked("请明确允许启动所列本机客户端。")
            else:
                _fields(payload, ("allow_read",))
            if payload.get("allow_read") is not True:
                raise sub.SubscriptionBlocked("需要本次读取账号与额度的许可。")
            return await _checked(_review(kind, before, payload.get("launch_id")))
        if action == "subscription_live" and kind == before["selected"]:
            _fields(payload, ())
            return {"active_grant": await _checked(_live(kind, copy.deepcopy(before["grants"][kind]))),
                    "revision": before.get("revision", "")}
        if action == "subscription_go_retire" and kind == before["selected"] == sub.GO:
            _fields(payload, ("request_id", "reviewed_usage", "interrupted_stream"))
            if (payload.get("reviewed_usage") is not True or type(payload.get("interrupted_stream")) is not bool
                    or not isinstance(payload.get("request_id"), str)
                    or not re.fullmatch("[0-9a-f]{32}", payload["request_id"])):
                raise sub.SubscriptionBlocked("请核对控制台用量，再确认隔离指定的中断请求。")
            profile = go.parse_profile(before["grants"][kind]["profile"])
            await asyncio.to_thread(quarantine, profile, payload["request_id"],
                                    interrupted_stream=payload["interrupted_stream"])
            return await asyncio.to_thread(_view, sub.read_state())
        after = copy.deepcopy(before)
        grants = after["grants"]
        stage = None
        if action in ("subscription_register_adapter", "subscription_forget_adapter"):
            from ..providers.client_routes import PICKABLE, adapter_file
            register = action == "subscription_register_adapter"
            _fields(payload, ("file",) if register else ("confirm",))
            adapters = after.setdefault("adapters", {})
            if kind not in PICKABLE or kind in grants:
                raise sub.SubscriptionBlocked("只有未绑定且需配套程序的来源可以更改适配器。")
            if register:
                if kind in adapters or not any(item["id"] == kind and item.get("adapter_pick")
                                               for item in discover(adapters=adapters)):
                    raise sub.SubscriptionBlocked("已有适配器或程序已更改，请重新检测。")
                adapters[kind] = adapter_file(kind, payload.get("file"), ServerState.get_workdir())
            elif payload.get("confirm") is True and kind in adapters:
                del adapters[kind]
            else:
                raise sub.SubscriptionBlocked("请明确选择要移除的适配器。")
        elif action == "subscription_authorize":
            grants[kind] = await _checked(_authorize(kind, before, payload))
            after["selected"] = kind
        elif action == "subscription_switch" and kind == before["selected"]:
            auxiliary = None
            if kind == sub.GO and "model" not in payload:
                _fields(payload, ("embedding", "decision", "confirm"))
                auxiliary = {k: payload.get(k) for k in ("embedding", "decision")}
            else:
                _fields(payload, ("model", "confirm"))
            if payload.get("confirm") is not True:
                raise sub.SubscriptionBlocked("需要明确选择新模型。")
            _busy(before)
            await _checked(_switch(kind, grants[kind], payload.get("model"), auxiliary))
        elif action == "subscription_revoke" and kind in grants:
            _fields(payload, ("confirm",))
            if payload.get("confirm") is not True:
                raise sub.SubscriptionBlocked("请确认解除本机绑定。")
            del grants[kind]
            if before["selected"] == kind:
                # Do not silently expose configured paid providers after revocation.
                after["selected"] = sub.PAUSED
        elif action == "subscription_select":
            _fields(payload, ("confirm",) if kind else ("confirm", "workspace_id", "session_id"))
            if payload.get("confirm") is not True or (kind and kind not in grants):
                raise sub.SubscriptionBlocked("请明确选择已授权的模型来源。")
            if kind:
                await _checked(_refresh(kind, grants[kind], True))
            elif "session_id" in payload or "workspace_id" in payload:
                from .desktop_inference import restore_personal
                if not before["selected"] or not actor:
                    raise sub.SubscriptionBlocked("模型来源已变化，请重新选择。")
                stage = await _checked(restore_personal(actor, {
                    "workspace_id": payload["workspace_id"], "session_id": payload["session_id"],
                }))
            after["selected"] = kind
        elif action == "subscription_refresh" and kind in grants:
            _fields(payload, ())
            await _checked(_refresh(kind, grants[kind], False))
        else:
            raise sub.SubscriptionBlocked("无法执行此操作，请刷新当前授权状态。")
        await asyncio.to_thread(_commit, before, after, action, stage)
        _reviews.clear()
        if action not in ("subscription_register_adapter", "subscription_forget_adapter"):
            ConfigManager.reload(ServerState.get_workdir())
        return await asyncio.to_thread(_view, after)
    except sub.SubscriptionBlocked as exc:
        raise HTTPException(409, str(exc)) from None
    except (OSError, ValueError, TypeError, KeyError, AttributeError, sqlite3.Error):
        raise HTTPException(409, "无法核对本机授权，请检查登录、订阅和本机设置。") from None
