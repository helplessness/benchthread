"""Only already connected, bounded direct paper tools. No discovery or retries on this path."""

from __future__ import annotations

import asyncio
import json
import re
from urllib.parse import urlsplit

from ..mcp.manager_auto import MCPManager
from ..mcp.research_roles import operations
from ..research.decision_store import Conflict, digest
from ..research.paper_evidence import SOURCES
from ..runtime.workspace_registry import registry_workspace

PRICE = "paper-public/1"


def _route(s, name):
    methods = operations(name)
    download = set(methods) == {"download"}
    if not download and set(methods) != {"search", "resolve"}:
        return
    client = MCPManager._clients.get(name)
    cfg = MCPManager._server_configs.get(name, {})
    if (
        not client
        or not MCPManager.is_initialized()
        or cfg.get("dynamic_headers")
        or client.session.closed
        or str(cfg.get("url", client.url)).rstrip("/") != client.url.rstrip("/")
    ):
        return
    parts = urlsplit(client.url)
    if (
        parts.scheme not in {"http", "https"}
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
    ):
        return
    schemas = []
    for role, tool in sorted(methods.items()):
        schema = (MCPManager.get_server_tool(name, tool) or {}).get("inputSchema", {})
        props = schema.get("properties", {})
        tariff = props.get("research_tariff", {})
        if (
            not {"research_limit", "sources"} <= props.keys()
            or (tariff.get("const") != PRICE and tariff.get("enum") != [PRICE])
            or (role == "resolve" and "relation" not in props)
            or (role == "download" and "arxiv_id" not in props)
        ):
            return
        schemas.append(schema)
    key = ""
    identity = ""
    if download:
        from ..tools.builtin.artifact_import import _file_endpoint, _personal_services

        keys = [
            k
            for k, (server, _) in _personal_services(s.owner).items()
            if server == name
        ]
        if len(keys) != 1:
            return
        key = keys[0]
        _, base, headers, direct = _file_endpoint(key, s.owner, required_binding=name)
        auth = [
            v for k, v in client.extra_headers.items() if k.lower() == "authorization"
        ]
        if (
            not direct
            or base != client.url.rstrip("/").removesuffix("/mcp") + "/artifact"
            or auth != ["Bearer " + headers["X-Artifact-Token"]]
        ):
            return
        identity = digest([base, headers])
    allowed = cfg.get(
        "research_sources", ["arxiv"] if download else list(SOURCES)
    )
    if (
        not isinstance(allowed, list)
        or not allowed
        or any(i not in SOURCES for i in allowed)
    ):
        return
    sources = [k for k in SOURCES if k in allowed and (not download or k == "arxiv")]
    if not sources:
        return
    return {
        "service": name,
        "operations": methods,
        "host": parts.netloc,
        "sources": sources,
        "artifact": key,
        "revision": digest(
            [
                s.scope,
                name,
                methods,
                client.url,
                client.extra_headers,
                identity,
                key,
                schemas,
                sources,
                PRICE,
            ]
        ),
    }


def routes(s):
    active = {}
    with registry_workspace(s.workdir):
        for name in list(MCPManager._clients):
            try:
                route = _route(s, name)
                if route:
                    active[name] = route
            except (
                ValueError,
                TypeError,
                LookupError,
                RuntimeError,
                OSError,
                AttributeError,
            ):
                continue
    return active


def _require(s, route):
    if not route or routes(s).get(route["service"]) != route:
        raise Conflict("文献服务或可用范围已变化")


async def _invoke(s, route, tool, arguments, check):
    with registry_workspace(s.workdir):
        if check:
            # The owning MCP loop may have been busy during a pause or revocation.
            await asyncio.to_thread(check)
        _require(s, route)
        return await MCPManager.call_tool(route["service"], tool, arguments)


async def call(s, route, tool, arguments, *, check=None):
    _require(s, route)
    name = route["service"]
    sources = arguments.get("sources")
    if (
        tool not in route["operations"].values()
        or not isinstance(sources, list)
        or len(sources) != 1
        or sources[0] not in route["sources"]
        or arguments.get("research_tariff") != PRICE
        or type(arguments.get("research_limit")) is not int
        or arguments.get("research_limit") not in {1, 2}
    ):
        raise Conflict("未授权的文献操作")
    with registry_workspace(s.workdir):
        loop = MCPManager._clients[name].session._loop
    if not loop.is_running():
        raise Conflict("论文服务已断开")
    job = _invoke(s, route, tool, arguments, check)
    if loop is not asyncio.get_running_loop():
        job = asyncio.wrap_future(asyncio.run_coroutine_threadsafe(job, loop))
    result = await asyncio.wait_for(job, timeout=35)
    if not isinstance(result, dict) or result.get("isError"):
        raise ValueError("paper_service_unavailable")
    body = result.get("structuredContent")
    if body is None:
        parts = result.get("content")
        if (
            not isinstance(parts, list)
            or len(parts) != 1
            or parts[0].get("type") != "text"
        ):
            raise ValueError("paper_response")
        body = json.loads(parts[0]["text"])
    if not isinstance(body, dict):
        raise TypeError("paper_response")
    return body


async def read_artifact(s, route, reply, check):
    from ..artifact_sdk import sdk
    from ..tools.builtin.artifact_import import _artifact_http_client, _file_endpoint

    sdk()
    from tcode_artifacts.v1 import named_content

    _require(s, route)
    items = reply.get("output_files", [])
    ref = reply.get("output_artifact", {})
    if "download" not in route["operations"] or len(items) != 1 or ref.get("kind") != "artifact":
        raise ValueError("missing_artifact")
    row = items[0]
    key = route["artifact"]
    identifier = row.get("artifact_id")
    if (
        not key
        or row.get("service_id") != key
        or ref.get("service_id") != key
        or not identifier
        or identifier != ref.get("artifact_id")
        or not re.fullmatch(r"[A-Za-z0-9._-]{8,160}", identifier)
        or not re.fullmatch(
            r"[^/\\\x00-\x1F]{1,240}\.pdf", row.get("path", ""), re.IGNORECASE
        )
    ):
        raise ValueError("artifact_identity")
    _, base, headers, direct = _file_endpoint(key, s.owner, required_binding=route["service"])
    async with _artifact_http_client(headers, direct=direct, base=base) as client:

        async def recheck(request):
            _require(s, route)
            check()

        client.event_hooks["request"].append(recheck)
        return bytes(
            await named_content(
                client, base, key, row["path"], identifier, 12 * 1024 * 1024
            )
        )
