"""Stateless Streamable HTTP for independent MCP clients, backed by the site Job Protocol."""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from ...maintenance.paths import Blocked
from ...maintenance.runtime import current
from ...protocol.compute import Action, Key, Submission
from ...protocol.inference import Strict, decode
from .. import site_identity
from .api import PUBLIC_ERRORS
from .catalog import CONFIG, FieldError, Rejected, require
from .clients import MCP, Client
from .mcp_config import registry

router = APIRouter()
VERSIONS = ("2025-03-26", "2025-06-18", "2025-11-25")


class Describe(Strict):
    target_id: Key | None = None


class Lookup(Strict):
    request_id: Key


class Execution(Strict):
    execution_id: Key


class Cancel(Execution):
    operation: Action


TOOLS = {
    "describe_targets": (Describe, "List authorized targets or read the current schema, versions and limits."),
    "submit_job": (Submission, "Submit once with the approved target version and immutable inputs."),
    "lookup_submission": (Lookup, "Look up the original receipt by request ID. Never retries submission."),
    "get_job": (Execution, "Read status, cancellation capability and the registered result, if available."),
    "cancel_job": (Cancel, "Request a supported cancellation for a specific attempt and revision."),
}


async def methods(actor, service, *, check_cancel=True):
    names = ["describe_targets", "lookup_submission", "get_job"]
    if "submit" in actor.permissions:
        names.append("submit_job")
    if check_cancel and "cancel" in actor.permissions:
        info = await asyncio.to_thread(service.targets, actor, existing=True)
        if any("cancel" in t["actions"] for t in info["targets"]):
            names.append("cancel_job")
    return names


async def invoke(service, actor, name, arguments):
    require(name in await methods(actor, service, check_cancel=name == "cancel_job"), 403, "forbidden")
    values = TOOLS[name][0].model_validate(arguments)
    if name == "describe_targets":
        info = await asyncio.to_thread(service.targets, actor, values.target_id)
        for item in info.get("targets", [info]):
            if "cancel" not in actor.permissions:
                item["actions"] = []
        return info
    if name == "submit_job":
        receipt, _ = await service.submit(actor, values)
        return receipt
    if name == "cancel_job":
        operation = values.operation
        require(operation.action == "cancel", 422, "unsupported_capability")
        return await service.request_action(actor, values.execution_id, operation)
    if name == "lookup_submission":
        return await asyncio.to_thread(service.job, actor, values.request_id, request=True)
    return await asyncio.to_thread(service.job, actor, values.execution_id)


def content(result, *, error=False):
    return {"isError": error, "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
            "structuredContent": result}


@router.post(MCP, include_in_schema=False)
async def endpoint(request: Request):
    actor = site_identity.actor(request, web=False)
    if not isinstance(actor, Client) or not (os.getenv(CONFIG) or registry()):
        raise HTTPException(403)
    service = getattr(current(), "compute", None)
    if not service or not service.enabled:
        raise HTTPException(503)
    if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
        raise HTTPException(415)
    versions = request.headers.getlist("mcp-protocol-version")
    if versions and (len(versions) != 1 or versions[0] not in VERSIONS):
        raise HTTPException(400)
    raw = await request.body()
    if len(raw) > 256 * 1024:
        raise HTTPException(413)
    rid = None

    def error(code, message):
        return JSONResponse({"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}})

    try:
        msg = decode(raw)
    except (ValueError, TypeError, RecursionError):
        return error(-32700, "Parse error")
    if (not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0"
            or not isinstance(msg.get("method"), str) or not isinstance(msg.get("params", {}), dict)):
        return error(-32600, "Invalid request")
    method = msg["method"]
    if "id" not in msg and method.startswith("notifications/"):
        return Response(status_code=202)
    if type(msg.get("id")) not in (int, str):
        return error(-32600, "Invalid request")
    rid = msg["id"]
    params = msg.get("params", {})
    try:
        if method == "initialize":
            version = params.get("protocolVersion")
            result = {"protocolVersion": version if version in VERSIONS else VERSIONS[-1],
                      "capabilities": {"tools": {"listChanged": False}},
                      "serverInfo": {"name": "site-compute", "version": "1.0"}}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            if params.get("cursor"):
                return error(-32602, "Invalid cursor")
            result = {"tools": [
                {"name": name, "description": TOOLS[name][1], "inputSchema": TOOLS[name][0].model_json_schema(),
                 "annotations": {"readOnlyHint": name not in ("submit_job", "cancel_job")}}
                for name in await methods(actor, service)
            ]}
        elif method == "tools/call":
            name = params.get("name")
            if not isinstance(name, str) or name not in TOOLS:
                return error(-32602, "Unknown tool")
            result = content(await invoke(service, actor, name, params.get("arguments", {})))
        else:
            return error(-32601, "Method not found")
    except (Rejected, HTTPException) as exc:
        status = exc.status if isinstance(exc, Rejected) else exc.status_code
        code, follow = PUBLIC_ERRORS.get(status, ("unavailable", "stop"))
        if getattr(exc, "code", "") in {"idempotency_conflict", "contract_changed", "admission_paused", "unsupported_capability"}:
            code = exc.code
        body = dict(status=status, reason_code=code, next_action=follow, retryable=False)
        if isinstance(exc, FieldError):
            body["argument_error"] = exc.public()
        result = content(body, error=True)
    except (ValueError, TypeError, RecursionError):
        return error(-32602, "Invalid parameters")
    except (OSError, sqlite3.Error, Blocked, ImportError):
        result = content(dict(status=503, reason_code="temporarily_unavailable",
                              next_action="lookup", retryable=False), error=True)
    return {"jsonrpc": "2.0", "id": rid, "result": result}
