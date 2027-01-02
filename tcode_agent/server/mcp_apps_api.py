"""MCP Apps 资源宿主 API；远端 MCP 连接失败时保持显式错误。"""

from __future__ import annotations

from ..runtime.deferred import deferred

import asyncio
import gzip
import hashlib
import hmac
import json
import logging
import os
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..agui.auth import APIKeyPrincipal
from ..agui.rate_limit import GatewayRateLimiter, RateLimitExceeded
from ..mcp.apps import (
    MCP_APP_MIME_TYPE,
    MCPAppTokenStore,
    append_mcp_app_audit,
    build_app_id,
    grant_resource_ui_metadata,
    resource_uri_from_metadata,
    tool_is_visible_to_model,
    validate_resource_uri,
)
from ..mcp.manager_auto import MCPManager
from ..runtime.workspace_registry import registry_workspace
from ..session.manager import SessionManager
from ..presentation.result_selection import latest_selections
from .auth import require_current_user


router = APIRouter(prefix="/api/mcp-apps/v1", tags=["MCP Apps"])
token_store = deferred(MCPAppTokenStore)
rate_limiter = deferred(GatewayRateLimiter)


class CallToolBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=300)
    arguments: dict[str, Any] = Field(default_factory=dict, max_length=256)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        normalized = value.strip()
        if any(character in normalized for character in "\r\n\x00"):
            raise ValueError("tool name contains control characters")
        return normalized


class ResolveAppBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_id: str = Field(min_length=1, max_length=200)
    server_name: str = Field(min_length=1, max_length=200)
    tool_name: str = Field(min_length=1, max_length=300)
    resource_uri: str = Field(min_length=1, max_length=2_000)
    app_id: str = Field(default="", max_length=200)


class ReadResourceBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    uri: str = Field(min_length=1, max_length=2_000)

    @field_validator("uri")
    @classmethod
    def validate_uri(cls, value: str) -> str:
        return validate_resource_uri(value)


def _enabled(*, job_result=False) -> None:
    if str(os.environ.get("TCODE_MCP_APPS_ENABLED", "1" if job_result else "0")).lower() not in {
        "1",
        "true",
        "yes",
        "on",
    }:
        raise HTTPException(404, "MCP Apps host is disabled")


def _consume(token: str, action: str, limit: int) -> None:
    try:
        rate_limiter.consume(f"mcp-app:{token_store._digest(token)}", action, limit=limit)
    except RateLimitExceeded as exc:
        raise HTTPException(
            429,
            "MCP App rate limit exceeded",
            headers={"Retry-After": str(exc.retry_after)},
        ) from exc


def _require_scope(request: Request) -> None:
    principal = getattr(request.state, "agui_api_key", None)
    if isinstance(principal, APIKeyPrincipal) and not principal.permits(
        "mcp_apps:invoke"
    ):
        raise HTTPException(403, "API key is missing scope: mcp_apps:invoke")


def _require_direct_server(server_name: str) -> None:
    route = MCPManager.get_server_route_info(server_name)
    if not route.get("user_callable"):
        raise HTTPException(
            403,
            str(route.get("route_reason") or "MCP server is not available for direct Apps access"),
        )


def _require_current_capability(record: dict[str, Any]) -> None:
    expected = str(record.get("capability_digest") or "")
    if not expected:
        return
    current = MCPManager.get_server_capability_digest(str(record["server_name"]))
    if not current or not hmac.compare_digest(expected, current):
        raise HTTPException(409, "MCP App capability changed; reload the App")


async def _owned_session(request: Request, session_id: str):
    user = require_current_user(request)
    _require_scope(request)
    session = await SessionManager.get(
        str(session_id),
        tenant_id=user.tenant_id,
        user_id=user.user_id,
    )
    if session is None:
        raise HTTPException(404, "MCP App session not found")
    return session


class JobAppBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(min_length=1, max_length=200)
    identifier: str = Field(min_length=1, max_length=200)
    call: CallToolBody | None = None
    probe: bool = False
    resource_uri: str = Field(default="", max_length=2000)


def _viewer_document(result: dict) -> Response:
    # This document contains the bundled app (often a large 3-D library).
    # It is never cached. Do not apply compression globally to account or
    # attachment traffic, or to subsequent tool calls.
    plain = JSONResponse(result, headers={"Vary": "Accept-Encoding"})
    if len(plain.body) < 4096:
        return plain
    encoded = gzip.compress(plain.body, compresslevel=4, mtime=0)
    if len(encoded) >= len(plain.body):
        return plain
    return Response(encoded, media_type="application/json",
                    headers={"Content-Encoding": "gzip", "Vary": "Accept-Encoding"})


def _station_viewer(request: Request):
    """Charge discovery and interaction together without writing the login DB."""
    from . import auth, site_identity
    from .server_discovery import site

    with auth._connect() as db:
        actor = site_identity.actor(request, db)
        tenant, member = actor.user.tenant_id, actor.user.user_id
        # An upgrade must not reset the remainder of a live 60-second window.
        prior = db.execute("SELECT attempts FROM site_limits WHERE bucket=? AND expires>?",
                           (site_identity.fingerprint("limit", f"job-app:{tenant}:{member}"),
                            site_identity.now())).fetchone()
    remaining = 120 - (prior[0] if prior else 0)
    site_identity.require(remaining > 0, 429, "尝试过于频繁，请稍后重试")
    bucket = site_identity.fingerprint("site-job-app", json.dumps([site().instance, tenant, member]))
    try:
        rate_limiter.consume(bucket, "station-job-app", limit=remaining, start_on_first_use=True)
    except RateLimitExceeded:
        raise HTTPException(429, "尝试过于频繁，请稍后重试") from None
    actor.check()
    return actor


@router.post("/job-result")
async def access_job_app(payload: JobAppBody, request: Request):
    import httpx
    from .managed_job_protocol import LOCAL_URL

    from .server_discovery import configured
    station = configured()
    # This route is confined to an owned, completed job. Direct App resolution
    # and generic resource/tool routes keep their existing opt-in requirement.
    desktop = (os.environ.get("TCODE_DESKTOP_MANAGED") == "1"
               and os.environ.get("TCODE_DESKTOP_SINGLE_USER") == "1" and bool(os.environ.get(LOCAL_URL)))
    _enabled(job_result=station or desktop)
    session = await _owned_session(request, payload.session_id)
    if station:
        from .compute.completions import view_result
        actor = await asyncio.to_thread(_station_viewer, request)
        try:
            result = await view_result(session, actor, payload)
            if (not payload.probe and payload.call is None and payload.resource_uri
                    and "gzip" in (v.strip().lower() for v in request.headers.get("accept-encoding", "").split(","))):
                return await asyncio.to_thread(_viewer_document, result)
            return result
        except Exception as exc:
            logging.getLogger(__name__).info("Optional job viewer unavailable (%s)", type(exc).__name__)
            # No station error can fall through to the local tracker, or send a
            # transport diagnostic (potentially including secrets) to the renderer.
            # A slow document is not a permissions conflict. Only discovery
            # may be retried by the client. Document and tool reads are manual.
            if isinstance(exc, (TimeoutError, ConnectionError, httpx.TransportError)):
                detail = "暂时无法查询交互结果入口" if payload.probe else "暂时无法连接交互结果服务"
                raise HTTPException(503, detail) from None
            if payload.probe:
                return {"block": None}
            raise HTTPException(409, "无法打开此任务的交互结果，请核对原服务和文件是否仍可用。") from None
    if payload.probe:
        return {"block": None}
    return await owned_job_result(session, payload, desktop=desktop)


