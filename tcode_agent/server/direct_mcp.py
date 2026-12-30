"""Foreground, member-scoped MCP calls. No worker, shared client or task registration."""
from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from copy import deepcopy
import json
import logging
import os
import re
from uuid import uuid4

from fastapi import HTTPException
import httpx

from ..maintenance.runtime import foreground_allowed
from ..mcp.site_targets import same_service
from ..protocol.inference import digest
from ..providers.site_transport import HandshakeInterrupted, approved_mcp
from ..types import ToolResult
from .compute import mcp_config as registry
from .compute.catalog import Rejected, business_fields, discovery_seconds, require

log = logging.getLogger(__name__)
KIND = "site_direct"


def available():
    return bool(registry.registry() and foreground_allowed())


def _client(row, timeout):
    from .job_protocol import _client
    return _client(dict(url=registry.station_url(row["url"]), token=registry._token(row)),
                   timeout=timeout, station=True)


async def _methods(name, client):
    from .job_protocol import _schema

    methods = {}
    for item in await client.list_tools():
        meta = (item.meta or {}).get("tcode/direct")
        require(isinstance(meta, dict) and meta.get("server") == name and meta.get("version") == 1
                and type(meta["version"]) is int and meta.get("output") in ("json", "pdf"))
        require(re.fullmatch("[A-Za-z][A-Za-z0-9_]{0,47}", item.name)
                and len(name) + len(item.name) <= 59 and item.name not in methods
                and item.name not in {"submit_job", "get_job_status", "collect_job_result", "cancel_job"})
        schema = deepcopy(_schema(item.inputSchema))
        business_fields(schema)
        schema["additionalProperties"] = False
        methods[item.name] = dict(name=item.name, title=(getattr(item, "title", None) or item.name)[:64],
                                  output=meta["output"], inputSchema=schema,
                                  description=(item.description or item.name)[:1000])
    require(0 < len(methods) <= 32 and len(json.dumps(methods).encode()) <= 65536)
    return [methods[key] for key in sorted(methods)]


_FIRST_ATTEMPT_SECONDS = 8


@asynccontextmanager
async def _ready(name, row, timeout, recheck):
    """Allow one fresh HTTPS session during read-only discovery, never across yield."""
    url = row["url"]
    if not url.startswith("https://"):
        async with _client(row, timeout) as client:
            async with asyncio.timeout(discovery_seconds(url)):
                methods = await _methods(name, client)
            yield client, methods
        return

    clock = asyncio.get_running_loop().time
    start = clock()
    deadline = start + discovery_seconds(url)
    for attempt, end in enumerate((min(start + _FIRST_ATTEMPT_SECONDS, deadline), deadline), 1):
        if attempt > 1:
            recheck()
        phase = "initialize"
        try:
            async with AsyncExitStack() as session:
                async with asyncio.timeout_at(end):
                    client = await session.enter_async_context(_client(row, timeout))
                    phase = "list"
                    methods = await _methods(name, client)
                phase = "ready"
                yield client, methods
                return
        except Exception as exc:
            # A failed list can also surface when FastMCP closes the session.
            # Once handed to the caller, even teardown errors must not reconnect.
            if phase == "ready" or asyncio.current_task().cancelling():
                raise
            cause = exc.__cause__ if isinstance(exc, RuntimeError) and exc.__cause__ else exc
            transient = isinstance(cause, (TimeoutError, HandshakeInterrupted, httpx.TimeoutException,
                                           httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError))
            retry = attempt == 1 and transient and clock() < deadline
            log.warning("Direct MCP %s attempt=%d elapsed_ms=%d cause=%s retry=%s",
                        phase, attempt, (clock() - start) * 1000, type(cause).__name__, retry)
            if not retry:
                raise


async def _discover(name, row):
    from .site_identity import is_admin, principal

    def recheck():
        actor = principal.get()
        if not actor or not is_admin(actor.check()) or not available():
            raise HTTPException(403, "请重新核对管理权限")
        if registry.read(registry.registry()).get(name) != previous:
            raise HTTPException(409, "检查期间服务配置已变化，请刷新后重试")

    try:
        previous = registry.read(registry.registry()).get(name) if row["url"].startswith("https://") else None
        timeout = discovery_seconds(row["url"], per_call=True)
        async with asyncio.timeout(discovery_seconds(row["url"])), _ready(name, row, timeout, recheck) as (_, methods):
            return methods
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(502, "无法核对直连工具，请检查服务名称、地址、站点令牌和工具声明。") from None


