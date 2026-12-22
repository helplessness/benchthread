"""Write tool - Write content to a file"""

from typing import Any

from ..base import Tool, ToolContext, ParameterSchema
from ..path_policy import authorize_workspace_io_path, write_mode_after_read
from ...types import ToolResult


class WriteParameters(ParameterSchema):
    """Parameters for write tool"""

    content: str
    filePath: str


class WriteTool(Tool):
    """Write content to a file"""

    @property
    def id(self) -> str:
        return "write"

    @property
    def description(self) -> str:
        return """Write content to a file. Creates the file if it doesn't exist, or overwrites existing content.

Use this for:
- Creating new files
- Writing complete file content
- Overwriting files when needed

IMPORTANT:
- Use relative paths: "src/main.py" NOT "workdir/src/main.py"
- In sandbox mode, writes must stay inside the active workspace; use /workspace/... for sandbox-visible files
- Parent directories are created automatically
- For editing existing files, prefer the Edit tool
- NEVER use for file operations that should use bash (cat <<EOF, echo >)

Code Style:
- Do NOT add comments unless explicitly requested
- Follow existing code conventions in the project
- Use appropriate file extensions (.py, .ts, .js, .md, etc.)

Examples:
✓ Create Python module: filePath="src/utils.py"
✓ Create config: filePath="config.json"
✓ Create documentation: filePath="docs/guide.md"
✗ Don't use for: appending to logs, modifying existing code (use edit instead)
"""

    @property
    def parameters(self) -> type:
        return WriteParameters

    async def execute(self, args: dict[str, Any], context: ToolContext) -> ToolResult:
        parsed = WriteParameters(**args)
        decision = await authorize_workspace_io_path(
            parsed.filePath,
            context,
            tool_id=self.id,
            operation="write",
            arguments={"content": parsed.content},
        )
        if decision.blocked:
            return ToolResult(
                title=decision.display_path,
                output="",
                error=decision.reason,
                metadata=decision.metadata,
            )
        if decision.host_path.suffix.lower() in {'.md', '.txt'}:
            from ...research.citations import repair_knowledge_delimiters
            parsed.content, repairs = repair_knowledge_delimiters(parsed.content, context.messages)
            if repairs:
                decision.metadata['citation_format_repairs'] = repairs
        from ...runtime.sandbox.base import file_isolation_enabled

        mode = write_mode_after_read(context, decision)
        if mode == "read_required":
            return ToolResult(
                title=decision.display_path, output="",
                error="本次未写入。目标要求先直接读取同一路径，只有确认文件不存在后才能新建。若已存在请保留原件并停止。",
                metadata={**decision.metadata, "target_read_required": True},
            )
        if mode is None:
            return ToolResult(title=decision.display_path, output="", error="目标路径已变化，未覆盖已有内容。",
                              metadata=decision.metadata)
        report = (context.extra or {}).get("__exclusive_report__")
        if report is not None:
            if (report != (parsed.filePath, parsed.content) or decision.relative_path != parsed.filePath):
                return ToolResult(title=decision.display_path, output="", error="写入内容或路径已变化，请重新确认。")
            mode = "x"  # A race after local approval must never overwrite an existing file.
        if file_isolation_enabled() and not decision.host_access:
            from ..sandbox_file_io import run_sandbox_file_io

            return await run_sandbox_file_io(
                operation="write",
                decision=decision,
                context=context,
                arguments={"content": parsed.content, **({"exclusive": True} if mode == "x" else {})},
            )
        filepath = decision.host_path

        try:
            parent_dir = filepath.parent
            if parent_dir:
                parent_dir.mkdir(parents=True, exist_ok=True)

            from ...workspace.write_receipt import capture
            with capture(context, decision, parsed.content), open(filepath, mode, encoding="utf-8") as f:
                f.write(parsed.content)

            return ToolResult(
                title=decision.display_path,
                output=f"File written successfully: {decision.display_path}",
                metadata=decision.metadata,
            )
        except FileExistsError:
            return ToolResult(
                title=decision.display_path, output="", error="新建失败，目标路径已被占用，未覆盖已有内容。",
                metadata=decision.metadata,
            )
        except Exception as e:
            return ToolResult(
                title=decision.display_path,
                output="",
                error=str(e),
                metadata=decision.metadata,
            )

    @classmethod
    def register(cls):
        from ..registry import ToolRegistry

        ToolRegistry.register(cls())
