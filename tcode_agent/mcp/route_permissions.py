"""Agent-to-MCP route authorization without tool-registry import side effects."""

from __future__ import annotations

import os
from typing import Any, Optional

from .recovery_policy import JOB_PROTOCOL_SERVER


def _entries(value: Any) -> set[str] | None:
    if value == "all":
        return None
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        return set()
    items = {item.strip() for item in value if item.strip()}
    return None if items == {"all"} else items


def allows_mcp_tool(allowed_tools: Any, server: str, method: str) -> bool:
    """Compare the published pair directly. An unqualified method never grants a tool."""
    if not server or not method:
        return False
    items = _entries(allowed_tools)
    return items is None or bool(items & {server, f"{server}.{method}", f"mcp_{server}_{method}"})


def allows_submission(config: dict) -> bool:
    return allows_mcp_tool(config.get("allowed_tools"), JOB_PROTOCOL_SERVER, "submit_job")


def configured_routed_servers(
    config: dict, target: tuple[str, str] | None = None,
) -> set[str] | None:
    """Explicit route IDs are literal. A legacy method grant applies to this call only."""
    explicit = config.get("allowed_routed_servers")
    if explicit is not None:
        servers = _entries(explicit)
        return None if servers is None else {name.lower() for name in servers}

    items = _entries(config.get("allowed_tools"))
    if items is None:
        return None
    servers = {item.lower() for item in items if "." not in item and not item.startswith("mcp_")}
    if target:
        server, method = target
        if server and method and items.intersection({f"{server}.{method}", f"mcp_{server}_{method}"}):
            servers.add(server.lower())
    return servers


def _approved_in_workspace(context: Any) -> set[str]:
    from ..plugins.async_targets import approved_servers
    from ._utils import _context_control_workdir, _context_workspace_claims

    claims = _context_workspace_claims(context)
    owner = f"{claims.get('tenant_id', '')}/{claims.get('user_id', '')}"
    return approved_servers(_context_control_workdir(context), owner)


def desktop_async_servers() -> set[str]:
    """Ordinary asynchronous services in the desktop's effective foreground config."""
    from ..plugins.async_targets import reserved_name
    from ..server.managed_job_protocol import read_config
    from .executor_config import broker_servers

    effective = read_config(os.getenv("TCODE_MCP_CONFIG"))
    brokers = {name.lower() for name in broker_servers()}
    # Service IDs are literal. An entry named "all" must not become a wildcard.
    return {name.lower() for name, entry in effective.items()
            if not name.startswith("$") and not reserved_name(name) and name.lower() not in brokers
            and isinstance(entry, dict) and entry.get("enabled", True) is True
            and entry.get("url") and entry.get("invocation_mode") == "async"}


def _desktop_defaults(context: Any) -> set[str]:
    return desktop_async_servers() | _approved_in_workspace(context)


def get_agent_allowed_routed_servers(
    context: Any, target: tuple[str, str] | None = None, *, station: bool = False,
) -> Optional[set[str]]:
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
        result = configured_routed_servers(config, target)
        if station:
            return result
        if result is not None and config.get("allow_plugin_async_targets", True) and allows_submission(config):
            result |= _approved_in_workspace(context)
        return result
    except Exception:
        return set()


def agents_allowed_to_route_server(
    server_name: str,
    workdir: Optional[str] = None,
    *, tool_name: str = "",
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
            if "allowed_tools" in config and not allows_submission(config):
                continue
            servers = configured_routed_servers(config, (server_name, tool_name))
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