def _authorize(name, user, old):
    if not available() or name.casefold() == "job-protocol-mcp":
        raise HTTPException(403, "本站未启用直连工具")
    if old is not None and (not isinstance(old, dict) or "site_async" in old
                            or set(old.get(KIND, {}).get("members", {})) != {user.tenant_id}):
        raise HTTPException(409, "名称已使用，请选择其他服务名称")


async def check(name, row, user):
    _authorize(name, user, row)
    if not row.get("enabled"):
        raise HTTPException(409, "请先启用此服务")
    tools = await _discover(name, row)
    if tools != row[KIND]["tools"]:
        raise HTTPException(409, "工具声明已更新，请检查后重新保存")
    return dict(tools=[tool["name"] for tool in tools], check="direct_tools")


async def prepare(name, payload, config, user):
    old = config.get(name)
    _authorize(name, user, old)
    if name in config and (not old or payload.get("create_only")):
        raise HTTPException(409, "该服务已存在，请编辑已有配置")
    if (payload.get(KIND) is not True or not isinstance(payload.get("enabled"), bool)
            or set(payload) - {KIND, "url", "token", "members", "enabled", "create_only"}):
        raise HTTPException(400, "请使用站点直连设置")
    url = str(payload.get("url") or "").strip()
    if not old or old["url"] != url:
        registry.station_url(url)
    if any(key != name and (key.casefold() == name.casefold() or isinstance(row, dict) and same_service(row.get("url"), url))
           for key, row in config.items()):
        raise HTTPException(409, "服务名称或地址已使用")
    token = payload.get("token")
    keep = not token and old and old["url"] == url
    if keep:
        token = registry._token(old)
    pattern = r"[!-~]{32,512}" if url.startswith("https://") else r"station\.[a-zA-Z0-9_-]{32,128}"
    if not isinstance(token, str) or not re.fullmatch(pattern, token):
        raise HTTPException(400, "请填写站点服务令牌，修改地址后需重新输入")
    settings = dict(revision=uuid4().hex, members=registry._members(user, payload.get("members")))
    row = dict(url=url, transport="streamable-http", enabled=payload["enabled"], invocation_mode="direct",
               headers={"Authorization": "Bearer " + token}, site_direct=settings)
    # Revocation and narrowing membership must work even if a server is down.
    if keep and (not row["enabled"] or old["enabled"] and settings["members"] != old[KIND]["members"]):
        settings["tools"] = old[KIND]["tools"]
    else:
        settings["tools"] = await _discover(name, row)
    return row


def save(name, row, config, request, write):
    from .site_identity import actor, is_admin
    user = actor(request).user
    if not is_admin(user):
        raise HTTPException(403, "需要实例管理员权限")
    _authorize(name, user, config.get(name))
    if registry.read(registry.registry()) != config:
        raise HTTPException(409, "配置已变化，请刷新后重试")
    if row is None:
        del config[name]
    else:
        registry._members(user, row[KIND]["members"][user.tenant_id])
        config[name] = row
    write(config)


def _allowed(row, user):
    if (not isinstance(row, dict) or row.get("enabled") is not True or KIND not in row or "site_async" in row
            or not approved_mcp(row.get("url"))):
        return False
    members = row[KIND]["members"].get(user.tenant_id, [])
    return isinstance(members, list) and (members == ["*"] or user.user_id in members)


def _can_save(user):
    # Do not open or create file storage for discovery or for JSON-only tools.
    from .site_files import _policy
    try:
        return bool(os.getenv("TCODE_SITE_FILES")) and _policy(user.tenant_id, user.user_id)[0] == "owner"
    except (HTTPException, OSError, ValueError, RecursionError):
        return False


