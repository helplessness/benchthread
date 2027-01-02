"""Bind observed literature operations to admitted, operator-configured MCP tools.

Roles narrow the available methods. They never grant a connection, file access,
spending permission, or a bypass of the normal tool invocation path.
"""
from __future__ import annotations

import re

from ..protocol.legacy_jobs import RECORDED_OPERATIONS

_OPERATIONS = ("search", "resolve", "download")
_STAMP = "_tcode_source_operation"


def operations(server):
    from .manager_auto import MCPManager as manager

    config = manager._server_configs.get(server) or {}
    declared = config.get("research_operations")
    if (not isinstance(declared, dict) or not declared or not declared.keys() <= set(_OPERATIONS)
            or config.get("enabled") is False or server not in manager._clients
            or str(manager._server_sources.get(server, "")).startswith("plugin:")
            or not manager._is_server_published(server)
            or not manager._is_direct_call_allowed(server)
            or manager.get_server_route_info(server)["route_mode"] != "direct"):
        return {}
    checked = {}
    for op, name in declared.items():
        if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", name)
                or name in checked.values()):
            return {}
        tool = manager.get_server_tool(server, name)
        schema = (tool or {}).get("inputSchema")
        props = schema.get("properties") if isinstance(schema, dict) else None
        if (not isinstance(props, dict) or (op == "search" and "query" not in props)
                or (op != "search" and not {"doi", "pmid", "arxiv_id"} & props.keys())):
            return {}
        checked[op] = name
    return checked


def bindings():
    from .manager_auto import MCPManager

    result = {}
    for server in list(MCPManager._server_configs):
        for operation, method in operations(server).items():
            name = f"mcp_{server}_{method}"
            # Underscores can occur on both sides. Never guess a split.
            result[name] = None if name in result else (server, operation)
    return {name: entry for name, entry in result.items() if entry}


def operation(name):
    return bindings().get(name, ("", ""))[1] if str(name).startswith("mcp_") else ""


def unique_role(available, role):
    found = [name for name, (_, op) in bindings().items() if name in available and op == role]
    return found[0] if len(found) == 1 else None


def source_stamp(server, method):
    """Always shadow any external stamp, including for an unbound MCP."""
    op = next((key for key, value in operations(server).items() if value == method), "")
    return {_STAMP: {"server": server, "method": method, "operation": op} if op else None}


def recorded(call):
    get = call.get if isinstance(call, dict) else lambda field: getattr(call, field, None)
    meta = get("metadata") or {}
    name = get("tool_name")
    if not isinstance(meta, dict) or not isinstance(name, str):
        return ""
    if _STAMP not in meta:
        return RECORDED_OPERATIONS.get(name, "")
    stamp = meta[_STAMP]
    if (isinstance(stamp, dict) and stamp.get("operation") in _OPERATIONS
            and name == f"mcp_{stamp.get('server')}_{stamp.get('method')}"):
        return stamp["operation"]
    return ""
