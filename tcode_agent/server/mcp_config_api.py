"""Authenticated CRUD for remote HTTP MCP server configuration."""
from __future__ import annotations

import asyncio
import json
import os
import re
import tempfile
from contextlib import nullcontext
from urllib.parse import urlsplit
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from ..protocol.legacy_jobs import PUBLISHED_INPUT_TARGETS, desktop_queue_only
from ..mcp.manager_auto import MCPManager
from ..mcp.personal_binding import allows_owner, is_personal, personal_http_transport_options, personal_transport_allowed
from ..runtime.workspace_registry import registry_workspace
from .site_identity import is_admin as site_admin
from .auth import auth_required, require_current_user, workdir_utils
from .desktop_config import local_development_services, local_personal_job, personal_mcp_url, remote_url
from .state import ServerState
from .compute import mcp_config as station_mcp

router = APIRouter(prefix="/api/mcp/config", tags=["mcp-config"])
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_edit_lock = asyncio.Lock()


def _check_binding(entry, request):
    if is_personal(entry):
        actor = require_current_user(request)
        if not allows_owner(entry, actor.tenant_id, actor.user_id):
            raise HTTPException(403, "当前账号或租户不能使用该个人 MCP 绑定")


async def _personal_artifact_id(entry):
    """Verify the sibling Artifact endpoint without accepting a server-provided URL."""
    from .desktop_config import remote_services_paused

    mcp_url = entry["url"]
    headers = entry.get("headers") or {}
    if remote_services_paused():
        raise HTTPException(409, "远端服务已暂停")
    if not personal_mcp_url(entry) or not urlsplit(mcp_url).path.rstrip('/').endswith('/mcp'):
        raise HTTPException(400, "个人文件服务需要以 /mcp 结尾的 SDK 地址")
    credentials = [v for k, v in headers.items() if k.lower() == 'authorization']
    if len(credentials) != 1:
        raise HTTPException(400, "需要一个 Authorization Bearer 个人令牌")
    resolved = MCPManager._resolve_header_environment({'Authorization': credentials[0]})['Authorization']
    if not re.fullmatch(r'Bearer [!-~]{1,512}', resolved, re.I):
        raise HTTPException(400, "需要有效的 Bearer 个人令牌")
    data = await verify_personal_artifact(mcp_url.rstrip('/')[:-4] + '/artifact', resolved[7:])
    return data['service_id']


async def verify_personal_artifact(base_url, token):
    """Both clients authenticate against the configured Artifact, never a redirect."""
    import httpx
    from ..artifact_sdk import sdk
    if not isinstance(token, str) or not re.fullmatch(r'[!-~]{1,512}', token):
        raise HTTPException(400, "请输入有效的个人令牌")
    try:
        async with httpx.AsyncClient(timeout=5, follow_redirects=False, trust_env=False,
                                     **sdk().direct_tls(base_url)) as client:
            res = await client.get(base_url + '/health', headers={'Authorization': 'Bearer ' + token})
            res.raise_for_status()
            data = res.json()
        if (not isinstance(data, dict) or data.get('auth_mode') != 'personal-tokens'
                or data.get('status') != 'ok' or not isinstance(data.get('service_id'), str)
                or not _NAME.fullmatch(data['service_id'])):
            raise ValueError('invalid service metadata')
    except (httpx.ConnectError, httpx.TimeoutException):
        raise HTTPException(400, "无法连接个人文件服务，请检查服务地址、网络和证书信任") from None
    except (httpx.HTTPError, ValueError):
        raise HTTPException(400, "未验证同源个人文件服务，请检查凭据及服务是否启用了个人令牌模式") from None
    return data


def _config_path() -> Path:
    desktop = os.environ.get("TCODE_DESKTOP_MANAGED") == "1"
    raw = os.environ.get("TCODE_DESKTOP_MCP_CONFIG") if desktop else MCPManager.resolve_mcp_config_path(ServerState.get_workdir())
    if not raw:
        raise HTTPException(409, "MCP 配置文件未初始化")
    return Path(raw).expanduser()


