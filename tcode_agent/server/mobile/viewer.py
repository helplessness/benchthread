"""A sandbox for an explicitly opened, completed, owner-checked desktop job.

The phone has no access to a generic MCP client, launch tokens, the desktop
bridge or a URL picker. Only an original read-only viewer can query its own job.
"""
from __future__ import annotations

import asyncio
import json
import os
import re

from fastapi import HTTPException
from starlette.responses import Response

from ...mcp.apps import validate_resource_uri
from ..session_activity_jobs import Scope, activity_records
from .access import digest, require
from .workspace import _results, visible_text


def block(session, event):
    if os.getenv("TCODE_MCP_APPS_ENABLED", "1").lower() not in ("1", "true", "yes", "on"):
        return None
    found = [b for b in event.get("content_blocks") or () if isinstance(b, dict) and b.get("type") == "mcp_app"
             and b.get("async_task") == event.get("identifier") and b.get("session_id") == session.id
             and b.get("server_name") == event.get("target_server")]
    if len(found) != 1:
        return None
    try:
        uri = validate_resource_uri(found[0].get("resource_uri"))
    except ValueError:
        return None
    if "?" not in uri:
        return uri


def key(device, event, uri):
    return digest(json.dumps([device.proof, device.focus, event.get("job_id"), event.get("id"), uri]))


def _display(data):
    """Restrict the public payload to presentation data. Never copy transport metadata."""
    if isinstance(data, list):
        return [_display(v) for v in data]
    if isinstance(data, dict):
        return {k: _display(v) for k, v in data.items() if not k.startswith("_") and
                not re.search(r"credential|authorization|secret|password|cookie|api[_-]?key|token|headers?", k, re.I)}
    if isinstance(data, str):
        return visible_text(data)
    return data


async def open_app(gateway, device, data):
    from ..mcp_apps_api import CallToolBody, JobAppBody, _enabled, owned_job_result
    from .tasks import verified

    require(device.agent)
    require(set(data) in ({"task", "app"}, {"task", "app", "call"}), 400)
    _enabled(job_result=True)
    task = data["task"]

    async def resolve():
        session = await gateway.reader.resolve(device.selection)
        _, results, pending = await asyncio.to_thread(activity_records, {session.id: Scope.of(session)})
        event = _results(session).get(task)
        jobs = results[session.id]
        require(session.id not in pending and verified(session, event, jobs)
                and not jobs[task].get("sync_pending"), 409, "计算结果仍待核实")
        uri = block(session, event)
        require(uri and data["app"] == key(device, event, uri), 409, "请重新打开原任务")
        gateway.check_current(device)
        return session, uri

    session, uri = await resolve()
    call = CallToolBody.model_validate_json(data["call"]) if "call" in data else None
    if call:
        require(set(call.arguments) <= {"viewer_token", "job_id"} and call.arguments.get("job_id"), 403)
    payload = JobAppBody(session_id=session.id, identifier=task, resource_uri=uri, call=call)
    try:
        result = await owned_job_result(session, payload, desktop=True, mobile=True)
        live, _ = await resolve()
        require(live is session, 409)
        if call:
            return {"content": [], "structuredContent": _display(result["structuredContent"])}
        item, = result["contents"]
        require(item["uri"] == uri, 409)
        return {"contents": [{k: item[k] for k in ("uri", "text", "blob", "mimeType") if k in item}],
                "tools": result["tools"], "tool_input": result["tool_input"],
                "tool_result": {"content": [], "structuredContent":
                                _display(result["tool_result"].get("structuredContent") or {})}}
    except (KeyError, ValueError, TypeError, HTTPException):
        raise HTTPException(409, "暂时无法打开交互结果，请在电脑上核对原任务") from None


def sandbox(origin, headers):
    # No access to the parent origin. The sole admitted message is a static,
    # self-contained result. AppBridge checks the exact WindowProxy separately.
    source = """<!doctype html><meta charset="utf-8"><script>
    function receive(e) {
      if (e.source !== parent || e.origin !== ORIGIN || e.data?.type !== 'tcode-result-document'
          || typeof e.data.html !== 'string') return;
      removeEventListener('message',receive);
      document.open(); document.write(e.data.html); document.close();
    }
    addEventListener('message',receive);
    </script>""".replace("ORIGIN", json.dumps(origin).replace("<", "\\u003c"))
    return Response(source, media_type="text/html", headers={**headers, "X-Frame-Options":"SAMEORIGIN",
        "Content-Security-Policy": (
            "sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline'; "
            "style-src 'unsafe-inline'; img-src data: blob:; font-src data:; media-src data: blob:; "
            "base-uri 'none'; form-action 'none'; connect-src 'none'; frame-ancestors 'self'")})
