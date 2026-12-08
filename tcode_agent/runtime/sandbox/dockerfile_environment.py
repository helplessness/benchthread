"""Offline Dockerfile builds using the desktop Docker daemon's pinned source policy."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
import posixpath
import re
import uuid

from .container_environment import _LOCKS, _docker, _publish_receipt, _receipt, _reference, _repository, container_environment
from .desktop_container import configured_runtimes, desktop_image_id, local_docker_cli

_MAX_IMAGE_BYTES = 3 * 1024 * 1024 * 1024


def project_build(configuration: dict, config_path: Path, project: Path) -> tuple[str, str, list[str]]:
    build = configuration.get("build")
    if not isinstance(build, dict):
        raise ValueError("Dev Container build 需要本地 Dockerfile")
    if unsupported := set(build) - {"dockerfile", "context", "args", "target"}:
        raise ValueError("当前不支持的 Dockerfile 构建设置：" + ", ".join(sorted(unsupported)))

    def local_path(key: str, default: str) -> str:
        value = build.get(key, default)
        if not isinstance(value, str) or not value or "://" in value or "\\" in value or Path(value).is_absolute():
            raise ValueError("Dockerfile 与构建上下文必须是项目内的相对路径")
        normalized = Path(posixpath.normpath(str(config_path.parent / value)))
        if normalized.is_absolute() or ".." in normalized.parts or not normalized.is_relative_to(project):
            raise ValueError("Dockerfile 与构建上下文不可超出项目目录")
        return normalized.as_posix()

    options: list[str] = []
    target = build.get("target")
    if target is not None:
        if not isinstance(target, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", target):
            raise ValueError("Dockerfile 构建目标无效")
        options.extend(["--target", target])
    args = build.get("args", {})
    if not isinstance(args, dict) or len(args) > 60:
        raise ValueError("Dockerfile build.args 需要提供受限的键值映射")
    for key, value in sorted(args.items()):
        if (
            not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", key)
            or key.upper().startswith(("BUILDKIT_", "BUILDX_", "DOCKER_", "APT_CONFIG"))
            or key.upper() in {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"}
            or not isinstance(value, str) or len(value) > 4096 or "\0" in value
        ):
            raise ValueError("Dockerfile 构建参数无效或为平台保留参数")
        options.extend(["--build-arg", f"{key}={value}"])
    return local_path("dockerfile", "Dockerfile"), local_path("context", "."), options


def builtin_dockerfile(content: bytes) -> bytes:
    lines = content.decode("utf-8-sig").splitlines(keepends=True)
    for index, line in enumerate(lines):
        directive = re.match(r"^[ \t]*#[ \t]*syntax[ \t]*=[ \t]*(.*?)\s*$", line, flags=re.IGNORECASE)
        if directive:
            if directive[1] not in {"docker/dockerfile:1", "docker.io/docker/dockerfile:1"}:
                raise ValueError("Dockerfile 使用未获准的构建前端")
            # Use the trusted frontend shipped with the local BuildKit daemon.
            lines[index] = "\n"
    return "".join(lines).encode()


def _docker_source(image: str) -> str:
    name, _, digest = image.partition("@")
    leading, separator, _ = name.partition("/")
    if not separator or not ("." in leading or ":" in leading or leading == "localhost"):
        name = "docker.io/" + name if separator else "docker.io/library/" + name
    elif leading == "index.docker.io":
        name = "docker.io/" + name.split("/", 1)[1]
    if name.count("/") == 1 and name.startswith("docker.io/"):
        name = name.replace("docker.io/", "docker.io/library/", 1)
    if ":" not in name.rsplit("/", 1)[-1] and not digest:
        name += ":latest"
    return "docker-image://" + (f"{name}@{digest}" if digest else name)


async def prepare_dockerfile_environment(
    workspace: Path, stage: Path, hashes: dict[str, str], dockerfile: bytes, options: list[str],
    runtime: str, *, assert_active, approve,
) -> tuple[str, bool, str]:
    cli = local_docker_cli()
    sources: dict[str, str] = {}
    in_use: dict[str, str] = {}
    for profile, image in configured_runtimes().items():
        try:
            digest = await desktop_image_id(profile)
        except ValueError:
            if profile == runtime:
                raise
            continue
        sources[profile] = digest
        in_use[_docker_source(image)] = digest
    selected = runtime or ("default" if "default" in sources else next(iter(sorted(sources)), ""))
    if selected not in sources:
        raise ValueError("Dockerfile 构建需要至少一个可用的可信本地镜像")
    base = sources[selected]
    state = json.dumps({
        "schema": 1, "runtime": selected, "build_sources": sources, "context": hashes,
        "dockerfile": hashlib.sha256(dockerfile).hexdigest(), "options": options,
    }, sort_keys=True)
    environment = "linux-" + hashlib.sha256(state.encode()).hexdigest()
    reference = _reference(workspace, environment)

    def rule(action, identifier, match="EXACT"):
        return {"action": action, "selector": {"identifier": identifier, "matchType": match}}

    rules = [rule("DENY", "*", "WILDCARD"), rule("ALLOW", "local://*", "WILDCARD")]
    for source, digest in in_use.items():
        if "@" in source:
            rules.append(rule("ALLOW", source))
        else:
            rules.append(rule("ALLOW", f"{source}@{digest}"))
            rules.append({
                **rule("CONVERT", source),
                "updates": {"identifier": f"{source}@{digest}"},
            })
    policy = stage / "source-policy.json"
    policy.write_text(json.dumps({"rules": rules}))
    definition = stage / "Dockerfile"
    definition.write_bytes(dockerfile)
    lock = _LOCKS.setdefault(reference, asyncio.Lock())
    async with lock:
        assert_active()
        try:
            await container_environment(workspace, environment, selected)
        except ValueError:
            pass
        else:
            return environment, True, selected

        if not await approve(selected):
            raise ValueError("Dockerfile 构建未获授权")
        assert_active()
        plugin = await _docker(cli, "info", "--format", '{{range .ClientInfo.Plugins}}{{if eq .Name "buildx"}}{{.Path}}{{end}}{{end}}')
        if not plugin or not Path(plugin).is_absolute() or Path(plugin).name != "docker-buildx":
            raise ValueError("本机 Docker 未安装 Buildx")
        config = stage / "docker-config"
        config.mkdir()
        (config / "config.json").write_text(json.dumps({"cliPluginsExtraDirs": [str(Path(plugin).parent)]}))
        assert_active()
        staging_reference = f"{_repository(workspace)}:building-{uuid.uuid4().hex}"
        ready = False
        try:
            await _docker(
                cli, "buildx", "build", "--builder", "default", "--network", "none", "--pull=false",
                "--provenance=false", "--load", "--progress", "plain",
                "--resource", "memory=2g", "--resource", "cpu-quota=200000",
                "--build-arg", f"BUILDKIT_CACHE_MOUNT_NS={_repository(workspace)}",
                "--file", str(definition), "--tag", staging_reference,
                *options, str(stage / "context"), timeout=600, assert_active=assert_active,
                env={"DOCKER_CONFIG": str(config), "EXPERIMENTAL_BUILDKIT_SOURCE_POLICY": str(policy)},
            )
            output = await _docker(cli, "image", "inspect", "--format", "{{.Id}} {{.Size}}", staging_reference)
            image, size = output.split()
            if not re.fullmatch(r"sha256:[0-9a-f]{64}", image) or not size.isdigit() or int(size) > _MAX_IMAGE_BYTES:
                raise ValueError("无法确认 Dockerfile 镜像或镜像超过 3 GiB")
            assert_active()
            await _docker(cli, "image", "tag", staging_reference, reference)
            assert_active()
            _publish_receipt(_receipt(workspace, environment), runtime=selected, base=base, image=image,
                             layered=True, build_sources=sources)
            ready = True
        finally:
            for temporary in ([staging_reference] if ready else [staging_reference, reference]):
                try:
                    await _docker(cli, "image", "rm", temporary)
                except (ValueError, OSError, TimeoutError):
                    pass
        return environment, False, selected
