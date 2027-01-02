"""Glob tool - Find files by pattern"""

import glob as glob_module
import re
from pathlib import Path
from typing import Any

from ..base import Tool, ToolContext, ParameterSchema
from ..path_policy import (
    display_path_for_host_path,
    authorize_workspace_io_path,
    workspace_platform_path_access,
)
from ...types import ToolResult


class GlobParameters(ParameterSchema):
    """Parameters for glob tool"""

    pattern: str
    path: str | None = None


class GlobTool(Tool):
    """Find files by glob pattern"""

    @property
    def id(self) -> str:
        return "glob"

    @property
    def description(self) -> str:
        return (
            "Find files matching a glob pattern. Use patterns like "
            "'**/*.py' for all Python files recursively."
        )

    @property
    def parameters(self) -> type:
        return GlobParameters

    async def execute(self, args: dict[str, Any], context: ToolContext) -> ToolResult:
        parsed = GlobParameters(**args)
        pattern = parsed.pattern
        if context.desktop_permissions is not None and (
            Path(pattern).is_absolute() or ".." in Path(pattern).parts
        ):
            return ToolResult(title="Glob", output="", error="请在 path 中指定目录，并使用相对搜索模式。")
        decision = await authorize_workspace_io_path(
            parsed.path or ".",
            context,
            tool_id=self.id,
            operation="glob",
            arguments={"pattern": pattern},
        )
        if decision.blocked:
            return ToolResult(
                title=f"Glob: {pattern}",
                output="",
                error=decision.reason,
                metadata=decision.metadata,
            )
        from ...runtime.sandbox.base import file_isolation_enabled

        if file_isolation_enabled() and not decision.host_access:
            from ..sandbox_file_io import run_sandbox_file_io

            return await run_sandbox_file_io(
                operation="glob", decision=decision, context=context,
                arguments={"pattern": pattern}, title=f"Glob: {pattern}",
            )
        path = decision.host_path

        try:
            full_pattern = str(path / pattern)
            display_matches = [
                display_path_for_host_path(match, context)
                for match in sorted(glob_module.iglob(full_pattern, recursive=True))
                if workspace_platform_path_access(match, context) != "hidden"
                and (not decision.metadata.get("desktop_host")
                     or Path(match).resolve().is_relative_to(path))
            ]

            metadata = {"count": len(display_matches), **decision.metadata}
            if not display_matches and pattern not in {".", ".."} and re.fullmatch(r"[\w.-]{1,120}", pattern):
                metadata.update(ok=True, public_progress={
                    "finding": f"这次搜索的范围内没有找到 {pattern}。",
                    "source_refs": ["$call"], "epistemic_status": "unknown",
                })
            return ToolResult(
                title=f"Glob: {pattern}",
                output="\n".join(display_matches),
                metadata=metadata,
            )
        except Exception as e:
            return ToolResult(
                title=f"Glob: {pattern}",
                output="",
                error=str(e),
                metadata=decision.metadata,
            )

    @classmethod
    def register(cls):
        from ..registry import ToolRegistry

        ToolRegistry.register(cls())