async def owned_job_result(session, payload: JobAppBody, *, desktop: bool, mobile: bool = False):
    """Call the original, authenticated job broker only for the already authorized session."""
    import httpx
    from ..runtime.shared_tracker import SharedTracker
    from .managed_job_protocol import LOCAL_TOKEN, LOCAL_URL, WORKER_HEADER, WORKER_TOKEN, bridge_worker_environment

    task = await asyncio.to_thread(SharedTracker.get_task, identifier=payload.identifier, workdir=str(session.workdir))
    ref = (task or {}).get("job_ref") or {}
    workspace = (task or {}).get("workspace") or {}
    generation = (session.metadata or {}).get("workspace_generation") if desktop else None
    owner = {k: getattr(session, k) for k in ("tenant_id", "user_id", "workspace_id")}
    if (not task or task["session_id"] != session.id or task.get("execution_channel") != "bridge"
            or task.get("status") != "completed"
            or (desktop and (generation is None or workspace.get("workspace_generation") != generation))
            or not all(owner.values()) or any(workspace.get(k) != v for k, v in owner.items())
            or ref.get("broker") != "tcode-local" or not ref.get("job_token")):
        raise HTTPException(404, "当前会话中没有这项结果")
    _consume(f"{session.id}:{payload.identifier}", "job-app", 60)
    try:
        env = bridge_worker_environment()
        url = env[LOCAL_URL].removesuffix("/mcp") + "/api/v1/job-app"
        data = {k: ref.get(k) for k in ("job_id", "job_token", "process_id")}
        data.update(owner)
        if mobile:
            data["mobile_view"] = True
        if payload.resource_uri:
            data["resource_uri"] = payload.resource_uri
        if payload.call:
            data["call"] = payload.call.model_dump()
        async with httpx.AsyncClient(timeout=25, trust_env=False, follow_redirects=False) as client:
            result = await client.post(url, json=data, headers={
                "Authorization": "Bearer " + env[LOCAL_TOKEN], WORKER_HEADER: env[WORKER_TOKEN]})
            result.raise_for_status()
            return result.json()
    except (RuntimeError, KeyError, httpx.HTTPError) as exc:
        raise HTTPException(409, "暂时无法打开原任务的交互结果；仍可查看或下载已有产物") from exc


@router.post("/resolve")
async def resolve_mcp_app(payload: ResolveAppBody, request: Request):
    """Resolve a persisted App descriptor into a fresh least-privilege token."""

    _enabled()
    session = await _owned_session(request, payload.session_id)
    try:
        resource_uri = validate_resource_uri(payload.resource_uri)
        with registry_workspace(str(session.workdir or "")):
            await MCPManager.initialize()
            _require_direct_server(payload.server_name)
            tool = MCPManager.get_server_tool(payload.server_name, payload.tool_name)
            if tool is None:
                raise HTTPException(404, "MCP App entry tool is unavailable")
            metadata = tool.get("_meta")
            if not tool_is_visible_to_model(metadata):
                raise HTTPException(403, "MCP App entry tool is not model-visible")
            discovered_uri = resource_uri_from_metadata(metadata, {})
            if discovered_uri != resource_uri:
                raise HTTPException(409, "MCP App descriptor no longer matches the server")
            app_id = build_app_id(payload.server_name, payload.tool_name, resource_uri)
            if payload.app_id and payload.app_id != app_id:
                raise HTTPException(409, "MCP App identity does not match the descriptor")
            allowed_tools = MCPManager.get_app_tools_for_resource(
                payload.server_name,
                resource_uri,
            )
            capability_digest = MCPManager.get_server_capability_digest(
                payload.server_name
            )
            token = token_store.issue(
                session_id=payload.session_id,
                server_name=payload.server_name,
                tool_name=payload.tool_name,
                resource_uri=resource_uri,
                app_id=app_id,
                allowed_tools=allowed_tools,
                allowed_resources=[resource_uri],
                capability_digest=capability_digest,
            )
            append_mcp_app_audit(
                str(session.workdir or ""),
                event="app.resolve",
                session_id=payload.session_id,
                server_name=payload.server_name,
                app_id=app_id,
                resource_uri=resource_uri,
                tool_name=payload.tool_name,
                details={
                    "allowed_tool_count": len(allowed_tools),
                    "capability_digest": capability_digest,
                },
            )
            tools = []
            for name in allowed_tools:
                definition = MCPManager.get_server_tool(payload.server_name, name)
                if definition is None:
                    continue
                tools.append(
                    {
                        key: definition[key]
                        for key in (
                            "name",
                            "title",
                            "description",
                            "inputSchema",
                            "outputSchema",
                            "annotations",
                        )
                        if key in definition
                    }
                )
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(502, f"MCP App unavailable: {str(exc)[:1000]}") from exc
    return {
        "schema": "tcode.mcp-app-resolution.v1",
        "app_id": app_id,
        "resource_token": token,
        "expires_in": 600,
        "selections": [s for s in latest_selections(getattr(session, "messages", [])) if s.get("source") == {"app_id": app_id, "server_name": payload.server_name}],
        "tools": tools,
        "resources": [{"uri": resource_uri, "mimeType": MCP_APP_MIME_TYPE}],
    }


