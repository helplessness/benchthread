"""Unified memory tool - read/write persistent memory."""

from typing import Any, Literal

from .memory_read import MemoryReadTool
from .memory_write import MemoryWriteParameters, MemoryWriteTool
from ..base import Tool, ToolContext
from ...types import ToolResult


class MemoryParameters(MemoryWriteParameters):
    action: Literal["read", "write", "update", "feedback"]
    query: str | None = None
    limit: int | None = 20
    level: str | None = "l1"
    filters: dict[str, Any] | None = None
    expand: list[str] | None = None  # memory IDs to expand to L2 detail


class MemoryTool(Tool):
    @property
    def id(self) -> str:
        return "memory"

    @property
    def description(self) -> str:
        return """Use the function named memory. Set action and scope in arguments.
Actions:
- read: query memories (query/limit). Returns ID and revision.
- write: new content verbatim, optional tags or timezone-aware expires_at. Omit memory_id and expected_revision.
- update: replace a memory (memory_id, expected_revision, content)
- feedback: rate one revision (memory_id, expected_revision, helpful)

Parameters:
- scope: auto | global | team | worker | session"""

    @property
    def parameters(self) -> type:
        return MemoryParameters

    async def execute(self, args: dict[str, Any], context: ToolContext) -> ToolResult:
        action = str(args.get("action") or "").strip().lower()
        if action not in {"read", "write", "update", "feedback"}:
            return ToolResult(title="Memory", output="", error=f"Unsupported action: {action}")
        parsed = MemoryParameters(**{**args, "action": action})
        if action == "read":
            return await MemoryReadTool().execute({
                "scope": parsed.scope, "query": parsed.query, "limit": parsed.limit,
                "level": parsed.level, "expand": parsed.expand, "filters": parsed.filters,
            }, context)
        return await MemoryWriteTool().execute({**args, "action": action}, context)

    @classmethod
    def register(cls):
        from ..registry import ToolRegistry

        ToolRegistry.register(cls())