def definitions(actor, stamp):
    if not available():
        return {}
    try:
        rows = registry.managed(registry.read(registry.registry()))
        tools = {}
        writable = None
        for name, row in rows.items():
            if not _allowed(row, actor.user):
                continue
            for tool in row[KIND]["tools"]:
                if tool["output"] == "pdf":
                    if writable is None:
                        writable = _can_save(actor.user)
                    if not writable:
                        continue
                key = f"mcp_{name}_{tool['name']}"
                require(key not in tools and name.casefold() != "job-protocol-mcp")
                tools[key] = dict(server=name, tool=tool["name"], title=tool["title"], description=tool["description"],
                                  inputSchema=tool["inputSchema"],
                                  _meta=dict(siteTurn=digest([stamp, row[KIND]["revision"], name, tool]),
                                             siteDirect=tool["output"]))
        return tools
    except (OSError, KeyError, Rejected, TypeError, ValueError, AttributeError):
        log.warning("Direct MCP settings unavailable")
        return {}


def _fresh(turn, name, revision):
    from ..mcp.site_targets import current_catalog
    require(available() and current_catalog() is turn, 403)
    row = registry.read(registry.registry()).get(name)
    require(_allowed(row, turn.actor.check()) and row[KIND]["revision"] == revision, 403)
    return row


async def invoke(turn, tool, args, context):
    """Revalidate before issuing at most one tools/call. No Job Protocol submission."""
    from .job_protocol import _errors
    from ..mcp.site_targets import current_catalog

    title = "站点工具"
    attempted = False
    try:
        info = turn.direct.get(tool.id)
        require(info and current_catalog() is turn and context.session_id == turn.origin["session_id"]
                and info["server"] == tool.server_name and info["tool"] == tool._tool_name
                and info["_meta"] == tool._metadata and info["inputSchema"] == tool._wire_input_schema)
        title = info["title"]
        if _errors(info["inputSchema"], args) or len(json.dumps(args).encode()) > 16384:
            return ToolResult(title, "", error="请核对工具参数。")
        name = info["server"]
        row = registry.read(registry.registry())[name]
        revision = row[KIND]["revision"]
        require(info["_meta"]["siteTurn"] == digest([turn.stamp, revision, name, next(
            method for method in row[KIND]["tools"] if method["name"] == info["tool"])]))

        def guard():
            require(_fresh(turn, name, revision) == row, 403)

        guard()
        files = info["_meta"]["siteDirect"] == "pdf"
        if files:
            from .site_files import _resolve
            access = await asyncio.to_thread(_resolve, turn.actor)
            require("reserve" in access.permissions, 403)
        # Stations allow up to 270 s for an actively streaming PDF batch.
        # Leave time for the bounded MCP response, never for another call.
        timeout = 290 if files else 40
        async with asyncio.timeout(timeout + 10), _ready(name, row, timeout, guard) as (client, methods):
            require(methods == row[KIND]["tools"], 409)
            guard()
            attempted = True
            reply = await client.call_tool(info["tool"], args, raise_on_error=False)
        guard()
        if reply.is_error:
            return ToolResult(title, "", error="工具未能处理请求，请核对参数或稍后重试。")
        data = reply.structured_content
        require(isinstance(data, dict) and (type(data.get("ok")) is bool or not files and "ok" not in data)
                and len(json.dumps(data, ensure_ascii=False, allow_nan=False).encode()) <= 1024 * 1024)
        if not files:
            require(all(block.type == "text" for block in reply.content))
            return ToolResult(title, json.dumps(data, ensure_ascii=False))
        from .direct_output import store
        return await store(access, reply, guard)
    except (HTTPException, Rejected, KeyError, StopIteration):
        if attempted:
            return ToolResult(title, "", error="无法核对结果或访问权限。请先核实，勿重复调用。")
        return ToolResult(title, "", error="工具、文件权限或登录状态已变化。请核对后重试。")
    except Exception as error:
        log.warning("Direct MCP failed (attempted_call=%s, cause=%s)", attempted, type(error).__name__)
        if attempted:
            return ToolResult(title, "", error="未能确认本站工具的执行结果。请先核实，勿重复调用。")
        return ToolResult(title, "", error="暂时无法连接或核对本站工具，尚未执行。请稍后再试。")
