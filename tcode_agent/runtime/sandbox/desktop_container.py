"""Build an offline Linux VM job over a private desktop workspace snapshot."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import re
import shutil

from .base import SandboxSpec


def configured_runtimes() -> dict[str, str]:
    """Only trusted desktop configuration can add locally available images."""
    try:
        entries = json.loads(os.environ.get("TCODE_DESKTOP_CONTAINER_PROFILES", "{}"))
    except ValueError as exc:
        raise ValueError("桌面 Linux 工具链配置不是有效的 JSON") from exc
    if not isinstance(entries, dict):
        raise ValueError("桌面 Linux 工具链配置需要名称和镜像映射")
    default = os.environ.get("TCODE_DESKTOP_CONTAINER_IMAGE", "").strip()
    if default:
        entries["default"] = default
    for name, image in entries.items():
        if (
            not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", name)
            or not isinstance(image, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9./:@_-]*", image)
        ):
            raise ValueError("桌面 Linux 工具链配置包含无效名称或镜像")
    return entries


def docker_configuration(runtime: str = "default") -> tuple[list[str], str]:
    image = configured_runtimes().get(runtime)
    if not image:
        raise ValueError(f"桌面 Linux 工具链未配置：{runtime}")
    return local_docker_cli(), image


def local_docker_cli() -> list[str]:
    docker = shutil.which("docker")
    if not docker or not Path("/var/run/docker.sock").exists():
        raise ValueError("桌面 Linux 容器需要已启动的本机 Docker")
    return [docker, "--host", "unix:///var/run/docker.sock"]


async def desktop_image_id(runtime: str = "default") -> str:
    cli, image = docker_configuration(runtime)
    process = await asyncio.create_subprocess_exec(
        *cli, "image", "inspect", "--format", "{{.Id}}", image,
        env={"PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8"},
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), 10)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    result = stdout.decode(errors="replace").strip()
    if process.returncode or not re.fullmatch(r"sha256:[0-9a-f]{64}", result):
        raise ValueError("桌面 Linux 容器镜像不可用")
    return result


def container_command(
    spec: SandboxSpec,
    work: Path,
    identifier: str,
    *,
    runtime: str = "default",
    image_id: str | None = None,
    node_mount: tuple[Path, str] | None = None,
    setup: bool = False,
    compose_network: str | None = None,
    compose_service: str = "",
    compose_env: dict[str, str] | None = None,
) -> tuple[list[str], list[str]]:
    cli, image = docker_configuration(runtime)
    if image_id:
        image = image_id
    if spec.mounts or spec.pathmap.container_workspace != "/workspace" or "," in str(work):
        raise ValueError("桌面 Linux 容器只支持私有工作区副本")
    env = ["HOME=/tmp", "LANG=C.UTF-8", "TALL_WORKSPACE=/workspace", "TMPDIR=/tmp"]
    uid = os.getuid()
    if uid == 0:
        raise ValueError("桌面容器运行器必须以普通用户启动")
    args = [
        *cli, "run", "--name", identifier, "--rm", "--pull", "never", "--init",
        "--network", compose_network or "none", "--read-only", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges", "--pids-limit", "128",
        "--memory", "2g", "--cpus", "2", "--log-driver", "none",
        "--user", f"{uid}:{os.getgid()}",
        "--tmpfs", "/tmp:rw,nosuid,nodev,size=256m",
        "--mount", f"type=bind,src={work},dst=/workspace",
        "--workdir", spec.container_cwd,
        "--label", "tcode.desktop.isolated=true",
    ]
    if setup:
        args.extend(["--ulimit", "fsize=67108864:67108864", "--label", "tcode.desktop.preparing=true"])
    if compose_network:
        if compose_network != identifier + "-net":
            raise ValueError("无效的 Compose 任务网络")
        args.extend(["--network-alias", compose_service, "--dns", "127.0.0.1"])
        env.extend(f"{key}={value}" for key, value in (compose_env or {}).items())
    for value in env:
        args.extend(["--env", value])
    if node_mount:
        source, destination = node_mount
        if "," in str(source) or "," in destination:
            raise ValueError("Node.js 依赖路径无效")
        args.extend(["--mount", f"type=bind,src={source},dst={destination},readonly"])
    direct = spec.metadata.get("direct_argv") if spec.tool_name == "exec" else None
    if direct:
        argv = [str(value) for value in direct]
        args.extend(["--entrypoint", argv[0], image, *argv[1:]])
    else:
        args.extend(["--entrypoint", "/bin/bash", image, "--noprofile", "--norc", "-c", spec.command])
    return args, [*cli, "rm", "-f", identifier]


def validate_service_request(port: int, path: str) -> None:
    if (
        not 1 <= port <= 65535 or not path.startswith("/") or path.startswith("//")
        or len(path) > 2048 or not re.fullmatch(r"[!-~]+", path)
        or "\\" in path or "#" in path
    ):
        raise ValueError("服务请求需要有效端口和 HTTP 路径，例如 /health")


async def request_container_http(
    identifier: str, runtime: str, port: int, path: str,
) -> tuple[int, str, bytes]:
    """Read HTTP from the job's loopback, leaving all host networking disabled."""
    if not re.fullmatch(r"native-[0-9a-f]{32}", identifier):
        raise ValueError("无效的桌面服务任务")
    validate_service_request(port, path)
    cli, _ = docker_configuration(runtime)
    limit = 512 * 1024
    process = await asyncio.create_subprocess_exec(
        *cli, "exec", "--workdir", "/", identifier, "/usr/bin/curl", "-q",
        "--silent", "--globoff", "--noproxy", "*", "--proto", "=http", "--path-as-is",
        "--connect-timeout", "2", "--max-time", "4", "--max-filesize", str(limit),
        "--write-out", "\n%{http_code}\n%{content_type}",
        "--", f"http://127.0.0.1:{port}{path}",
        env={"PATH": "/usr/bin:/bin", "LANG": "C"},
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        async with asyncio.timeout(6):
            buffer = bytearray()
            while chunk := await process.stdout.read(16_384):
                buffer.extend(chunk)
                if len(buffer) > limit + 1024:
                    raise ValueError("服务响应超过 512 KiB")
            await process.wait()
    finally:
        if process.returncode is None:
            process.kill()
            await process.communicate()
    if process.returncode == 63:
        raise ValueError("服务响应超过 512 KiB")
    if process.returncode:
        raise ValueError("沙箱服务尚未就绪或在读取过程中退出")
    body, status, content_type = bytes(buffer).rsplit(b"\n", 2)
    if not re.fullmatch(rb"[1-5][0-9]{2}", status) or len(body) > limit:
        raise ValueError("无效或过大的沙箱服务响应")
    mime = content_type.decode("ascii", errors="replace").split(";", 1)[0].strip().lower()
    return int(status), mime, body
