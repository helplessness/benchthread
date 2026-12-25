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
from ...protocol.inference import digest
from ..server_discovery import configured
from .catalog import _entry, _read, require


def registry() -> Path | None:
    path = os.getenv("TCODE_MCP_CONFIG")
    return Path(path) if path and configured() else None


def available():
    service = getattr(current(), "compute", None)
    return bool(registry() and service and service.enabled and not service.paused)


def managed(config):
    return {name: row for name, row in config.items() if isinstance(row, dict) and "site_async" in row}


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
    for tool in tools:
        method = tool["name"]
        key = name if len(tools) == 1 else name + "." + digest(method)[7:23]
        mapping = dict(id=key, instance=name, plugin_target="mcp", tool=method, url=row["url"],
                       label=raw.get("label", method) if len(tools) == 1 else method,
                       members=settings["members"], revision=settings["revision"],
                       enabled=row["enabled"] is True, external=False)
        compiled = _entry(mapping, declaration=declaration, bearer=_token(row))
        if key != name:
            compiled.info["server"] = name
        yield compiled


def entries(path):
    for name, row in managed(read(path)).items():
        yield from _compile(name, row)


async def _discover(name, row):
    from ..job_protocol import _client, read_async_declaration
    from .gateway import verify_methods

    # This is the same on-host, authenticated transport as job dispatch.
    url = row["url"]
    match = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{3,4})/mcp", url)
    if not match or not 1024 <= int(match[1]) <= 65535:
        raise HTTPException(400, "请输入服务器上的 MCP 地址，如 http://127.0.0.1:8000/mcp")
    try:
        async with asyncio.timeout(12):
            async with _client(dict(url=url, token=_token(row)), timeout=10, station=True) as client:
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
    if set(payload) - {"site_async", "url", "token", "members", "enabled", "create_only"}:
        raise HTTPException(400, "站点 MCP 不能覆盖执行命令、文件规则或请求头")
    if payload.get("site_async") is not True or not isinstance(payload.get("enabled"), bool):
        raise HTTPException(400, "请使用站点 MCP 设置")
    url = str(payload.get("url") or "").strip()
    token = payload.get("token")
    if not token and old and url == old["url"]:
        token = _token(old)
    if not isinstance(token, str) or not re.fullmatch(r"[!-~]{32,512}", token):
        raise HTTPException(400, "请填写服务令牌，修改地址后需重新输入")
    if any(key != name and isinstance(row, dict) and
           (key.lower() == name.lower() or row.get("url") == url) for key, row in config.items()):
        raise HTTPException(409, "该服务名称或地址已使用")
    row = dict(url=url, transport="streamable-http", enabled=payload["enabled"], invocation_mode="async",
               headers={"Authorization": "Bearer " + token},
               site_async=dict(revision=uuid4().hex, members=_members(user, payload.get("members"))))
    if (old and old["url"] == url and old["headers"] == row["headers"]
            and old["enabled"] is row["enabled"]
            and old["site_async"]["members"].get(user.tenant_id) != row["site_async"]["members"][user.tenant_id]):
        # Editing access must never re-discover a changed contract or require the
        # compute endpoint to be online. Preserve other tenants' grants exactly.
        members = {**old["site_async"]["members"], **row["site_async"]["members"]}
        return {**old, "site_async": {**old["site_async"], "members": members}}
    if old and not row["enabled"]:
        if url != old["url"] or token != _token(old):
            raise HTTPException(409, "更改连接信息时请先启用并验证服务")
        row["site_async"]["declaration"] = old["site_async"]["declaration"]
    else:
        await _discover(name, row)
    if old and old["url"] == url and old["headers"] == row["headers"]:
        # An ACL edit or toggle must not cause a spurious contract change.
        row["site_async"]["revision"] = old["site_async"]["revision"]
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
    if read(registry()) != config:
        raise HTTPException(409, "配置已变化，请刷新后重试")
    previous = {target.info["target_id"] for target in _compile(name, old)} if old else set()
    if row is not None:
        _members(user, row["site_async"]["members"][user.tenant_id])
        known = Catalog()
        occupied = (known.readers.keys() | known.invalid) - previous
        incoming = {target.info["target_id"] for target in _compile(name, row)}
        if occupied & incoming or len(occupied | incoming) > 100 or any(
            target.mapping["url"] == row["url"] for key, target in known.readers.items() if key in occupied
        ):
            raise HTTPException(409, "服务与现有计算配置冲突或已达到上限")
    # A frozen publication cannot progress on its own. A permissions-only
    # change must not unblock it, widen its budget, or rewrite a job receipt.
    access_only = bool(old and row and row != old and row == {
        **old, "site_async": {**old["site_async"], "members": row["site_async"]["members"]},
    })
    with current().compute.store.open(write=True) as db:
        for key in previous:
            if db.execute("""SELECT 1 FROM station_request JOIN dispatch_attempt USING(execution_id)
                          WHERE target_id=? AND (queue_state!='done' OR publication_state='pending')
                            AND NOT (? AND handoff_state='finished' AND execution_state='succeeded'
                              AND publication_state='pending' AND queue_state='reconcile'
                              AND check_state='unknown' AND holder IS NULL AND next_ms IS NULL)
                          LIMIT 1""", (key, access_only)).fetchone():
                raise HTTPException(409, "该服务仍有任务在处理，请等待完成后再修改")
        if row is None:
            del config[name]
        else:
            config[name] = row
        write(config)
