"""Agent-to-MCP route authorization without tool-registry import side effects."""

from __future__ import annotations

import os
from typing import Any, Optional


def normalize_allowed_routed_servers(allowed_tools: Any) -> Optional[set[str]]:
    if allowed_tools == "all":
        return None
    if not isinstance(allowed_tools, list):
        return set()

    normalized_items = [
        str(item or "").strip()
        for item in allowed_tools
        if str(item or "").strip()
    ]
    if len(normalized_items) == 1 and normalized_items[0].lower() == "all":
        return None

    servers: set[str] = set()
    for value in normalized_items:
        if value.startswith("mcp_"):
            remainder = value[len("mcp_") :]
            if "_" in remainder:
                server_name = remainder.split("_", 1)[0]
                if server_name:
                    servers.add(server_name.lower())
            continue
        if "." in value:
            value = value.split(".", 1)[0].strip()
        if value:
            servers.add(value.lower())
    return servers


def _approved_in_workspace(context: Any) -> set[str]:
    from ..plugins.async_targets import approved_servers
    from ._utils import _context_control_workdir, _context_workspace_claims

    claims = _context_workspace_claims(context)
    owner = f"{claims.get('tenant_id', '')}/{claims.get('user_id', '')}"
    return approved_servers(_context_control_workdir(context), owner)


def _desktop_defaults(context: Any) -> set[str]:
    """Use the desktop's effective asynchronous entries and this project's approved bindings."""
    from ..server.managed_job_protocol import read_config
    from .executor_config import broker_servers

    effective = read_config(os.getenv("TCODE_MCP_CONFIG"))
    brokers = broker_servers()
    # Service IDs are literal. An entry named "all" must not become a wildcard.
    configured = {name.lower() for name, entry in effective.items()
                  if not name.startswith(("$", "plugin-")) and name.lower() not in brokers
                  and isinstance(entry, dict) and entry.get("enabled", True) is True
                  and entry.get("url") and entry.get("invocation_mode") == "async"}
    return configured | _approved_in_workspace(context)


def get_agent_allowed_routed_servers(context: Any, *, station: bool = False) -> Optional[set[str]]:
    if context is None:
        return None
    agent_name = str(getattr(context, "agent", "") or "").strip()
    if not agent_name:
        return None
    try:
        from ..agent.agents import BuiltinAgents

        extra = getattr(context, "extra", None)
        workdir = extra.get("workdir") if isinstance(extra, dict) else None
        if station:
            # Never read agent permissions from the member's project. A fresh
            # site gives the default agents its member-authorized tools only.
            workdir = os.getenv("TCODE_CONFIG_ROOT") or os.getenv("TCODE_WORKDIR")
            if BuiltinAgents._agent_mcp_config_path(workdir) is None:
                return None if agent_name in {"build", "general"} else set()
        config = BuiltinAgents.get_agent_mcp_config(agent_name, workdir)
        if (config is None and not station and workdir and agent_name in {"build", "general"}
                and os.environ.get("TCODE_DESKTOP_MANAGED") == "1"
                and os.environ.get("TCODE_DESKTOP_SINGLE_USER") == "1"
                and BuiltinAgents._agent_mcp_config_path(workdir) is None):
            # Explicit, incomplete or malformed policies must never fall back.
            return _desktop_defaults(context)
        if not isinstance(config, dict):
            return set()
        routed = config.get("allowed_routed_servers")
        if routed is None:
            routed = config.get("allowed_tools")
        result = normalize_allowed_routed_servers(routed)
        if station:
            return result
        tool_servers = normalize_allowed_routed_servers(config.get('allowed_tools'))
        if result is not None and config.get('allow_plugin_async_targets', True) and (tool_servers is None or 'job-protocol-mcp' in tool_servers):
            result |= _approved_in_workspace(context)
        return result
    except Exception:
        return set()


def agents_allowed_to_route_server(
    server_name: str,
    workdir: Optional[str] = None,
) -> list[str]:
    target = str(server_name or "").strip().lower()
    if not target:
        return []
    try:
        from ..agent.agents import BuiltinAgents

        allowed: list[tuple[int, str]] = []
        for agent in BuiltinAgents.list():
            name = str(getattr(agent, "name", "") or "").strip()
            if not name:
                continue
            config = BuiltinAgents.get_agent_mcp_config(name, workdir)
            if not isinstance(config, dict):
                continue
            routed = config.get("allowed_routed_servers")
            if routed is None:
                routed = config.get("allowed_tools")
            servers = normalize_allowed_routed_servers(routed)
            if servers is not None and target not in servers:
                continue
            try:
                priority = int(config.get("delegation_priority"))
            except (TypeError, ValueError, OverflowError):
                mode = str(getattr(agent, "mode", "") or "").strip().lower()
                priority = 50 if mode.endswith("manager") else 100
            allowed.append((priority, name))
    except Exception:
        return []

    deduplicated: dict[str, int] = {}
    for priority, name in allowed:
        deduplicated[name] = min(priority, deduplicated.get(name, priority))
    return sorted(deduplicated, key=lambda name: (deduplicated[name], name))