@router.get("/resources/{token}")
async def read_mcp_app_resource(token: str, request: Request):
    _enabled()
    _require_scope(request)
    record = token_store.get(token)
    if record is None:
        raise HTTPException(404, "MCP App resource token is invalid or expired")
    _consume(token, "resource", 60)
    session = await _owned_session(request, str(record["session_id"]))
    if str(record["resource_uri"]) not in set(record.get("allowed_resources") or []):
        raise HTTPException(403, "MCP App resource is outside the issued capability")
    try:
        with registry_workspace(str(session.workdir or "")):
            await MCPManager.initialize()
            _require_direct_server(str(record["server_name"]))
            _require_current_capability(record)
            append_mcp_app_audit(
                str(session.workdir or ""),
                event="resources.read",
                session_id=str(record["session_id"]),
                server_name=str(record["server_name"]),
                app_id=str(record.get("app_id") or ""),
                resource_uri=str(record["resource_uri"]),
            )
            contents = await MCPManager.read_resource(
                str(record["server_name"]), str(record["resource_uri"])
            )
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(502, f"MCP App resource unavailable: {str(exc)[:1000]}") from exc
    requested_meta = {}
    if contents and isinstance(contents[0], dict):
        metadata = contents[0].get("_meta")
        if isinstance(metadata, dict):
            requested_meta = metadata.get("ui") if isinstance(metadata.get("ui"), dict) else {}
    resource_meta = grant_resource_ui_metadata(requested_meta)
    return {
        "resourceUri": record["resource_uri"],
        "mimeType": MCP_APP_MIME_TYPE,
        "contents": contents,
        "requestedResourceMeta": requested_meta,
        "resourceMeta": resource_meta,
        "resources": [
            {
                "uri": record["resource_uri"],
                "mimeType": MCP_APP_MIME_TYPE,
                "_meta": {"ui": resource_meta},
            }
        ],
        "sandbox": {
            "allow": ["scripts"],
            "sameOrigin": False,
            "network": bool(resource_meta.get("csp")),
        },
    }


@router.post("/resources/{token}/read")
async def read_mcp_app_bridge_resource(
    token: str,
    payload: ReadResourceBody,
    request: Request,
):
    """Proxy AppBridge resources/read within the token's resource allowlist."""

    _enabled()
    _require_scope(request)
    record = token_store.get(token)
    if record is None:
        raise HTTPException(404, "MCP App resource token is invalid or expired")
    _consume(token, "bridge-resource", 60)
    uri = payload.uri
    if uri not in set(record.get("allowed_resources") or []):
        raise HTTPException(403, "MCP App resource is outside the issued capability")
    session = await _owned_session(request, str(record["session_id"]))
    try:
        with registry_workspace(str(session.workdir or "")):
            await MCPManager.initialize()
            _require_direct_server(str(record["server_name"]))
            _require_current_capability(record)
            append_mcp_app_audit(
                str(session.workdir or ""),
                event="resources.read",
                session_id=str(record["session_id"]),
                server_name=str(record["server_name"]),
                app_id=str(record.get("app_id") or ""),
                resource_uri=uri,
            )
            contents = await MCPManager.read_resource(
                str(record["server_name"]),
                uri,
            )
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(502, f"MCP App resource unavailable: {str(exc)[:1000]}") from exc
    return {"contents": contents}


