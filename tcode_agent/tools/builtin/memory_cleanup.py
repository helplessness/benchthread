"""Memory cleanup tool — manual dedup, archive, and stats for global memory."""

from __future__ import annotations

from typing import Any

from ...memory.scoped import _agent_may_write_global
from ...memory.service import MemoryServiceError, ScopedMemoryService
from ..base import Tool, ToolContext, ParameterSchema
from ...types import ToolResult


class MemoryCleanupParameters(ParameterSchema):
    action: str  # stats | deduplicate | archive
    archive_days: int | None = 90  # days since last update for archive action
    similarity_threshold: float | None = 0.85  # threshold for deduplicate action


class MemoryCleanupTool(Tool):
    @property
    def id(self) -> str:
        return "memory_cleanup"

    @property
    def description(self) -> str:
        return """Manage global memory storage (stats, deduplicate, archive).

Actions:
- stats: show memory count, size, age distribution, source breakdown
- deduplicate: merge near-duplicate entries (similarity > threshold)
- archive: move old untagged entries to memory_archive.json

Archived entries are retained outside the active store."""

    @property
    def parameters(self) -> type:
        return MemoryCleanupParameters

    async def execute(self, args: dict[str, Any], context: ToolContext) -> ToolResult:
        parsed = MemoryCleanupParameters(**args)
        action = str(parsed.action or "").strip().lower()
        workdir = context.extra.get("workdir") if context.extra else None

        if action != "stats":
            allowed, reason = _agent_may_write_global(context.agent)
            if not allowed:
                return ToolResult(title=self.id, output="", error=reason)
        try:
            report = await ScopedMemoryService(workdir).maintain_global(
                action, threshold=parsed.similarity_threshold or 0.85, archive_days=parsed.archive_days or 90,
            )
        except (MemoryServiceError, ValueError) as exc:
            return ToolResult(title=self.id, output="", error=str(exc))
        if action == "stats":
            title = "Memory Stats"
            output = "\n".join([
                f"Total entries: {report['count']}", f"File size: {report['file_size_bytes'] / 1024:.1f} KB",
                "Sources:", *(f"  {key}: {value}" for key, value in report["sources"].items()),
                "Age distribution:", *(f"  {key}: {value}" for key, value in report["age_distribution"].items()),
                "Top tags: " + ", ".join(f"{k}({v})" for k, v in report["top_tags"].items()),
            ])
        else:
            title = "Memory Dedup" if action == "deduplicate" else "Memory Archive"
            output = (f"Merged {report['merged']} near-duplicate pairs." if action == "deduplicate"
                      else f"Archived {report['archived']} entries.")
            output += f"\nBefore: {report['before']} entries → After: {report['after']} entries."
        return ToolResult(title=title, output=output, metadata=report)

    @classmethod
    def register(cls):
        from ..registry import ToolRegistry

        ToolRegistry.register(cls())
