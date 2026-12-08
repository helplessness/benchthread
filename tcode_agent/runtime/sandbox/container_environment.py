"""Prepare a workspace-scoped Linux image from trusted profiles and local Debian packages."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import tempfile
import uuid
from weakref import WeakValueDictionary

from .desktop_container import configured_runtimes, desktop_image_id, docker_configuration

_ENVIRONMENT = re.compile(r"linux-[0-9a-f]{64}")
_LOCKS: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
_DOCKER_ENV = {"PATH": "/usr/bin:/bin", "LANG": "C"}
_MAX_LAYER_BYTES = 256 * 1024 * 1024


def devcontainer_configuration(content: bytes) -> dict:
    source = content.decode("utf-8-sig")
    # Dev Container configuration permits comments and trailing commas. Preserve
    # quoted strings, which may contain slashes and escaped quotes.
    source = re.sub(r'"(?:[^"\\]|\\.)*"|//[^\n]*|/\*[\s\S]*?\*/',
                    lambda match: match[0] if match[0].startswith('"') else ' ', source)
    source = re.sub(r'"(?:[^"\\]|\\.)*"|,(?=\s*[}\]])',
                    lambda match: match[0] if match[0].startswith('"') else '', source)
    config = json.loads(source)
    if not isinstance(config, dict) or len(config.keys() & {"image", "build", "dockerComposeFile"}) != 1:
        raise ValueError("Dev Container 需要声明 image、build 或 dockerComposeFile")
    from .project_setup import CREATE_HOOKS
    supported = {
        "image", "build", "name", "customizations", "forwardPorts", "portsAttributes",
        "otherPortsAttributes", "waitFor", "dockerComposeFile", "service", "runServices", *CREATE_HOOKS,
    }
    if unsupported := set(config) - supported:
        raise ValueError("Dev Container 包含当前后端尚未支持的设置：" + ", ".join(sorted(unsupported)))
    return config


def devcontainer_runtime(configuration: bytes | dict, requested: str) -> str:
    config = devcontainer_configuration(configuration) if isinstance(configuration, bytes) else configuration
    if not isinstance(config.get("image"), str):
        raise ValueError("Dev Container 的 image 必须是镜像名称")
    matches = [name for name, image in configured_runtimes().items() if image == config["image"]]
    if requested and requested not in matches:
        raise ValueError("Dev Container 镜像与所选工具链不匹配")
    if not matches:
        raise ValueError("Dev Container 声明的镜像需要先加入桌面可信工具链")
    return requested or ("default" if "default" in matches else sorted(matches)[0])


def _repository(workspace: Path) -> str:
    scope = hashlib.sha256(str(workspace).encode()).hexdigest()[:32]
    return f"tcode-prepared-{scope}"


def _reference(workspace: Path, environment: str) -> str:
    if not _ENVIRONMENT.fullmatch(environment):
        raise ValueError("未知 Linux 环境")
    return f"{_repository(workspace)}:{environment}"


def _receipt(workspace: Path, environment: str) -> Path:
    receipt = workspace / ".tcode" / "runtime" / "linux-environments" / f"{environment}.json"
    if receipt.resolve() != receipt:
        raise ValueError("Linux 环境缓存目录无效")
    return receipt


def _publish_receipt(receipt: Path, *, runtime: str, base: str, image: str, layered: bool, build_sources=None) -> None:
    receipt.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(mode="w", dir=receipt.parent, delete=False) as handle:
        staged = Path(handle.name)
    try:
        staged.write_text(json.dumps({
            "runtime": runtime, "base": base, "image": image, "layered": layered,
            **({"build_sources": build_sources} if build_sources else {}),
        }), encoding="utf-8")
        staged.replace(receipt)
    finally:
        staged.unlink(missing_ok=True)


async def _docker(cli, *args, timeout=15, assert_active=None, require_complete_output=False, env=None) -> str:
    process = await asyncio.create_subprocess_exec(
        *cli, *args, env={**_DOCKER_ENV, **(env or {})}, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, start_new_session=True,
    )

    async def collect():
        log = bytearray()
        truncated = False
        limit = 96 * 1024 if require_complete_output else 8192
        while chunk := await process.stdout.read(16_384):
            log.extend(chunk)
            if len(log) > limit:
                del log[:-limit]
                truncated = True
        await process.wait()
        if require_complete_output and truncated:
            raise ValueError("系统包解析结果超过大小限制")
        return log.decode(errors="replace").strip()

    output = asyncio.create_task(collect())
    try:
        async with asyncio.timeout(timeout):
            while not output.done():
                if assert_active:
                    assert_active()
                await asyncio.wait({output}, timeout=0.2)
            message = output.result()
    finally:
        if not output.done():
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        await asyncio.gather(output, return_exceptions=True)
    if process.returncode:
        raise ValueError(message[-1200:] or "本机 Docker 环境操作失败")
    return message


async def container_environment(workspace: Path, environment: str, runtime: str = "") -> tuple[str, str]:
    reference = _reference(workspace, environment)
    try:
        receipt = json.loads(_receipt(workspace, environment).read_bytes())
        selected, base, image = (receipt[key] for key in ("runtime", "base", "image"))
        if runtime and selected != runtime:
            raise ValueError
        if await desktop_image_id(selected) != base:
            raise ValueError
        for profile, digest in (receipt.get("build_sources") or {}).items():
            if profile != selected and await desktop_image_id(profile) != digest:
                raise ValueError
        if receipt["layered"]:
            cli, _ = docker_configuration(selected)
            actual = await _docker(cli, "image", "inspect", "--format", "{{.Id}}", reference)
            if actual != image:
                raise ValueError
        elif image != base:
            raise ValueError
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
            raise ValueError
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise ValueError("Linux 环境未准备完成、不属于当前工作区或工具链已变更") from exc
    return selected, image


async def prepare_container_environment(
    workspace: Path, runtime: str, debs: list[bytes], *, assert_active, apt_base: str = "",
) -> tuple[str, bool]:
    cli, _ = docker_configuration(runtime)
    base = await desktop_image_id(runtime)
    if apt_base and apt_base != base:
        raise ValueError("工具链在系统依赖解析后已变更，请重新准备")
    state = json.dumps({
        "schema": 1, "runtime": runtime, "base": base,
        "packages": [hashlib.sha256(pkg).hexdigest() for pkg in debs],
        **({"installer": "apt-offline"} if apt_base else {}),
    }, sort_keys=True)
    environment = "linux-" + hashlib.sha256(state.encode()).hexdigest()
    reference = _reference(workspace, environment)
    lock = _LOCKS.setdefault(reference, asyncio.Lock())
    async with lock:
        assert_active()
        try:
            await container_environment(workspace, environment, runtime)
        except ValueError:
            pass
        else:
            return environment, True

        receipt = _receipt(workspace, environment)
        if not debs:
            assert_active()
            _publish_receipt(receipt, runtime=runtime, base=base, image=base, layered=False)
            return environment, False

        name = "tcode-prepare-" + uuid.uuid4().hex
        committing = False
        ready = False
        # Avoid forwarding project files, credentials or the Docker socket.
        # Only the checked .deb bytes are made available to the setup process.
        with tempfile.TemporaryDirectory(prefix="tcode-linux-inputs-") as temp:
            source = Path(temp).resolve()
            for index, package in enumerate(debs):
                if not package.startswith(b"!<arch>\n"):
                    raise ValueError("系统依赖需要有效的 Debian .deb 软件包")
                (source / f"{index:03}.deb").write_bytes(package)
            installer = (
                '/usr/bin/apt-get -o Dir::Etc::sourcelist=- -o Dir::Etc::sourceparts=- '
                '--no-install-recommends --no-remove -y install'
                if apt_base else '/usr/bin/dpkg --install'
            )
            script = f'set -eu; DEBIAN_FRONTEND=noninteractive {installer} "$@"'
            try:
                await _docker(
                    cli, "create", "--name", name, "--pull", "never",
                    "--network", "none", "--user", "0:0", "--workdir", "/",
                    "--cap-drop", "ALL", "--cap-add", "CHOWN", "--cap-add", "DAC_OVERRIDE",
                    "--cap-add", "FOWNER", "--cap-add", "SETUID", "--cap-add", "SETGID",
                    "--cap-add", "SYS_CHROOT", "--security-opt", "no-new-privileges",
                    "--pids-limit", "128", "--memory", "2g", "--cpus", "2", "--log-driver", "none",
                    "--mount", f"type=bind,src={source},dst=/tcode-install,readonly",
                    "--label", "tcode.desktop.preparing=true", "--entrypoint", "/bin/sh", base,
                    "-c", script, "tcode-setup",
                    *(f"/tcode-install/{index:03}.deb" for index in range(len(debs))),
                    assert_active=assert_active,
                )
                await _docker(cli, "start", "-a", name, timeout=120, assert_active=assert_active)
                size = await _docker(cli, "inspect", "--size", "--format", "{{.SizeRw}}", name, assert_active=assert_active)
                if not size.isdigit() or int(size) > _MAX_LAYER_BYTES:
                    raise ValueError("系统依赖写入镜像超过 256 MiB")
                assert_active()
                committing = True
                image = await _docker(cli, "commit", name, reference, timeout=45)
                if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
                    raise ValueError("无法确认完成的 Linux 镜像")
                assert_active()
                _publish_receipt(receipt, runtime=runtime, base=base, image=image, layered=True)
                ready = True
            finally:
                try:
                    await _docker(cli, "rm", "-f", name)
                except (ValueError, OSError, TimeoutError):
                    pass
                if committing and not ready:
                    try:
                        await _docker(cli, "image", "rm", reference)
                    except (ValueError, OSError, TimeoutError):
                        pass
        return environment, False



async def purge_container_environments(workspace: Path) -> None:
    repository = _repository(workspace)
    # Workspace deletion fences new setup before calling this function. Wait
    # for in-flight preparation to observe the fence and remove its staging.
    for reference, lock in list(_LOCKS.items()):
        if reference.startswith(repository + ":"):
            async with lock:
                pass
    directory = workspace / ".tcode" / "runtime" / "linux-environments"
    if directory.resolve() != directory:
        raise ValueError("Linux 环境缓存目录无效")
    for receipt in directory.glob("linux-*.json"):
        if not _ENVIRONMENT.fullmatch(receipt.stem):
            continue
        path = _receipt(workspace, receipt.stem)
        data = json.loads(path.read_bytes())
        if data.get("layered"):
            # The cached image must still be removable if its original profile
            # was renamed or disabled after installation.
            from .desktop_container import local_docker_cli
            cli = local_docker_cli()
            reference = _reference(workspace, receipt.stem)
            listed = await _docker(cli, "image", "ls", "--filter", f"reference={reference}",
                                   "--format", "{{.Repository}}:{{.Tag}}")
            if reference in listed.splitlines():
                await _docker(cli, "image", "rm", reference)
        path.unlink(missing_ok=True)
    from .project_setup import purge_project_setups
    from .compose_environment import purge_compose_environments
    purge_project_setups(directory)
    purge_compose_environments(directory)
