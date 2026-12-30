"""Site-admin MCPs. The regular mcp.json is the only source of saved settings.

The site owns the credential. A member gets a checked target through the
existing Job Protocol, never an unrestricted client to the underlying tools.
"""
from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path
from uuid import uuid4

from fastapi import HTTPException

from ...maintenance.runtime import current
from ...mcp.site_targets import same_service
from ...providers.site_transport import mcp_endpoint
from ..server_discovery import configured
from .catalog import MAX_TARGETS, Rejected, Target, _entry, _read, discovery_seconds, require
from .tool_policy import edit_policies, identities


def registry() -> Path | None:
    path = os.getenv("TCODE_MCP_CONFIG")
    return Path(path) if path and configured() else None


def available():
    service = getattr(current(), "compute", None)
    return bool(registry() and service and service.enabled and not service.paused)


def managed(config):
    return {name: row for name, row in config.items() if isinstance(row, dict)
            and ("site_async" in row or "site_direct" in row)}


def read(path):
    if not path.exists() and not path.is_symlink():
        return {}
    data = _read(path)
    require(isinstance(data, dict))
    if managed(data) and os.name == "posix":
        require(not path.stat().st_mode & 0o077)
    return data


def _token(row):
    auth = row["headers"]["Authorization"]
    require(isinstance(auth, str) and re.fullmatch(r"Bearer [!-~]{32,512}", auth))
    return auth[7:]


def _compile(name, row):
    from ..job_protocol import tool_descriptions

    settings = row["site_async"]
    raw = settings["declaration"]
    require(raw["server"] == name and raw["version"] == 1 and type(raw["version"]) is int)
    require(row["invocation_mode"] == "async" and row["transport"] == "streamable-http")
    # Same SDK declaration validator, frozen method map and file contract as
    # operator-provisioned installations. The MCP cannot choose its own URL.
    endpoint = dict(transport="streamable-http", urlConfig="station_url", bearerTokenConfig="station_key")
    tools = raw["tools"]
    require(isinstance(tools, list) and 0 < len(tools) <= 100)
    target = dict(id="mcp", connection=endpoint, execution=raw["execution"], tools=tools)
    declaration = dict(version=1, targets=[target])
    ids = identities(name, settings)
    descriptions = tool_descriptions(raw)
    for tool in tools:
        method = tool["name"]
        key = ids[method]
        policy = settings.get("policies", {}).get(method, {})
        mapping = dict(id=key, instance=name, plugin_target="mcp", tool=method, url=row["url"],
                       label=raw.get("label", method) if len(tools) == 1 else method,
                       members=settings["members"], revision=settings["revision"],
                       enabled=row["enabled"] is True, external=False)
        if "output_budget" in policy:
            require(tool["output"]["contract"] == "artifact-bundle-v1")
            mapping["output_budget"] = policy["output_budget"]
        mapping["paused"] = policy.get("paused", False)
        require(type(mapping["paused"]) is bool)
        if "app_generation" in policy:
            require(re.fullmatch(r"[a-f0-9]{32}", policy["app_generation"]))
            mapping.update(integrations=True, app_generation=policy["app_generation"])
        compiled = _entry(mapping, declaration=declaration, bearer=_token(row))
        if method in descriptions:
            compiled.info["description"] = descriptions[method]
        if key != name:
            compiled.info["server"] = name
        yield compiled


def _readers(name, row):
    yield from _compile(name, row)
    settings = row["site_async"]
    active = {tool["name"] for tool in settings["declaration"]["tools"]}
    for method, key in identities(name, settings).items():
        if method not in active:
            # Never supply a transport, token or live contract for retired methods.
            yield Target(dict(target_id=key, tool=method, server=name, external=False), {"url": row["url"]},
                         dict(enabled=False, retired=True, members=settings["members"]))


def _by_id(name, row):
    if row is None:
        return {}
    try:
        return {t.info["target_id"]: t for t in _readers(name, row)}
    except (Rejected, ValueError, TypeError, KeyError):
        raise HTTPException(409, "工具声明有冲突，原配置已保留") from None


def entries(path):
    for name, row in managed(read(path)).items():
        if "site_async" in row:
            yield from _readers(name, row)


def station_url(url):
    try:
        return mcp_endpoint(url)
    except ValueError:
        raise HTTPException(400, "请填写远程 HTTPS 服务地址或同机回环地址，内网地址需由部署者授权") from None


