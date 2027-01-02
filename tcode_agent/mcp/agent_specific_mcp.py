"""One workspace-scoped MCP admission policy for discovery and execution."""

from __future__ import annotations

import os
from typing import Optional, TYPE_CHECKING

from ..types import AgentInfo
from .manager_auto import MCPManager
from .route_permissions import allows_mcp_tool

if TYPE_CHECKING:
    from .agent_integration import MCPTool


class AgentSpecificMCPManager:
    """Resolve current definitions on demand, without caching tools across agents or turns."""

    async def setup_agent_mcp_tools(self, agent_info: AgentInfo) -> list[MCPTool]:
        return self.admitted_definitions(agent_info, await MCPManager.get_tools())

    def admitted_definitions(self, agent_info: AgentInfo, definitions: dict) -> list[MCPTool]:
        from .agent_integration import MCPTool

        adapters = []
        for name, definition in definitions.items():
            tool = MCPTool.from_definition(name, definition)
            if tool is not None:
                adapters.append(tool)
        return self._filter_tools_by_agent(agent_info, adapters)

    def _agent_allowlist(self, agent_name: str) -> list[str] | str:
        from ..plugins.packaged import lookup

        name = str(agent_name or "").strip().lower()
        if not name:
            return []
        alias = lookup("worker_aliases", name, name)
        allowed = self._configured_allowed_tools(name)
        if allowed is None and alias != name:
            allowed = self._configured_allowed_tools(alias)
        if allowed is None:
            allowed = lookup("mcp_filters", alias)
        if allowed is None:
            return [] if name.startswith("worker_") else "all"
        return "all" if allowed == ["all"] else allowed

    @staticmethod
    def _scope_allows(agent: AgentInfo, name: str) -> bool:
        from ..tools.registry import ToolRegistry

        if getattr(agent, "tool_scopes", ()) and not agent.permits_tool_name(name):
            return False
        return all(ToolRegistry.rules_enable_tool(name, rules) for rules in (
            getattr(agent, "permission", {}) or {}, *getattr(agent, "permission_layers", ()),
        ))

    def _filter_tools_by_agent(self, agent_info: AgentInfo, all_tools: list[MCPTool]) -> list[MCPTool]:
        from .site_targets import current_catalog

        allowed = self._agent_allowlist(agent_info.name)
        catalog = current_catalog()
        station = catalog.definitions() if catalog is not None else {}
        visible = []
        for tool in all_tools:
            if not getattr(tool, "is_model_visible", True) or not self._scope_allows(agent_info, tool.id):
                continue
            # An owner-bound endpoint must never fall through to a same-named
            # desktop service when its turn stamp has expired.
            site = station.get(tool.id)
            metadata = getattr(tool, "_metadata", {}) or {}
            if site is not None or "siteDirect" in metadata or "siteTurn" in metadata:
                if (not site or site.get("_meta") != metadata or site.get("server") != tool.server_name
                        or site.get("tool") != tool._tool_name):
                    continue
            elif not MCPManager.get_server_route_info(tool.server_name).get("user_callable", False):
                continue
            if self._tool_matches_allowed(tool, allowed):
                visible.append(tool)
        return visible

    def unavailable_servers(self, agent: AgentInfo, servers):
        """Filter status-only rows. A method grant cannot identify an offline server."""
        from .site_targets import current_catalog

        if current_catalog() is not None or getattr(agent, "tool_scopes", ()):
            return
        allowed = self._agent_allowlist(agent.name)
        for server in servers:
            if allowed != "all" and not (isinstance(allowed, list) and server in allowed):
                continue
            if not self._scope_allows(agent, f"mcp_{server}_*"):
                continue
            route = MCPManager.get_server_route_info(server)
            if route.get("user_callable", False):
                yield server, route

    def _configured_allowed_tools(self, agent_name: str) -> Optional[list[str] | str]:
        try:
            from ..agent.agents import BuiltinAgents

            from ..runtime.workspace_registry import plugin_workspace
            from .site_targets import current_catalog

            if current_catalog() is not None:
                workdir = os.getenv("TCODE_CONFIG_ROOT") or os.getenv("TCODE_WORKDIR")
            else:
                workdir = plugin_workspace.get() or os.getenv("TCODE_WORKDIR") or os.getcwd()
            config = BuiltinAgents.get_agent_mcp_config(agent_name, workdir=workdir)
        except Exception:
            return []
        if not isinstance(config, dict) or "allowed_tools" not in config:
            return None
        raw_allowed = config.get("allowed_tools")
        if raw_allowed == "all":
            return "all"
        if not isinstance(raw_allowed, list) or not all(isinstance(item, str) for item in raw_allowed):
            return []
        return [item.strip() for item in raw_allowed if item.strip()]

    @staticmethod
    def _tool_matches_allowed(tool: MCPTool, allowed_tools: list[str] | str) -> bool:
        return allows_mcp_tool(allowed_tools, tool.server_name, tool._tool_name)


async def get_agent_specific_mcp_manager() -> AgentSpecificMCPManager:
    await MCPManager.initialize()
    return AgentSpecificMCPManager()
