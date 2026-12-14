"""ACP v1 stdio MCP descriptor for the per-Run platform bridge."""

from __future__ import annotations

import sys


def platform_bridge_command() -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "--tcode-sidecar", "platform-bridge"]
    return [sys.executable, "-m", "tcode_agent.runtime.tool_bridge.server"]


def acp_mcp_server(*, socket_path: str, token: str) -> dict:
    command, *args = platform_bridge_command()
    return {
        "name": "tcode-platform",
        "command": command,
        "args": args,
        "env": [
            {"name": "TCODE_PLATFORM_BRIDGE_SOCKET", "value": socket_path},
            {"name": "TCODE_PLATFORM_BRIDGE_TOKEN", "value": token},
        ],
        "_meta": {"tcode": {"schema": "tcode.platform-bridge-mcp.v1"}},
    }


__all__ = ["acp_mcp_server", "platform_bridge_command"]