@router.post("/tools/{token}/call")
async def call_mcp_app_tool(token: str, payload: CallToolBody, request: Request):
    """在宿主确认后，把 App 的 tools/call 限定转发到原 MCP server。"""

    _enabled()
    _require_scope(request)
    record = token_store.get(token)
    if record is None:
        raise HTTPException(404, "MCP App token is invalid or expired")
    _consume(token, "tool", 30)
    if len(json.dumps(payload.arguments, ensure_ascii=False, default=str).encode()) > 256_000:
        raise HTTPException(413, "MCP App tool arguments exceed 256 KB")
    session = await _owned_session(request, str(record["session_id"]))
    try:
        with registry_workspace(str(session.workdir or "")):
            await MCPManager.initialize()
            _require_direct_server(str(record["server_name"]))
            arguments_json = json.dumps(
                payload.arguments,
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            ).encode()
            append_mcp_app_audit(
                str(session.workdir or ""),
                event="tools.call",
                session_id=str(record["session_id"]),
                server_name=str(record["server_name"]),
                app_id=str(record.get("app_id") or ""),
                resource_uri=str(record["resource_uri"]),
                tool_name=payload.name,
                status="requested",
                details={
                    "arguments_sha256": hashlib.sha256(arguments_json).hexdigest(),
                    "arguments_size": len(arguments_json),
                    "argument_keys": ",".join(sorted(payload.arguments))[:2_000],
                },
            )
            result = await MCPManager.call_app_tool(
                str(record["server_name"]),
                payload.name,
                payload.arguments,
                resource_uri=str(record["resource_uri"]),
                allowed_tools=list(record.get("allowed_tools") or []),
                capability_digest=str(record.get("capability_digest") or ""),
            )
    except HTTPException:
        raise
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            502, f"MCP App tool unavailable: {str(exc)[:1000]}"
        ) from exc
    if not isinstance(result, dict):
        result = {
            "content": [{"type": "text", "text": str(result)}],
            "isError": False,
        }
    from ..presentation.result_selection import enabled, project_selection
    receipt = result.get("structuredContent", {})
    if isinstance(receipt, dict) and isinstance(receipt.get("result"), dict):
        receipt = receipt["result"]
    if not receipt:
        for block in result.get("content", []):
            if block.get("type") == "text":
                try:
                    receipt = json.loads(block.get("text", ""))
                except (ValueError, TypeError):
                    continue
                if isinstance(receipt, dict) and receipt.get("schema") == "tmcp.result-selection.v1":
                    break
    if not result.get("isError") and isinstance(receipt, dict) and receipt.get("schema") == "tmcp.result-selection.v1":
        if not enabled():
            return {"isError": True, "content": [{"type": "text", "text": "结果选择上下文已禁用，未写入会话。"}]}
        try:
            selection = await SessionManager.mutate(
                session.id, lambda current: project_selection(current, record, receipt),
                tenant_id=session.tenant_id, user_id=session.user_id, workspace_id=session.workspace_id,
            )
            if selection is None:
                raise ValueError("session unavailable")
            result["tcode_selection"] = selection
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
    return result


__all__ = [
    "call_mcp_app_tool",
    "read_mcp_app_bridge_resource",
    "read_mcp_app_resource",
    "resolve_mcp_app",
    "router",
]
