"""Inspect-file tool - bounded metadata and format preflight."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from ..base import ParameterSchema, Tool, ToolContext
from ..file_inspection import inspect_file_bounded
from ..path_policy import resolve_workspace_io_path
from ...types import ToolResult


class InspectFileParameters(ParameterSchema):
    filePath: str
    headBytes: int | None = None
    tailBytes: int | None = None
    previewChars: int | None = None


class InspectFileTool(Tool):
    """Inspect one file using a fixed-size head/tail sample."""

    @property
    def id(self) -> str:
        return "inspect_file"

    @property
    def description(self) -> str:
        return """Inspect a file before choosing how to read or parse it.

The tool obtains file size and reads only a bounded head/tail sample. It does
not scan the whole file, count every line, or compute a full-file hash. Use it
when a file's size, encoding, or format is unknown, especially before reading a
large attachment. The result recommends bounded Read, targeted search, or a
format-specific parser."""

    @property
    def parameters(self) -> type:
        return InspectFileParameters

    async def execute(self, args: dict[str, Any], context: ToolContext) -> ToolResult:
        parsed = InspectFileParameters(**args)
        decision = resolve_workspace_io_path(
            parsed.filePath,
            context,
            tool_id=self.id,
            operation="read",
        )
        if decision.blocked:
            return ToolResult(
                title=decision.display_path,
                output="",
                error=decision.reason,
                metadata=decision.metadata,
            )

        try:
            inspection = await asyncio.to_thread(
                inspect_file_bounded,
                decision.host_path,
                head_bytes=parsed.headBytes,
                tail_bytes=parsed.tailBytes,
                preview_chars=parsed.previewChars,
            )
            payload = inspection.metadata(include_preview=True)
            payload["path"] = decision.display_path
            inspection_metadata = inspection.metadata(include_preview=False)
            inspection_metadata["path"] = decision.display_path
            return ToolResult(
                title=decision.display_path,
                output=json.dumps(payload, ensure_ascii=False, indent=2),
                metadata={
                    "inspection": inspection_metadata,
                    "boundedInspection": True,
                    **decision.metadata,
                },
            )
        except FileNotFoundError:
            return ToolResult(
                title=decision.display_path,
                output="",
                error=f"File not found: {decision.display_path}",
                metadata={**decision.metadata, 'workspace_file_missing': True},
            )
        except Exception as exc:
            return ToolResult(
                title=decision.display_path,
                output="",
                error=str(exc),
                metadata=decision.metadata,
            )

    @classmethod
    def register(cls):
        from ..registry import ToolRegistry

        ToolRegistry.register(cls())


__all__ = ["InspectFileTool"]