def _read() -> dict[str, Any]:
    path = _config_path()
    if station_mcp.registry():
        from .compute.catalog import Rejected
        try:
            return station_mcp.read(path)
        except (Rejected, OSError, ValueError, TypeError):
            raise HTTPException(409, "站点 MCP 配置无效，请检查文件格式和权限") from None
    if not path.is_file():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise HTTPException(409, "MCP 配置文件无法读取") from exc
    if not isinstance(value, dict):
        raise HTTPException(409, "MCP 配置必须是对象")
    return value


def _replace(path: Path, config: dict[str, Any]) -> None:
    data = (json.dumps(config, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()
    if station_mcp.registry() and len(data) > 256000:
        raise HTTPException(413, "站点 MCP 配置过大，原配置已保留")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".mcp-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def _write(config: dict[str, Any]) -> None:
    _replace(_config_path(), config)
    # Desktop runs from a filtered effective file. Keep it in sync without
    # copying desktop-only metadata into the MCP manager.
    effective = os.environ.get("TCODE_MCP_CONFIG")
    if os.environ.get("TCODE_DESKTOP_MANAGED") == "1" and effective:
        from .managed_job_protocol import effective_config

        safe = {name: entry for name, entry in effective_config(config).items()
                if not name.startswith("$") and isinstance(entry, dict)}
        _replace(Path(effective), safe)


def _require_admin(request: Request) -> None:
    user = require_current_user(request)
    if auth_required() and not site_admin(user):
        raise HTTPException(403, "需要实例管理员权限")


def _web_managed_server(name: str) -> bool:
    return name.strip().lower() == "job-protocol-mcp" and (
        os.environ.get("TCODE_DESKTOP_MANAGED") != "1" or bool(os.environ.get("TCODE_INTERNAL_JOB_PROTOCOL_URL"))
    )


def _public(name: str, entry: dict[str, Any]) -> dict[str, Any]:
    headers = entry.get("headers") if isinstance(entry.get("headers"), dict) else {}
    web_managed = _web_managed_server(name)
    return {
        "name": name,
        "url": "" if web_managed else str(entry.get("url") or ""),
        "transport": str(entry.get("transport") or "streamable-http"),
        "enabled": entry.get("enabled", True) is not False,
        "invocation_mode": str(entry.get("invocation_mode") or "auto"),
        "job_protocol_only": desktop_queue_only(name),
        "submit_via": str(entry.get("submit_via") or "job-protocol-mcp"),
        "connect_timeout": int(entry.get("connect_timeout", 10000) or 10000),
        "timeout": int(entry.get("timeout", 30000) or 30000),
        "header_names": sorted(str(key) for key in headers),
        "dynamic_headers": entry.get('dynamic_headers', {}),
        "editable": not web_managed,
        "managed_message": (("由本机自动启动，供异步任务使用" if os.environ.get("TCODE_DESKTOP_MANAGED") == "1"
                             else "Web 部署的 Job Protocol 服务由服务器管理员配置") if web_managed else ""),
        "file_transfer": entry.get("file_transfer"),
        "personal_artifact": bool(entry.get("personal_artifact_id")),
    }


async def _activate_desktop_jobs(request: Request, config: dict) -> None:
    # Only the desktop launcher owns sidecars. A site registry, direct MCP
    # or a disabled entry must never start a second queue.
    if os.environ.get("TCODE_DESKTOP_MANAGED") != "1":
        return
    from .managed_job_protocol import async_enabled
    if not async_enabled(config):
        return
    start = getattr(request.app.state, "ensure_desktop_jobs", None)
    if start is None:
        return
    try:
        if await start():
            return
    except (OSError, RuntimeError, ValueError):
        pass
    raise HTTPException(503, "配置已保存，本机异步服务未就绪，请在 MCP 设置中重新加载或重启应用。")


async def _reload(workdir=None) -> None:
    workdir = workdir or ServerState.get_workdir()
    source = Path(MCPManager.resolve_mcp_config_path(workdir)).resolve()
    # Configuration is shared, while MCP clients are workspace-owned. Refresh
    # every initialized consumer of this file, preserving plugin-owned clients.
    with MCPManager._workspace_state_lock:
        active = [key for key, state in MCPManager._workspace_states.items()
                  if state.get("_initialized")]
    for target in dict.fromkeys([str(workdir), *active]):
        if Path(MCPManager.resolve_mcp_config_path(target or workdir)).resolve() != source:
            continue
        with registry_workspace(target):
            await MCPManager.reload_config(target or workdir)


@router.get("")
async def list_mcp_config(request: Request):
    user = require_current_user(request)
    from .managed_job_protocol import effective_config
    config = effective_config(_read())
    if station_mcp.registry():
        _require_admin(request)
        config = {key: row for key, row in config.items() if not isinstance(row, dict) or all(
            kind not in row or user.tenant_id in row[kind]["members"] for kind in ("site_async", "site_direct"))}
    return {
        "servers": [await _public_scoped(name, entry, request) for name, entry in sorted(config.items())
                    if not name.startswith("$") and isinstance(entry, dict) and allows_owner(entry, user.tenant_id, user.user_id)],
        "can_edit": not auth_required() or site_admin(user),
        "config_file": str(_config_path()),
    }


async def _transfer_scope(request):
    from .workspace_scope import _workspace_context_from_request
    from .catalog_api import _resolve_agent_catalog_workdir
    scope = _workspace_context_from_request(request)
    workdir = await _resolve_agent_catalog_workdir(request, workdir_name=request.query_params.get('workdir_name', ''))
    return workdir, f"{scope.tenant_id}/{scope.user_id}"


async def _public_scoped(name, entry, request):
    public = _public(name, entry)
    if "site_direct" in entry and station_mcp.registry():
        settings = entry["site_direct"]
        public.update(site_direct=True, members=settings["members"].get(require_current_user(request).tenant_id, []),
                      tools=[tool["name"] for tool in settings["tools"]], submit_via="")
    if "site_async" in entry and station_mcp.registry():
        user = require_current_user(request)
        settings = entry["site_async"]
        from .compute.tool_policy import public_settings
        public.update(**public_settings(entry), site_async=True, members=settings["members"].get(user.tenant_id, []),
                      tools=[tool["name"] for tool in settings["declaration"]["tools"]])
    settings = entry.get('file_transfer')
    if settings:
        from ..mcp.custom_targets import fingerprint, ORIGIN
        from ..plugins.async_targets import binding
        workdir, owner = await _transfer_scope(request)
        state = binding(workdir, owner, ORIGIN, name)
        if settings.get('receiver') == 'server_paths':
            status = 'adapter_required'
        elif not entry.get('enabled', True):
            status = 'disabled'
        else:
            try:
                valid = state.get('active') and state.get('fingerprint') == fingerprint(entry, state.get('declaration'))
            except ValueError:
                valid = False
            status = 'registered' if valid else 'activation_required'
        public['file_transfer_status'] = status
    return public


@router.post("/discover-files")
async def discover_mcp_files(request: Request):
    _require_admin(request)
    payload = await request.json()
    url = str(payload.get("url") or "").strip()
    if not remote_url(url, allow_loopback=local_development_services()):
        raise HTTPException(400, "地址必须是有效的 HTTP(S) MCP URL")
    old = _read().get(str(payload.get("name") or ""), {})
    _check_binding(old, request)
    if "site_async" in old or "site_direct" in old:
        raise HTTPException(403, "请使用站点 MCP 的连接测试")
    same_url = url == str(old.get("url") or "")
    if same_url and not personal_transport_allowed(old):
        raise HTTPException(400, "该个人 MCP 的 HTTP 地址未获得授权")
    headers = dict(old.get("headers") or {}) if same_url else {}
    supplied = payload.get("headers") or {}
    if not isinstance(supplied, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in supplied.items()):
        raise HTTPException(400, "headers 必须是字符串键值对象")
    headers.update(supplied)
    from ..mcp.custom_targets import discover
    try:
        entry = {"url": url, "headers": headers, "transport": payload.get("transport")}
        if same_url and is_personal(old):
            entry["personal_artifact_id"] = old.get("personal_artifact_id")
        return {"tools": await discover(entry)}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(502, "无法发现工具，请检查地址、认证和连接；未提交计算") from exc


@router.put("/{name}")
async def put_mcp_config(name: str, request: Request):
    # Named sites use SiteGate for edits. Never hold this second lock
    # across a discovery that must reacquire the gate to commit.
    if hasattr(request.state, "site_probe_window"):
        return await _put_mcp_config(name, request)
    # Independent local configurations still serialize the whole edit.
    async with _edit_lock:
        return await _put_mcp_config(name, request)


def _ordinary_edit():
    if station_mcp.registry():
        from .site_policy import isolated
        if not isolated():
            raise HTTPException(403, "请使用本站的直连或异步 MCP 接入方式")


@router.post("/{name}/test")
async def test_mcp_service(name: str, request: Request):
    """Open a short-lived session using only the saved service configuration."""
    from .desktop_config import remote_services_paused
    from .managed_job_protocol import effective_config

    _require_admin(request)
    entry = effective_config(_read()).get(name)
    if name.startswith("$") or not isinstance(entry, dict):
        raise HTTPException(404, "未找到此 MCP 服务")
    if "site_direct" in entry or "site_async" in entry:
        from . import direct_mcp
        service = direct_mcp if "site_direct" in entry else station_mcp
        async with getattr(request.state, "site_probe_window", nullcontext)():
            result = await service.check(name, entry, require_current_user(request))
        if _read().get(name) != entry:
            raise HTTPException(409, "检查期间服务配置已变化，请刷新后重试")
        return result
    _ordinary_edit()
    _check_binding(entry, request)
    if not personal_transport_allowed(entry):
        raise HTTPException(400, "该个人 MCP 的 HTTP 地址未获得授权")
    if entry.get("enabled") is False or remote_services_paused():
        raise HTTPException(409, "服务已停用或远端连接已暂停")
    if entry.get("personal_artifact_id") and entry.get("invocation_mode") == "async" and os.environ.get("TCODE_INTERNAL_JOB_PROTOCOL_URL"):
        from ..mcp._proxy import _extract_contract_payload
        user = require_current_user(request)
        await _personal_artifact_id(entry)
        try:
            await MCPManager.initialize(ServerState.get_workdir())
            raw = await MCPManager.call_tool("job-protocol-mcp", "describe_target_tool", {"input":{
                "target_server":name, "detail":"connection", "tenant_id":user.tenant_id, "user_id":user.user_id}})
            info = _extract_contract_payload(raw)
        except Exception:
            raise HTTPException(502, "文件服务已连通；无法验证后台任务声明，请检查网关和服务版本。未提交任务") from None
        if info.get("code") == "compute_not_authorized":
            raise HTTPException(403, "文件和 MCP 已连通；当前计算授权未通过，请联系服务提供者核对权限。未提交任务")
        if not info.get("ok") or not info.get("tools"):
            raise HTTPException(409, "文件服务已连通；网关尚未识别后台任务声明。未提交任务")
        return {"tools":info["tools"], "check":"published_jobs",
                **({"compute_authorized": info["compute_authorized"]} if type(info.get("compute_authorized")) is bool else {})}
    # An address alone on the built-in gateway is not a personal compute binding.
    discovery_only = (entry.get("invocation_mode") == "async"
                      and bool(os.environ.get("TCODE_INTERNAL_JOB_PROTOCOL_URL"))
                      and not any(entry.get(k) for k in ("headers", "dynamic_headers", "personal_artifact_id", "file_transfer")))
    if desktop_queue_only(name) and not discovery_only:
        if entry.get("invocation_mode") != "async":
            raise HTTPException(409, "此服务仅允许通过 Job Protocol 异步执行")
        from types import SimpleNamespace
        from ..mcp._proxy import _extract_contract_payload
        from ..workspace.input_resources import pin_input_file_contract

        user = require_current_user(request)
        required = sorted(tool for server, tool in PUBLISHED_INPUT_TARGETS if server == name)
        if not required:
            raise HTTPException(409, "服务标识与登记的执行契约不符")
        for tool in required:
            try:
                await MCPManager.initialize(ServerState.get_workdir())
                raw = await MCPManager.call_tool("job-protocol-mcp", "describe_target_tool", {"input": {
                    "target_server": name, "target_tool": tool, "detail": "compact", "fields": [],
                    "tenant_id": user.tenant_id, "user_id": user.user_id,
                }})
            except Exception:
                raise HTTPException(502, "无法连接 Job Protocol，请先测试任务网关，未提交计算") from None
            try:
                pin_input_file_contract(SimpleNamespace(), name, tool, _extract_contract_payload(raw))
            except ValueError:
                raise HTTPException(409, "Job Protocol 文件与执行契约不可用，未提交计算") from None
        return {"tools": len(required), "check": "job_protocol_contract"}
    transport = entry.get("transport", "streamable-http")
    if transport not in {"streamable-http", "sse"} or not entry.get("url"):
        raise HTTPException(400, "该服务未配置可测试的 HTTP 或 SSE 地址")
    try:
        from fastmcp import Client
        from fastmcp.client.transports import SSETransport, StreamableHttpTransport
    except ModuleNotFoundError as exc:
        if exc.name != "fastmcp":
            raise
        raise HTTPException(503, "当前后端未安装 fastmcp，未执行连接测试。请在服务端安装可选依赖 fastmcp 后重试。") from None
    try:
        headers = MCPManager._resolve_header_environment(entry.get("headers") or {})
        protocol = SSETransport if transport == "sse" else StreamableHttpTransport
        async with Client(protocol(entry["url"], headers=headers, **personal_http_transport_options(entry)),
                          init_timeout=15, timeout=15) as client:
            tools = await client.list_tools()
        return {"tools": len(tools), **({"check": "discovery_only"} if discovery_only else {})}
    except Exception:
        raise HTTPException(502, "连接测试失败，请检查服务地址、凭据和网络") from None


async def _put_mcp_config(name: str, request: Request):
    _require_admin(request)
    if _web_managed_server(name):
        raise HTTPException(403, "内置任务服务由平台管理，不能配置")
    if not _NAME.fullmatch(name) or name.startswith("$"):
        raise HTTPException(400, "名称只能包含字母、数字、点、横线和下划线")
    payload = await request.json()
    if not isinstance(payload, dict):
        raise HTTPException(400, "MCP 设置格式错误")
    config = _read()
    if "site_direct" in payload or "site_direct" in (config.get(name) or {}):
        from . import direct_mcp
        async with getattr(request.state, "site_probe_window", nullcontext)():
            direct = await direct_mcp.prepare(name, payload, config, require_current_user(request))
        direct_mcp.save(name, direct, config, request, _write)
        return {"saved": True, "server": await _public_scoped(name, direct, request)}
    if "site_async" in payload or name in station_mcp.managed(config):
        async with getattr(request.state, "site_probe_window", nullcontext)():
            row = await station_mcp.prepare(name, payload, config, require_current_user(request))
        station_mcp.save(name, row, config, request, _write)
        return {"saved": True, "server": await _public_scoped(name, row, request)}
    _ordinary_edit()
    url = str(payload.get("url") or "").strip()
    transport = str(payload.get("transport") or "streamable-http")
    if transport not in {"streamable-http", "sse"}:
        raise HTTPException(400, "传输方式仅支持 streamable-http 或 sse")
    invocation_mode = str(payload.get("invocation_mode") or "auto").strip().lower()
    submit_via = str(payload.get("submit_via") or "job-protocol-mcp").strip()
    if invocation_mode not in {"auto", "direct", "async"}:
        raise HTTPException(400, "调用方式仅支持 auto、direct 或 async")
    if payload.get("create_only") is True and name in config:
        raise HTTPException(409, "服务已存在，请在列表中编辑现有配置")
    if desktop_queue_only(name) and (name != name.lower() or invocation_mode != "async" or transport != "streamable-http"):
        raise HTTPException(400, "此服务需要小写登记名称、Streamable HTTP 和异步执行（通过 Job Protocol）")
    if invocation_mode == "async" and name.lower() == submit_via.lower():
        raise HTTPException(400, "异步 MCP 不能通过自身提交任务")
    if invocation_mode == "async" and submit_via.lower() != "job-protocol-mcp":
        raise HTTPException(400, "当前异步任务网关仅支持 job-protocol-mcp")
    old = config.get(name) if isinstance(config.get(name), dict) else {}
    _check_binding(old, request)
    same_url = url == str(old.get("url") or "")
    personal_files = payload.get('personal_artifact', bool(same_url and old.get('personal_artifact_id')))
    if not remote_url(url, allow_loopback=local_development_services()):
        if not (personal_files is True and local_personal_job(
                {"url": url, "transport": transport, "invocation_mode": invocation_mode})):
            if os.environ.get("TCODE_DESKTOP_MANAGED") == "1" and remote_url(url, allow_loopback=True):
                raise HTTPException(400, "本机 SDK 请使用 127.0.0.1 的独立端口和 /mcp 地址，选择异步执行并绑定个人文件")
            raise HTTPException(400, "地址必须是有效的 HTTP(S) MCP URL")
    inherit = same_url and (not is_personal(old) or personal_files)
    headers = dict(old.get("headers") or {}) if inherit and isinstance(old.get("headers"), dict) else {}
    supplied = payload.get("headers")
    if supplied is not None:
        if not isinstance(supplied, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in supplied.items()):
            raise HTTPException(400, "headers 必须是字符串键值对象")
        headers.update({k.strip(): v for k, v in supplied.items() if k.strip() and v})
    for key in payload.get("remove_headers") or []:
        headers.pop(str(key), None)
    if any(k.lower() == "x-tcode-compute-token" for k in headers):
        raise HTTPException(400, "请移除旧的独立计算请求头；绑定私人文件只需个人文件令牌")
    from ..mcp.dynamic_headers import validate_rules
    try:
        dynamic_headers = validate_rules(payload.get('dynamic_headers', old.get('dynamic_headers', {}) if same_url else {}), headers)
        from ..mcp.dynamic_headers import augment_schema
        client = MCPManager._clients.get(name)
        for tool in client.tools if client else []:
            augment_schema(tool.get('inputSchema', {}), dynamic_headers)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    config[name] = {
        "url": url,
        "transport": transport,
        "enabled": bool(payload.get("enabled", True)),
        "invocation_mode": invocation_mode,
        "submit_via": submit_via,
        "connect_timeout": max(1000, int(payload.get("connect_timeout", 10000) or 10000)),
        "timeout": max(1000, int(payload.get("timeout", 30000) or 30000)),
        **({"headers": headers} if headers else {}),
        **({'dynamic_headers': dynamic_headers} if dynamic_headers else {}),
    }
    # Keep the operator's bounded source policy only on the unchanged binding.
    # A catalogue suggestion, tool schema or remote response cannot mint these roles.
    if inherit:
        for field in ("research_operations", "research_sources"):
            if field in old:
                config[name][field] = old[field]
    # Absence preserves older clients' settings; explicit null disables transport.
    if personal_files:
        if name.lower() == "job-protocol-mcp":
            raise HTTPException(400, "实例共用的任务网关不能使用个人 MCP 绑定")
        if os.environ.get("TCODE_DESKTOP_MANAGED") != "1":
            raise HTTPException(400, "个人文件服务快捷绑定仅适用于本地桌面端")
        if invocation_mode == 'async' and (transport != 'streamable-http' or dynamic_headers or payload.get("file_transfer", old.get("file_transfer"))):
            raise HTTPException(400, "个人文件异步任务需要 Streamable HTTP 和服务端发布的契约，不能手工覆盖传输或动态凭据")
        try:
            config[name]['personal_artifact_id'] = await _personal_artifact_id(config[name])
            actor = require_current_user(request)
            key = config[name]['personal_artifact_id']
            if (key in json.loads(os.environ.get('TMCP_ARTIFACT_SERVICES') or '{}') or
                    any(n != name and isinstance(v, dict) and v.get('personal_artifact_id') == key
                        for n, v in config.items())):
                raise HTTPException(409, "文件服务 ID 已被其他绑定使用，请勿重复登记")
            config[name]['personal_artifact_owner'] = [actor.tenant_id, actor.user_id]
        except ValueError as exc:
            raise HTTPException(400, "无法读取个人令牌，请检查后端凭据设置") from exc
    settings = payload.get("file_transfer", old.get("file_transfer"))
    if desktop_queue_only(name) and settings is not None:
        raise HTTPException(400, "此服务由 Job Protocol 发布文件契约，无需手工登记输入字段")
    if settings is not None:
        config[name]["file_transfer"] = settings
    transfer_workdir = None
    if settings is not None or old.get("file_transfer"):
        from ..mcp.custom_targets import configure
        try:
            transfer_workdir, owner = await _transfer_scope(request)
            await configure(transfer_workdir, owner, name, config[name], old)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except Exception as exc:
            raise HTTPException(502, "文件传输未启用：无法连接远端 MCP 或本地 Job Protocol；原配置未修改，未提交计算") from exc
    _write(config)
    if invocation_mode == "async" and config[name]["enabled"]:
        await _activate_desktop_jobs(request, config)
    await _reload()
    if transfer_workdir and str(transfer_workdir) != str(ServerState.get_workdir()):
        await _reload(transfer_workdir)
    return {"saved": True, "server": await _public_scoped(name, config[name], request)}


@router.delete("/{name}")
async def delete_mcp_config(name: str, request: Request):
    async with _edit_lock:
        return await _delete_mcp_config(name, request)


async def _delete_mcp_config(name: str, request: Request):
    _require_admin(request)
    if _web_managed_server(name):
        raise HTTPException(403, "内置任务服务由平台管理，不能删除")
    config = _read()
    if name not in config or name.startswith("$"):
        raise HTTPException(404, "MCP 服务不存在")
    if isinstance(config[name], dict) and "site_direct" in config[name]:
        from . import direct_mcp
        direct_mcp.save(name, None, config, request, _write)
        return {"deleted": True}
    if name in station_mcp.managed(config):
        station_mcp.save(name, None, config, request, _write)
        return {"deleted": True}
    _ordinary_edit()
    _check_binding(config[name], request)
    transfer_workdir = None
    if config[name].get("file_transfer"):
        from ..mcp.custom_targets import configure
        transfer_workdir, owner = await _transfer_scope(request)
        await configure(transfer_workdir, owner, name, {}, config[name])
    del config[name]
    _write(config)
    await _reload()
    if transfer_workdir and str(transfer_workdir) != str(ServerState.get_workdir()):
        await _reload(transfer_workdir)
    return {"deleted": True}


@router.post("/reload")
async def reload_mcp_config(request: Request):
    _require_admin(request)
    async with _edit_lock:
        if os.environ.get("TCODE_DESKTOP_MANAGED") == "1":
            await _activate_desktop_jobs(request, _read())
        await _reload()
    return {"reloaded": True}
