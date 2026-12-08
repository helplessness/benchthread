"""Exec tool - start shell commands with process tracking."""

from typing import Literal

import asyncio
import os
import re
import shlex
from typing import Any

from pydantic import Field

from ..base import Tool, ToolContext, ParameterSchema
from ...types import ToolResult
from ...runtime.tool_progress import report_progress_line
from ...runtime.command_policy import authorize_command, denied_command_result
from ...runtime.desktop_permissions import has_full_access
from .process_runtime import ProcessRuntime
from ...skill.manager import SkillManager
from ...runtime.sandbox import (
    build_tool_sandbox_spec,
    get_sandbox_runtime,
    tool_should_run_in_sandbox,
)


class ExecParameters(ParameterSchema):
    """Parameters for exec tool."""

    command: str | None = None
    argv: list[str] | None = None
    environment: str | None = None
    backend: Literal["native", "linux"] | None = None
    runtime: str | None = None
    description: str | None = None
    workdir: str | None = None
    wait: bool | None = True    
    timeout: int | None = None
    service_ports: list[int] = Field(
        default_factory=list, max_length=4,
        description="For a desktop HTTP preview, list the service ports and set wait=false. No host port is opened.",
    )


class ExecTool(Tool):
    """Execute a command and manage it as a long-running process."""

    @property
    def id(self) -> str:
        return "exec"

    @property
    def description(self) -> str:
        description = """Run commands in the full workspace execution environment.
Use this instead of `execute_code` for third-party Python packages, dependency
installation, arbitrary modules, long-running computation, or background work.
When sandbox mode is enabled, commands use the workspace sandbox runtime and may
reuse its installed user dependencies. Set wait=false for background work, then
use `process` with the returned process_id for status/output/wait/terminate.
Set wait=true to block until completion (or timeout).
Pass argv for one program with literal arguments (for example ["python3", "-c", "..."]),
or command for shell syntax. Use exactly one. An exported workspace file in the
result can be linked directly; deliver it when it satisfies the request."""
        if os.environ.get("TCODE_DESKTOP_MANAGED") == "1":
            from ...runtime.sandbox.project_network_exec import PROJECT_TRANSFER_HELP
            return (
                "On desktop, for a background HTTP service or preview, set wait=false and service_ports to "
                "the listening ports on the initial exec call. Then process(action=request) provides a preview link "
                "without opening a host port. Serve on the container's loopback.\n"
                + description + "\n" + PROJECT_TRANSFER_HELP
                + "\nThe offline macOS workspace sandbox supports shell pipelines through command. Use argv for a single program. "
                "Desktop can also select a configured offline Linux image. Set backend explicitly to select a sandbox, "
                "and runtime to select a configured Linux toolchain. "
                "When a task provides a dependency manifest, prepare it with environment_prepare before installing or running project code. "
                "Pass the resulting environment identifier to exec. Run in the original project directory via workdir: each "
                "desktop job gets a private copy, leaving original files intact. Job outputs are published under artifacts/local "
                "and are available at the reported artifact paths. Recent published outputs in the same chat also appear "
                "at their original relative paths in subsequent private copies when no workspace file already exists there. "
                "Use workspace-relative paths or TALL_WORKSPACE inside scripts. "
                "For files needed only during one call, use \"$TMPDIR/name\" or read TMPDIR from the script environment. "
                "On macOS, /workspace is a tool path alias and is not a filesystem mount."
            )
        return description

    @property
    def parameters(self) -> type:
        return ExecParameters

    async def execute(self, args: dict[str, Any], context: ToolContext) -> ToolResult:
        parsed = ExecParameters(**args)
        argv = parsed.argv
        if argv is not None:
            if parsed.command is not None or not argv or not argv[0] or argv[0].startswith("-") or any("\0" in arg for arg in argv):
                return ToolResult(title="Invalid exec arguments", output="",
                                  error="Pass a nonempty argv instead of command.")
            parsed.command = shlex.join(argv)
        elif not parsed.command or not parsed.command.strip():
            return ToolResult(title="Invalid exec arguments", output="", error="Pass command or argv.")

        async def output_callback(source: str, line: str, seq: int) -> None:
            await report_progress_line(
                context,
                line,
                seq=seq,
                stream=source,
            )
        # If the command targets a skill directory and the skill declares a
        # preferred python interpreter in its SKILL.md frontmatter, prefer
        # invoking that interpreter. This helps honor `compatibility.python`.
        try:
            target_dir = None
            # prefer explicit workdir
            if parsed.workdir:
                target_dir = str(parsed.workdir)
            else:
                # match leading `cd <dir> && <rest>` patterns
                m = re.match(r"^\s*cd\s+([^&;]+)\s*&&\s*(.*)$", parsed.command)
                if m:
                    target_dir = m.group(1).strip().strip('"')

            if target_dir and argv is None:
                skill_md = os.path.join(target_dir, "SKILL.md")
                if os.path.isfile(skill_md):
                    try:
                        skill_info = SkillManager._parse_skill_file(skill_md)
                        if skill_info and isinstance(skill_info.metadata, dict):
                            # try nested compatibility.python, then top-level python
                            python_path = None
                            comp = skill_info.metadata.get("compatibility")
                            if isinstance(comp, dict):
                                python_path = comp.get("python")
                            # fallback to top-level key if parser flattened it
                            if not python_path:
                                python_path = skill_info.metadata.get("python")
                            if python_path and isinstance(python_path, str) and python_path.strip():
                                # replace first occurrence of plain 'python' with the full path
                                parsed_command = parsed.command
                                # handle cases where command uses 'python3' or 'python'
                                parsed_command = re.sub(r"\bpython3?\b", python_path, parsed_command, count=1)
                                parsed = ExecParameters(**{**args, "command": parsed_command})
                    except Exception:
                        pass
        except Exception:
            pass

        if parsed.service_ports:
            if parsed.wait is not False or any(
                not 1 <= port <= 65535 for port in parsed.service_ports
            ):
                return ToolResult(
                    title="Execution error", output="",
                    error="服务需要 wait=false 和有效的 TCP 端口",
                )
            parsed.backend = parsed.backend or "linux"

        if parsed.environment and os.environ.get("TCODE_DESKTOP_MANAGED") != "1":
            return ToolResult(title="Exec error", output="", error="当前执行后端不支持此已准备环境")

        if parsed.runtime and parsed.backend != "linux":
            return ToolResult(title="Execution error", output="", error="选择 Linux 工具链需要 backend=linux")
        if parsed.backend == "linux" and os.environ.get("TCODE_DESKTOP_MANAGED") != "1":
            return ToolResult(title="Execution error", output="", error="当前会话没有桌面 Linux 容器后端")
        from ...runtime.sandbox.project_network_exec import run_project_transfer
        transfer = None if parsed.environment or parsed.backend == "linux" or has_full_access(context) else await run_project_transfer(parsed, context, self.id)
        if transfer is not None:
            return transfer
        command_decision = await authorize_command(
            parsed.command,
            context=context,
            tool_name=self.id,
            requested_workdir=parsed.workdir,
            background=not bool(parsed.wait),
            desktop_backend=parsed.backend,
            prepared_environment=parsed.environment,
        )
        if not command_decision.allowed:
            return denied_command_result(
                command_decision,
                title=parsed.description or "Exec command",
            )

        if not command_decision.desktop_host and (parsed.backend == "linux" or parsed.environment or tool_should_run_in_sandbox(self.id, context)):
            phase = "build_spec"
            job = None
            managed = None
            try:
                spec = build_tool_sandbox_spec(
                    tool_name=self.id,
                    command=parsed.command,
                    requested_workdir=parsed.workdir,
                    timeout_seconds=parsed.timeout or (1800 if parsed.service_ports else None),
                    context=context,
                    metadata={
                        "description": parsed.description or "",
                        **({"direct_argv": argv} if argv else {}),
                        **({"prepared_environment": parsed.environment} if parsed.environment else {}),
                        **({"desktop_backend": parsed.backend} if parsed.backend else {}),
                        **({"desktop_runtime": parsed.runtime} if parsed.runtime else {}),
                        **({"service_ports": sorted(set(parsed.service_ports))} if parsed.service_ports else {}),
                    },
                )
                phase = "start_job"
                runtime = get_sandbox_runtime()
                job = await runtime.start_job(spec)
                phase = "register_job"
                managed = await ProcessRuntime.register_sandbox_job(
                    job=job,
                    command=parsed.command,
                    workdir=parsed.workdir,
                    owner=ProcessRuntime.owner_from_context(context),
                    output_callback=output_callback if parsed.wait else None,
                )
                if parsed.wait:
                    phase = "wait"
                    try:
                        await ProcessRuntime.wait(managed, timeout=spec.timeout_seconds)
                    except asyncio.CancelledError:
                        await ProcessRuntime.terminate(
                            managed.process_id,
                            owner=ProcessRuntime.owner_from_context(context),
                        )
                        raise
                    except asyncio.TimeoutError:
                        phase = "timeout_output"
                        output = await ProcessRuntime.output(managed, lines=5000)
                        managed.output_callback = None
                        return ToolResult(
                            title=parsed.description or "Exec timeout",
                            output=output,
                            error=(
                                f"Process still running after {spec.timeout_seconds}s. "
                                f"Use process tool with process_id={managed.process_id}."
                            ),
                            metadata={
                                "process_id": managed.process_id,
                                "sandbox": True,
                                "sandbox_job_id": managed.sandbox_job_id,
                                "container_id": managed.sandbox_container_id,
                                "container_name": managed.sandbox_container_name,
                                "status": managed.status,
                                "timed_out": True,
                                **dict(managed.sandbox_metadata or {}),
                            },
                        )
                    phase = "final_output"
                    output = await ProcessRuntime.output(managed, lines=5000)
                    result_error = None
                    if managed.status == "timed_out":
                        result_error = "Command timed out"
                    elif managed.status == "conflict":
                        result_error = output or "Workspace writeback conflict"
                    elif managed.status in {"terminated", "missing"}:
                        result_error = (
                            f"Sandbox command ended with status {managed.status}"
                        )
                    elif managed.returncode not in (None, 0) or managed.status == "failed":
                        result_error = f"Sandbox command failed (exit code: {managed.returncode})"
                    return ToolResult(
                        title=parsed.description or "Exec completed",
                        output=output,
                        error=result_error,
                        metadata={
                            "process_id": managed.process_id,
                            "sandbox": True,
                            "sandbox_job_id": managed.sandbox_job_id,
                            "container_id": managed.sandbox_container_id,
                            "container_name": managed.sandbox_container_name,
                            "status": managed.status,
                            "returncode": managed.returncode,
                            "wait_timeout_seconds": spec.timeout_seconds,
                            **dict(managed.sandbox_metadata or {}),
                        },
                    )
                return ToolResult(
                    title=parsed.description or "Exec started",
                    output=(
                        f"Started sandbox process.\n"
                        f"process_id: {managed.process_id}\n"
                        f"sandbox_job_id: {managed.sandbox_job_id}\n"
                        f"container_id: {managed.sandbox_container_id}\n"
                        f"command: {parsed.command}"
                    ),
                    metadata={
                        "process_id": managed.process_id,
                        "sandbox": True,
                        "sandbox_job_id": managed.sandbox_job_id,
                        "container_id": managed.sandbox_container_id,
                        "container_name": managed.sandbox_container_name,
                        "status": managed.status,
                        "command": parsed.command,
                        **dict(job.metadata or {}),
                    },
                )
            except Exception as exc:
                metadata: dict[str, Any] = {
                    "sandbox": True,
                    "sandbox_phase": phase,
                    "exception_type": type(exc).__name__,
                    "retryable": phase
                    in {"start_job", "wait", "final_output", "timeout_output"},
                }
                if job is not None:
                    metadata.update(
                        {
                            "sandbox_job_id": str(
                                getattr(job, "sandbox_job_id", "") or ""
                            ),
                            "container_id": str(getattr(job, "container_id", "") or ""),
                            "container_name": str(
                                getattr(job, "container_name", "") or ""
                            ),
                        }
                    )
                if managed is not None:
                    metadata.update(
                        {
                            "process_id": managed.process_id,
                            "sandbox_job_id": managed.sandbox_job_id,
                            "container_id": managed.sandbox_container_id,
                            "container_name": managed.sandbox_container_name,
                            "status": managed.status,
                            **dict(managed.sandbox_metadata or {}),
                        }
                    )
                return ToolResult(
                    title=parsed.description or "Exec error",
                    output="",
                    error=(
                        "Sandbox execution failed during "
                        f"{phase}: {ProcessRuntime.describe_error(exc)}"
                    ),
                    metadata=metadata,
                )

        if parsed.environment:
            return ToolResult(title="Exec error", output="", error="Python 环境只能在隔离沙箱中使用")

        try:
            managed = await ProcessRuntime.start(
                argv or parsed.command,
                command_decision.workdir,
                owner=ProcessRuntime.owner_from_context(context),
                output_callback=output_callback if parsed.wait else None,
                desktop_host=command_decision.desktop_host,
            )
        except (OSError, RuntimeError) as exc:
            return ToolResult(title=parsed.description or "Exec start failed", output="", error=str(exc))

        if not parsed.wait:
            return ToolResult(
                title=parsed.description or "Exec started",
                output=(
                    f"Started process.\n"
                    f"process_id: {managed.process_id}\n"
                    f"command: {parsed.command}"
                ),
                metadata={
                    "process_id": managed.process_id,
                    "status": managed.status,
                    "command": parsed.command,
                },
            )

        timeout = max(1, min(3600, int(parsed.timeout or 120)))
        try:
            await ProcessRuntime.wait(managed, timeout=timeout)
        except asyncio.CancelledError:
            await ProcessRuntime.terminate(
                managed.process_id,
                owner=ProcessRuntime.owner_from_context(context),
            )
            raise
        except asyncio.TimeoutError:
            output = await managed.snapshot_output(lines=200)
            managed.output_callback = None
            return ToolResult(
                title=parsed.description or "Exec timeout",
                output=output,
                error=(
                    f"Process still running after {timeout}s. "
                    f"Use process tool with process_id={managed.process_id}."
                ),
                metadata={
                    "process_id": managed.process_id,
                    "status": managed.status,
                    "timed_out": True,
                },
            )

        output = await managed.snapshot_output(lines=500)
        return ToolResult(
            title=parsed.description or "Exec completed",
            output=output,
            error=f"Command failed (exit code: {managed.returncode})" if managed.returncode not in (None, 0) else None,
            metadata={
                "process_id": managed.process_id,
                "status": managed.status,
                "returncode": managed.returncode,
                "wait_timeout_seconds": timeout,
            },
        )

    @classmethod
    def register(cls):
        from ..registry import ToolRegistry

        ToolRegistry.register(cls())