async def _discover(name, row):
    from ..job_protocol import _client, read_async_declaration
    from .gateway import verify_methods

    # Discovery and subsequent dispatch share the same checked transport.
    url = station_url(row["url"])
    try:
        async with asyncio.timeout(discovery_seconds(url)):
            timeout = discovery_seconds(url, per_call=True)
            async with _client(dict(url=url, token=_token(row)), timeout=timeout, station=True) as client:
                raw = await read_async_declaration(client)
                require(raw.get("server") == name)
                row["site_async"]["declaration"] = raw
                targets = list(_compile(name, row))
                verify_methods(targets[0].mapping, await client.list_tools())
                return targets
    except Exception:
        raise HTTPException(502, "无法验证异步 MCP，请检查服务名称、地址、令牌和发布的工具。未提交任务。") from None


def _check_owner(user, old):
    if not available():
        raise HTTPException(403, "站点尚未启用异步 MCP")
    if old and user.tenant_id not in old.get("site_async", {}).get("members", {}):
        raise HTTPException(403, "仅可管理当前空间的站点 MCP")


async def check(name, row, user):
    _check_owner(user, row)
    if not row.get("enabled"):
        raise HTTPException(409, "请先启用此服务")
    saved = row["site_async"]["declaration"]
    targets = await _discover(name, row)
    if row["site_async"]["declaration"] != saved:
        raise HTTPException(409, "服务发布的工具已更新，请检查后重新保存")
    return {"tools": [target.info["tool"] for target in targets], "check": "published_jobs"}


def _members(user, selected):
    from ..auth import list_shareable_tenant_members
    if selected != ["*"]:
        active = list_shareable_tenant_members(actor_user_id=user.user_id, tenant_id=user.tenant_id)
        allowed = {row["user_id"] for row in active}
        if not (isinstance(selected, list) and selected and all(isinstance(v, str) and v in allowed for v in selected)):
            raise HTTPException(400, "请选择当前空间的有效成员")
    return {user.tenant_id: sorted(set(selected))}


async def prepare(name, payload, config, user):
    """Discovery is read-only. No change is made until this succeeds."""
    old = config.get(name)
    _check_owner(user, old)
    if name in config and (not old or payload.get("create_only")):
        raise HTTPException(409, "该服务已存在，请编辑已有配置")
    if set(payload) - {"site_async", "url", "token", "members", "enabled", "create_only", "tool_policies", "policy_version"}:
        raise HTTPException(400, "站点 MCP 不能覆盖执行命令、文件规则或请求头")
    if payload.get("site_async") is not True or not isinstance(payload.get("enabled"), bool):
        raise HTTPException(400, "请使用站点 MCP 设置")
    url = str(payload.get("url") or "").strip()
    if not old or old["url"] != url:
        station_url(url)
    token = payload.get("token")
    if not token and old and url == old["url"]:
        token = _token(old)
    if not isinstance(token, str) or not re.fullmatch(r"[!-~]{32,512}", token):
        raise HTTPException(400, "请填写服务令牌，修改地址后需重新输入")
    if any(key != name and isinstance(row, dict) and
           (key.lower() == name.lower() or same_service(row.get("url"), url)) for key, row in config.items()):
        raise HTTPException(409, "该服务名称或地址已使用")
    site = dict(revision=uuid4().hex, members=_members(user, payload.get("members")))
    row = dict(url=url, transport="streamable-http", enabled=payload["enabled"], invocation_mode="async",
               headers={"Authorization": "Bearer " + token}, site_async=site)
    editing = "tool_policies" in payload or "policy_version" in payload
    if old:
        prior = old["site_async"]
        site["tool_ids"] = identities(name, prior)
        site["members"] = {**prior["members"], **site["members"]}
        same = old["url"] == url and old["headers"] == row["headers"]
        if same:
            site["revision"] = prior["revision"]
        if not same and (editing or not row["enabled"]):
            raise HTTPException(409, "更换连接时请单独验证并保存，再设置工具权限")
        policies = edit_policies(old, payload) if editing else prior.get("policies", {})
        if same and (not row["enabled"] or old["enabled"] and (editing or site["members"] != prior["members"])):
            # Pausing admissions / revocation must work while the worker is offline.
            site["declaration"] = prior["declaration"]
        else:
            await _discover(name, row)
        prior_tools = {tool["name"]: tool for tool in prior["declaration"]["tools"]}
        # Retain a restrictive budget across a temporary disappearance, not an
        # application grant. Old configurations may only have the ID mapping.
        kept = {method: {"output_budget": policy["output_budget"], "paused": True}
                for method, policy in policies.items()
                if method in site["tool_ids"] and "output_budget" in policy}
        for tool in site["declaration"]["tools"]:
            method = tool["name"]
            kept.pop(method, None)
            policy = dict(policies.get(method, {}))
            changed = (tool != prior_tools.get(method)
                       or prior["declaration"]["execution"] != site["declaration"]["execution"])
            if changed:
                # Rediscovery is not an authorization to expose a new, replaced
                # or returning method to every existing member of the service.
                policy["paused"] = True
            if not same or not row["enabled"] or changed:
                # A replaced destination or contract requires explicit new application grants.
                policy.pop("app_generation", None)
            if "app_generation" in policy and site["members"] != prior["members"]:
                # Never revive a previous application when a removed member is added back.
                # Only a narrowing invalidates the affected service's grants.
                was, now = prior["members"][user.tenant_id], site["members"][user.tenant_id]
                if "*" not in now and ("*" in was or set(was) - set(now)):
                    policy["app_generation"] = uuid4().hex
            if tool["output"]["contract"] != "artifact-bundle-v1":
                policy.pop("output_budget", None)
            if policy:
                kept[method] = policy
        if kept:
            site["policies"] = kept
    else:
        if editing:
            raise HTTPException(400, "请先发现并保存工具")
        await _discover(name, row)
    site["tool_ids"] = identities(name, site)
    return row


