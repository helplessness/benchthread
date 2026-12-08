"""Prepare Compose service definitions and run companions inside a job-owned network."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import tempfile

import yaml

from .container_environment import _LOCKS, _receipt, _repository, container_environment
from .desktop_container import local_docker_cli

_HANDLE = re.compile(r"linux-compose-[0-9a-f]{64}")
_SERVICE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,62}")
_ENV_KEY = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*")
_FIELDS = {"image", "build", "command", "entrypoint", "environment", "depends_on", "healthcheck", "expose"}


def compose_paths(value, config_path: Path, project: Path) -> list[str]:
    import posixpath

    paths = value if isinstance(value, list) else [value]
    if not paths or len(paths) > 4:
        raise ValueError("Compose 需要一到四份项目内配置文件")
    resolved = []
    for path in paths:
        if not isinstance(path, str) or not path.strip() or Path(path).is_absolute():
            raise ValueError("Compose 配置路径必须相对于 Dev Container 声明")
        target = Path(posixpath.normpath((config_path.parent / path).as_posix()))
        if ".." in target.parts or not target.is_relative_to(project):
            raise ValueError("Compose 配置超出项目目录")
        resolved.append(target.as_posix())
    return resolved


def _depends(value) -> dict[str, str]:
    if isinstance(value, list) and all(isinstance(name, str) for name in value):
        return dict.fromkeys(value, "service_started")
    if not isinstance(value, dict):
        raise ValueError("无效的 Compose depends_on")
    result = {}
    for name, detail in value.items():
        if not isinstance(detail, dict) or set(detail) - {"condition"}:
            raise ValueError("Compose 依赖仅支持 condition")
        condition = detail.get("condition", "service_started")
        if condition not in ("service_started", "service_healthy", "service_completed_successfully"):
            raise ValueError("无效的 Compose 服务就绪条件")
        result[name] = condition
    return result


def parse_compose(contents: list[bytes], main: str, run_services=None) -> list[dict]:
    definitions = {}
    for content in contents:
        try:
            source = content.decode("utf-8-sig")
            if any(isinstance(token, (yaml.AliasToken, yaml.AnchorToken)) for token in yaml.scan(source)):
                raise ValueError("Compose YAML 锚点与引用尚未支持")
            manifest = yaml.safe_load(source)
        except yaml.YAMLError as exc:
            raise ValueError("Compose YAML 格式无效") from exc
        if not isinstance(manifest, dict) or set(manifest) - {"services", "version", "name"}:
            raise ValueError("Compose 仅接受项目内服务声明")
        services = manifest.get("services")
        if not isinstance(services, dict) or not services or len(services) > 8:
            raise ValueError("Compose 需要一到八个服务")
        for name, fields in services.items():
            if not isinstance(name, str) or not _SERVICE.fullmatch(name) or not isinstance(fields, dict):
                raise ValueError("无效的 Compose 服务")
            if any(not isinstance(key, str) for key in fields):
                raise ValueError("无效的 Compose 服务字段")
            previous = definitions.get(name, {})
            overrides = dict(fields)
            if isinstance(previous.get("environment"), dict) and isinstance(fields.get("environment"), dict):
                overrides["environment"] = {**previous["environment"], **fields["environment"]}
            definitions[name] = {**previous, **overrides}

    if not isinstance(main, str) or main not in definitions:
        raise ValueError("Dev Container 的 service 必须匹配已有 Compose 服务")
    if len(definitions) > 8:
        raise ValueError("Compose 需要一到八个服务")
    if run_services is not None and (
        not isinstance(run_services, list) or any(not isinstance(name, str) for name in run_services)
    ):
        raise ValueError("无效的 Compose runServices 列表")

    ordered = {}
    pending = set()

    def resolve(name):
        if name in ordered:
            return
        if name in pending or name not in definitions:
            raise ValueError("Compose 依赖存在循环或引用未知服务")
        pending.add(name)
        raw = definitions[name]
        if unsupported := set(raw) - _FIELDS:
            raise ValueError(f"Compose 服务 {name} 包含当前后端不支持的字段：{', '.join(sorted(unsupported))}")
        if ("image" in raw) == ("build" in raw):
            raise ValueError(f"Compose 服务 {name} 需要声明 image 或 build")
        dependencies = _depends(raw.get("depends_on", []))
        if main in dependencies:
            raise ValueError("Compose 依赖服务不能依赖由当前命令启动的主服务")
        for dependency, condition in dependencies.items():
            resolve(dependency)
            if condition == "service_healthy" and not ordered[dependency]["health"]:
                raise ValueError(f"Compose 服务 {dependency} 需要声明 healthcheck")
        ordered[name] = _service(name, raw, dependencies)
        pending.remove(name)

    resolve(main)
    for name in definitions if run_services is None else run_services:
        resolve(name)
    return list(ordered.values())


def _command(value) -> list[str] | None:
    if value is None:
        return None
    if isinstance(value, str):
        value = shlex.split(value)
    if not isinstance(value, list) or any(not isinstance(arg, str) or "\0" in arg or "${" in arg for arg in value):
        raise ValueError("Compose 命令需要显式参数，且不读取宿主机变量")
    return value


def _service(name, raw, dependencies):
    environment = raw.get("environment", {})
    if isinstance(environment, list):
        if any(not isinstance(item, str) or "=" not in item for item in environment):
            raise ValueError("Compose 环境变量必须包含明确的值")
        environment = dict(item.split("=", 1) for item in environment)
    if not isinstance(environment, dict) or any(
        not isinstance(key, str) or not _ENV_KEY.fullmatch(key)
        or not isinstance(val, (str, int, float)) or "\0" in str(val) or "${" in str(val)
        for key, val in environment.items()
    ):
        raise ValueError("Compose 环境变量必须是明确的值，且不读取宿主机变量")
    health = raw.get("healthcheck") or {}
    if not isinstance(health, dict) or set(health) - {"test", "interval", "timeout", "retries", "start_period", "disable"}:
        raise ValueError("无效的 Compose healthcheck")
    check = health.get("test")
    flags = []
    if health.get("disable") is True or check == ["NONE"]:
        flags += ["--no-healthcheck"]
    elif check:
        if isinstance(check, str):
            test = check
        elif isinstance(check, list) and len(check) >= 2 and all(isinstance(arg, str) for arg in check):
            if check[0] not in ("CMD", "CMD-SHELL") or (check[0] == "CMD-SHELL" and len(check) != 2):
                raise ValueError("无效的 Compose 健康检查命令")
            test = shlex.join(check[1:]) if check[0] == "CMD" else check[1]
        else:
            raise ValueError("无效的 Compose 健康检查命令")
        if "\0" in test or "${" in test:
            raise ValueError("无效的 Compose 健康检查命令")
        flags += ["--health-cmd", test]
        for key in ("interval", "timeout", "start_period"):
            if key in health:
                if not isinstance(health[key], str) or not re.fullmatch(r"(?:[0-9]+(?:ns|us|ms|s|m|h))+", health[key]):
                    raise ValueError("无效的 Compose 健康检查时长")
                flags += ["--health-" + key.replace("_", "-"), health[key]]
        if "retries" in health:
            retries = health["retries"]
            if type(retries) is not int or not 1 <= retries <= 20:
                raise ValueError("无效的 Compose 健康检查重试次数")
            flags += ["--health-retries", str(retries)]
    return {
        "name": name,
        "environment": {key: str(value) for key, value in environment.items()},
        "command": _command(raw.get("command")), "entrypoint": _command(raw.get("entrypoint")),
        "depends": dependencies, "health": flags if "--health-cmd" in flags else [],
        "health_flags": flags,
        **{key: raw[key] for key in ("image", "build") if key in raw},
    }


def _cache_path(workspace: Path, environment: str) -> Path:
    if not _HANDLE.fullmatch(environment):
        raise ValueError("未知 Compose 环境")
    return _receipt(workspace, environment)


async def prepare_compose(workspace: Path, services, main, project: Path, *, assert_active):
    state = json.dumps({"schema": 1, "main": main, "project": project.as_posix(), "services": services}, sort_keys=True)
    environment = "linux-compose-" + hashlib.sha256(state.encode()).hexdigest()
    path = _cache_path(workspace, environment)
    lock = _LOCKS.setdefault(f"{_repository(workspace)}:{environment}", asyncio.Lock())
    async with lock:
        assert_active()
        if path.is_file() and path.read_text(encoding="utf-8") == state:
            return environment, True
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            temporary = Path(handle.name)
        try:
            temporary.write_text(state, encoding="utf-8")
            assert_active()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
    return environment, False


async def compose_environment(workspace: Path, environment: str, runtime: str):
    try:
        raw = _cache_path(workspace, environment).read_bytes()
        if hashlib.sha256(raw).hexdigest() != environment.removeprefix("linux-compose-"):
            raise ValueError("Compose 环境缓存完整性校验失败")
        state = json.loads(raw)
        for service in state["services"]:
            selected, image = await container_environment(workspace, service["base"])
            if service["digest"] != image:
                raise ValueError("Compose 镜像改变，请重新准备环境")
            if service["name"] == state["main"]:
                if runtime and selected != runtime:
                    raise ValueError("Compose 主服务与所选工具链不匹配")
                state.update(runtime=selected, image=image, environment=service["environment"])
        return state
    except (KeyError, OSError, TypeError, ValueError) as exc:
        raise ValueError(f"当前工作区无法加载 Compose 环境：{exc}") from exc


def compose_job(state: dict, identifier: str):
    cli = local_docker_cli()
    network = identifier + "-net"
    dependencies = {}
    for service in state["services"]:
        for name, condition in service["depends"].items():
            strongest = dependencies.get(name, condition)
            if {strongest, condition} == {"service_healthy", "service_completed_successfully"}:
                raise ValueError("同一 Compose 服务不能同时要求健康运行和退出成功")
            dependencies[name] = condition if strongest == "service_started" else strongest

    startup = [{"argv": [
        *cli, "network", "create", "--internal", "--opt",
        "com.docker.network.bridge.gateway_mode_ipv4=isolated",
        "--label", "tcode.desktop.isolated=true", network,
    ]}]
    cleanup = [[*cli, "network", "rm", network]]
    for index, service in enumerate(state["services"]):
        name = service["name"]
        if name == state["main"]:
            continue
        container = f"{identifier}-side-{index}"
        args = [
            *cli, "run", "-d", "--name", container, "--pull", "never", "--init",
            "--network", network, "--network-alias", name, "--dns", "127.0.0.1", "--read-only", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "--pids-limit", "96", "--memory", "768m",
            "--cpus", "1", "--log-driver", "none", "--tmpfs", "/tmp:rw,nosuid,nodev,size=128m",
            "--user", f"{os.getuid()}:{os.getgid()}",
            "--label", "tcode.desktop.isolated=true",
            *service["health_flags"],
        ]
        for key, value in service["environment"].items():
            args.extend(["--env", f"{key}={value}"])
        entrypoint = service["entrypoint"]
        if entrypoint is not None:
            args.extend(["--entrypoint", entrypoint[0] if entrypoint else ""])
        args.extend([service["digest"], *(entrypoint or [])[1:], *(service["command"] or [])])
        startup.append({
            "argv": args,
            "check": [*cli, "inspect", "--format", "{{json .State}}", container],
            "condition": dependencies.get(name, "service_started"),
            "service": name,
        })
        cleanup.insert(0, [*cli, "rm", "-fv", container])
    return network, startup, cleanup


def purge_compose_environments(directory: Path) -> None:
    for path in directory.glob("linux-compose-*.json"):
        if _HANDLE.fullmatch(path.stem):
            path.unlink(missing_ok=True)
