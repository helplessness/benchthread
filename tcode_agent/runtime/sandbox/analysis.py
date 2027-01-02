"""A narrow ephemeral SandboxRuntime for declared relational checks.

Only the packaged worker is executable. Analysis source is a bounded SQL SELECT
from a closed compiler. The VM, input and result never enter a user directory.
"""

from __future__ import annotations

import asyncio
import ctypes
import hashlib
import json
import os
import platform
import sqlite3
import sys
import tempfile
from pathlib import Path

from .base import SandboxResult, SandboxSpec, WorkspacePathMap

LIMITS = {
    "cpu_seconds": 10,
    "memory_bytes": 256 * 1024 * 1024,
    "pids": 1,
    "stdout_bytes": 16384,
    "wall_seconds": 20,
    "network": "none",
    "writes": "result_pipe_only",
    "credentials": False,
}
PROFILE = "local-decision-sql/1"
WORKER = Path(__file__).with_name("analysis_worker.py")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def environment():
    """No subprocess or data access. Confirm OS and installed provider capabilities."""
    if (
        getattr(sys, "frozen", False)
        or sys.platform not in ("darwin", "linux")
        or sys.version_info < (3, 11)
        or os.geteuid() == 0
        or not WORKER.is_file()
        or not hasattr(sqlite3.Connection, "setlimit")
        or sqlite3.sqlite_version_info < (3, 32)
    ):
        raise PermissionError("当前环境不能确认本次隔离条件，只保留方案")
    import resource

    if not all(
        hasattr(resource, "RLIMIT_" + item)
        for item in ("CPU", "FSIZE", "NPROC", "DATA", "CORE")
    ):
        raise PermissionError("无法限制本次资源")
    try:
        if sys.platform == "darwin":
            _ = ctypes.CDLL("/usr/lib/libsandbox.dylib").sandbox_init
        else:
            _ = ctypes.CDLL("libseccomp.so.2").seccomp_init
    except (OSError, AttributeError) as exc:
        raise PermissionError("隔离环境不可用") from exc
    path = Path(sys.executable).resolve(strict=True)
    if not path.is_file() or not os.access(path, os.X_OK):
        raise PermissionError("分析环境不可用")
    stat = path.stat()
    return {
        "profile": PROFILE,
        "platform": sys.platform,
        "machine": platform.machine(),
        "kernel": platform.release(),
        "python": platform.python_version(),
        "sqlite": sqlite3.sqlite_version,
        "binary": sha(
            repr(
                (
                    str(path),
                    stat.st_dev,
                    stat.st_ino,
                    stat.st_size,
                    stat.st_ctime_ns,
                    stat.st_mtime_ns,
                )
            ).encode()
        ),
        "worker": sha(WORKER.read_bytes()),
        "limits": dict(LIMITS),
    }


def specification(approved, sql):
    root = Path("/")
    return SandboxSpec(
        tool_name=PROFILE,
        command="sealed-select",
        pathmap=WorkspacePathMap("isolated", root, "/"),
        host_cwd=root,
        container_cwd="/",
        timeout_seconds=LIMITS["wall_seconds"],
        network="none",
        memory="256m",
        cpus="1",
        pids_limit=1,
        read_only=True,
        user="unprivileged",
        expected_artifacts=["result.json"],
        metadata={"environment": approved, "source": sha(sql.encode())},
    )


class AnalysisRuntime:
    """Implements the one-shot operation only. No job control, shell or persistent mode."""

    def __init__(self, sql, rows, check):
        self.sql = sql
        self.rows = rows
        self.check = check

    async def run_once(self, spec: SandboxSpec) -> SandboxResult:
        env = environment()
        if spec != specification(env, self.sql):
            raise PermissionError("已确认的程序或隔离条件发生变化")
        worker = WORKER.read_bytes()
        if sha(worker) != env["worker"]:
            raise PermissionError("分析程序版本已变化")
        raw = json.dumps(
            {"sql": self.sql, "rows": self.rows},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode()
        if len(raw) > 8 * 1024 * 1024:
            raise ValueError("输入超过隔离上限")
        with tempfile.TemporaryDirectory(prefix="tcode-check-") as folder:
            self.check()
            proc = await asyncio.create_subprocess_exec(
                str(Path(sys.executable).resolve()),
                "-IBS",
                "-c",
                worker.decode(),
                spec.metadata["source"],
                cwd=folder,
                env={},
                close_fds=True,
                start_new_session=True,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                limit=LIMITS["stdout_bytes"] + 1,
            )
            try:
                async with asyncio.timeout(spec.timeout_seconds):

                    async def exchange():
                        proc.stdin.write(raw)
                        await proc.stdin.drain()
                        proc.stdin.close()
                        await proc.stdout.readexactly(LIMITS["stdout_bytes"] + 1)
                        raise ValueError("程序返回内容超过上限")

                    task = asyncio.create_task(exchange())
                    while not task.done():
                        await asyncio.wait({task}, timeout=0.25)
                        if not task.done():
                            self.check()
                    try:
                        task.result()
                    except asyncio.IncompleteReadError as exc:
                        result = exc.partial
                    if await proc.wait() != 0:
                        raise ValueError("核对失败或超限，已停止")
                    self.check()
                    return SandboxResult(
                        "completed",
                        0,
                        result.decode("utf-8"),
                        "",
                        metadata=spec.metadata,
                    )
            finally:
                if proc.returncode is None:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                await proc.wait()
                if "task" in locals():
                    if not task.done():
                        task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