def save(name, row, config, request, write):
    """Recheck authorization, membership and in-flight work after network I/O."""
    from ..site_identity import actor, is_admin
    from .catalog import Catalog

    user = actor(request).user
    old = config.get(name)
    _check_owner(user, old)
    if not is_admin(user):
        raise HTTPException(403, "需要实例管理员权限")
    previous = _by_id(name, old)
    incoming = {}
    if row is not None:
        _members(user, row["site_async"]["members"][user.tenant_id])
        known = Catalog()
        occupied = (known.readers.keys() | known.invalid) - previous.keys()
        incoming = _by_id(name, row)
        if occupied & incoming.keys() or len(occupied | incoming.keys()) > MAX_TARGETS or any(
            same_service(target.mapping["url"], row["url"]) for key, target in known.readers.items() if key in occupied
        ):
            raise HTTPException(409, "服务与现有计算配置冲突或已达到上限")
    with current().compute.store.open(write=True) as db:
        if read(registry()) != config:
            raise HTTPException(409, "配置已变化，请刷新后重试")
        if row is None and previous:
            # Both live and retired methods need their original membership
            # mapping for reading receipts. A board dismissal is not a purge.
            keys = tuple(previous)
            placeholders = ",".join("?" for _ in keys)
            if db.execute(
                f"SELECT 1 FROM station_request WHERE target_id IN ({placeholders}) LIMIT 1", keys,
            ).fetchone():
                raise HTTPException(409, "此服务仍关联任务。请暂停接单以保留历史记录，或停用服务以撤销调用权限。")
        for key, before in previous.items():
            after = incoming.get(key)
            stable = (after is not None and before.mapping == after.mapping
                      and before.config["enabled"] == after.config["enabled"])
            if stable and before.config["members"] == after.config["members"]:
                # Per-tool admission controls never replace a queued job's binding or budget.
                continue
            # An ACL-only edit may protect a frozen publication without reviving it.
            if db.execute("""SELECT 1 FROM station_request JOIN dispatch_attempt USING(execution_id)
                          WHERE target_id=? AND (queue_state!='done' OR publication_state='pending')
                            AND NOT (? AND handoff_state='finished' AND execution_state='succeeded'
                              AND publication_state='pending' AND queue_state='reconcile'
                              AND check_state='unknown' AND holder IS NULL AND next_ms IS NULL)
                          LIMIT 1""", (key, stable)).fetchone():
                raise HTTPException(409, "该工具仍有任务在处理，可先暂停接收新任务")
        if row is None:
            del config[name]
        else:
            config[name] = row
        write(config)
