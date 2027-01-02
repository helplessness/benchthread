"""Tool entrypoint for provisioning a workspace runtime."""

from __future__ import annotations

import hashlib
import os
import stat
import tempfile
from inspect import isawaitable
from pathlib import Path
from typing import Literal

from fastapi import HTTPException
from pydantic import Field

from ...runtime.command_policy import _permission_action
from ...runtime.desktop_permissions import ApprovalReview, approval_allowed
from ...runtime.execution_profile import profile_allows_tool
from ...runtime.tool_progress import report_progress_line
from ...runtime.sandbox.macos_native import MAX_BYTES, copy_tree
from ...runtime.sandbox.dockerfile_environment import builtin_dockerfile, prepare_dockerfile_environment, project_build
from ...runtime.sandbox.debian_dependencies import debian_packages
from ...runtime.sandbox.container_environment import container_environment, devcontainer_configuration, devcontainer_runtime, prepare_container_environment
from ...runtime.sandbox.compose_environment import compose_paths, parse_compose, prepare_compose
from ...runtime.sandbox.node_environment import node_runtime, prepare_node_environment
from ...runtime.sandbox.project_setup import prepare_project_setup, project_setup_script
from ...runtime.sandbox.python_environment import normalize_requirements, prepare_python_environment
from ...types import ToolResult
from ..base import ParameterSchema, Tool, ToolContext
from ..path_policy import resolve_workspace_io_path


class EnvironmentPrepareParameters(ParameterSchema):
    ecosystem: Literal["python", "node", "linux", "native"] = "python"
    project: str = "."
    runtime: str = ""
    devcontainer_file: str = ""
    dockerfile: str = ""
    build_context: str = ""
    compose_files: list[str] = Field(default_factory=list, max_length=4)
    compose_service: str = ""
    setup_command: str | list[str] | None = None
    setup_hosts: list[str] = Field(default_factory=list, max_length=3)
    system_packages_file: str = ""
    apt_packages: list[str] = Field(default_factory=list, max_length=100)
    system_packages: list[str] = Field(default_factory=list, max_length=100)
    archives: list[str] = Field(default_factory=list, max_length=100)
    requirements: list[str] = Field(default_factory=list, max_length=200)
    requirements_file: str = ""
    wheels: list[str] = Field(default_factory=list, max_length=100)


class EnvironmentPrepareTool(Tool):
    @property
    def id(self) -> str:
        return "environment_prepare"

    @property
    def description(self) -> str:
        return (
            "Prepare an isolated environment for a workspace project, script, or skill. "
            "For a normal Git repository, including one cloned earlier in this chat, use ecosystem=native with "
            "its project path and setup_command from its README. No Docker or BenchThread-specific project file is required. "
            "If setup needs to download dependencies, list only the required HTTPS registry hosts in setup_hosts "
            "(pypi.org, files.pythonhosted.org or registry.npmjs.org). Subsequent exec and bash use the same worktree. "
            "For Python, supply requirements_file or exact requirements, with optional local wheels. "
            "For Node.js, select ecosystem=node and set project to the workspace-relative directory "
            "containing package.json and package-lock.json. Specify an optional configured runtime profile "
            "or let the platform match engines.node. Local npm tarballs may be supplied in archives. "
            "For Linux projects, select ecosystem=linux, point devcontainer_file to an image-based "
            "Dev Container configuration (image or local Dockerfile build) or supply dockerfile and "
            "build_context for a project without a Dev Container file. Project paths may be relative to the "
            "workspace or to project. Supply local .deb files through "
            "system_packages or a project-relative list in system_packages_file. "
            "Use apt_packages to resolve Debian packages by name or name=version from the approved archive. "
            "Dev Container create-phase scripts run offline after approval and are reused with the environment. "
            "A Dev Container can also reference Compose files. Run commands in the selected service using the "
            "returned environment. Compose dependencies are reachable by service name inside the isolated network. "
            "For Compose projects without Dev Container configuration, use compose_files and compose_service. "
            "For a project without Dev Container configuration, setup_command can run an offline script or argv in that project. "
            "Pass the original workspace project path directly; it does not need to be copied in a separate exec call. "
            "Missing dependencies require network approval. Reuse the returned environment with exec or "
            "bash, using backend=linux for Node.js and Linux environments. Python environments also work with skill_run. "
            "Available in the macOS desktop runtime."
        )

    def available_to_agent(self, agent_name: str) -> bool:
        return os.environ.get("TCODE_DESKTOP_MANAGED") == "1"

    @property
    def parameters(self) -> type:
        return EnvironmentPrepareParameters

    @property
    def permission_dependencies(self) -> tuple[str, ...]:
        return ("read",)

    async def execute(self, args: dict, context: ToolContext) -> ToolResult:
        parsed = EnvironmentPrepareParameters(**args)
        name = {"python": "Python", "node": "Node.js", "linux": "Linux", "native": "本机项目"}[parsed.ecosystem]
        title = f"准备 {name} 环境"
        extra = context.extra or {}
        if os.environ.get("TCODE_DESKTOP_MANAGED") != "1" or os.environ.get("TCODE_DESKTOP_NATIVE_READY") != "1":
            return ToolResult(title=title, output="", error="当前执行后端不支持此环境准备工具")
        from ...server import managed_files, project_files, project_roots, workdirs

        try:
            if not (extra.get("command_policy") or {}).get("allow_dependency_install", True):
                raise ValueError("当前策略禁止安装依赖")
            owner = {key: extra.get(key) for key in ("tenant_id", "user_id", "workspace_id")}
            if not all(owner.values()):
                raise ValueError("环境准备缺少工作区身份")
            scope = workdirs.resolve_workspace_context(**owner)
            runtime = os.environ["TCODE_WORKDIR"]
            workspace = workdirs.resolve_user_workdir_path(runtime, scope.workspace_id, tenant_id=scope.tenant_id, user_id=scope.user_id).resolve(strict=True)

            def assert_active():
                if context.abort and context.abort.is_set():
                    raise ValueError("任务已取消")
                workdirs.assert_workspace_active(runtime, scope)

            def read_input(path: str, limit: int) -> bytes:
                resolved = resolve_workspace_io_path(path, context, tool_id="environment_prepare", operation="read")
                if resolved.blocked:
                    raise ValueError(resolved.reason)
                grant = project_files.selected_tool_grant(resolved, extra)
                if grant:
                    with project_files.opened(grant, resolved.relative_path, environment=True) as descriptor:
                        with os.fdopen(os.dup(descriptor), "rb") as stream:
                            data = stream.read(limit + 1)
                else:
                    if not resolved.host_path.is_relative_to(workspace):
                        raise ValueError("依赖文件须在工作区或已授权的项目目录中")
                    with managed_files.opened(workspace, resolved.host_path) as stream:
                        data = stream.read(limit + 1)
                if len(data) > limit:
                    raise ValueError("依赖输入文件过大")
                return data

            def project_directory(path):
                source = resolve_workspace_io_path(path, context, tool_id="environment_prepare", operation="read")
                if source.blocked:
                    raise ValueError(source.reason)
                grant = project_files.selected_tool_grant(source, extra)
                relative = source.relative_path
                if not grant:
                    if not source.host_path.is_relative_to(workspace):
                        raise ValueError("项目目录须在工作区或已授权项目目录中")
                    info = workspace.stat()
                    grant = {"path": workspace, "device": info.st_dev, "inode": info.st_ino}
                    relative = source.host_path.relative_to(workspace).as_posix()
                return grant, "" if relative == "." else relative

            async def build_environment(dockerfile_path, context_path, options, selected):
                if (not profile_allows_tool(str(extra.get("execution_profile") or ""), "exec")
                        or _permission_action(context, "exec") == "deny"):
                    raise ValueError("当前执行权限不允许构建 Dockerfile")
                dockerfile = builtin_dockerfile(read_input(dockerfile_path, 128_000))
                grant, relative = project_directory(context_path)
                with tempfile.TemporaryDirectory(prefix="tcode-build-context-") as temporary:
                    stage = Path(temporary).resolve()
                    snapshot = stage / "context"
                    snapshot.mkdir()
                    with project_files.opened(grant, relative, directory=True, environment=True) as descriptor:
                        copied = copy_tree(descriptor, snapshot, preserve_executable=True)
                        hashes = {
                            name: f"{digest}:{(snapshot / name).stat().st_mode & 0o111:o}"
                            for name, digest in copied.items()
                        }
                        try:
                            ignore = os.open(".dockerignore", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=descriptor)
                        except FileNotFoundError:
                            pass
                        else:
                            with os.fdopen(ignore, "rb") as stream:
                                entry = os.fstat(stream.fileno())
                                if not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1:
                                    raise ValueError(".dockerignore 必须是普通文件")
                                rules = stream.read(32_001)
                            if len(rules) > 32_000:
                                raise ValueError(".dockerignore 文件过大")
                            (snapshot / ".dockerignore").write_bytes(rules)
                            hashes[".dockerignore"] = hashlib.sha256(rules).hexdigest()
                    return await prepare_dockerfile_environment(
                        workspace, stage, hashes, dockerfile, options, selected, assert_active=assert_active,
                        approve=lambda runtime: approve_execution(
                            "build_dockerfile", path=dockerfile_path, workdir=str(Path(grant["path"]) / relative),
                            dockerfile=dockerfile.decode("utf-8"), options=options, runtime=runtime, network="none",
                        ),
                    )

            async def approve_operation(operation, **details):
                prompt = extra.get("__permission_prompt__")
                if not callable(prompt):
                    return False
                answer = prompt(self.id, {"operation": operation, "sandbox_escalation": "environment_prepare", **details})
                if isawaitable(answer):
                    answer = await answer
                if isinstance(answer, ApprovalReview) and not answer:
                    raise ValueError(answer.refusal_message())
                return approval_allowed(answer)

            async def approve_network(packages, hosts):
                if (
                    not (extra.get("command_policy") or {}).get("allow_network", True)
                    or _permission_action(context, "network") == "deny"
                ):
                    return False
                return await approve_operation("download_dependencies", ecosystem=parsed.ecosystem,
                                               project=parsed.project, packages=list(packages), hosts=list(hosts))

            async def approve_execution(operation, **details):
                action = _permission_action(context, "exec")
                return action == "allow" or (action == "ask" and await approve_operation(operation, **details))

            await report_progress_line(context, f"检查 {name} 依赖和工作区环境缓存", seq=1, stream="stdout")
            linux_inputs = (
                parsed.devcontainer_file or parsed.dockerfile or parsed.build_context
                or parsed.system_packages or parsed.system_packages_file or parsed.apt_packages
                or parsed.compose_files or parsed.compose_service
            )
            if parsed.ecosystem != "linux" and linux_inputs:
                raise ValueError("Dev Container 和系统包清单需要 ecosystem=linux")
            selected_runtime = ""
            compose_ready = {}
            if parsed.ecosystem != "native" and parsed.setup_hosts:
                raise ValueError("setup_hosts 仅适用于本机项目初始化")
            if parsed.setup_command is not None and parsed.ecosystem not in {"native", "linux"}:
                raise ValueError("setup_command 需要 ecosystem=native 或 linux")
            if parsed.ecosystem == "native":
                if not profile_allows_tool(str(extra.get("execution_profile") or ""), "exec"):
                    raise ValueError("当前执行模式不允许运行项目初始化脚本")
                if parsed.requirements or parsed.requirements_file or parsed.wheels or parsed.archives or parsed.runtime:
                    raise ValueError("本机项目请按 README 提供 setup_command")
                if set(parsed.setup_hosts) - {"pypi.org", "files.pythonhosted.org", "registry.npmjs.org"}:
                    raise ValueError("本机项目下载仅支持 PyPI 和 npm HTTPS 包源")
                candidate = workspace / parsed.project
                if candidate.is_relative_to(workspace) and ".." not in candidate.parts and candidate.is_dir():
                    relative = candidate.relative_to(workspace).as_posix()
                    info = workspace.stat()
                    grant = {"path": workspace, "device": info.st_dev, "inode": info.st_ino}
                    relative = "" if relative == "." else relative
                else:
                    grant, relative = project_directory(parsed.project)
                with project_files.opened(grant, relative, directory=True, environment=True):
                    source = Path(grant["path"]) / relative
                if not await approve_execution(
                    "run_project_setup", command=parsed.setup_command, workdir=str(source), backend="native",
                    hosts=sorted(set(parsed.setup_hosts)),
                ):
                    raise ValueError("项目 setup 命令未获授权")
                from ...server.native_project import prepare as prepare_local_project
                await prepare_local_project(
                    runtime, scope, context.session_id, source=source, command=parsed.setup_command,
                    hosts=tuple(sorted(set(parsed.setup_hosts))), approve=approve_network, assert_active=assert_active,
                )
                return ToolResult(
                    title=title, output="本机项目环境已准备好。后续用 exec 或 bash 在同一 worktree 执行，路径相对于项目目录。",
                    metadata={"backend": "native", "project": parsed.project},
                )
            if parsed.ecosystem == "linux":
                if parsed.requirements or parsed.requirements_file or parsed.wheels or parsed.archives:
                    raise ValueError("Linux 环境请使用 Dev Container 镜像和系统包清单")
                project = Path(parsed.project)
                if project.is_absolute() or ".." in project.parts:
                    raise ValueError("请提供工作区内的 Linux 项目目录")

                def project_path(path: str) -> str:
                    relative = Path(path)
                    if relative.is_absolute() or relative.is_relative_to(project):
                        return str(relative)
                    return str(project / relative)

                devcontainer = parsed.devcontainer_file
                standalone_compose = bool(parsed.compose_files or parsed.compose_service)
                if standalone_compose and (not parsed.compose_files or not parsed.compose_service or devcontainer or parsed.dockerfile):
                    raise ValueError("请提供项目内的 compose_files 与 compose_service，或选择 Dev Container 声明")
                if (not devcontainer and not parsed.dockerfile and project != Path(".")
                    and not parsed.runtime and parsed.setup_command is None and not standalone_compose):
                    devcontainer = ".devcontainer/devcontainer.json"
                if devcontainer and parsed.dockerfile or parsed.build_context and not parsed.dockerfile:
                    raise ValueError("请选择 Dev Container 声明，或显式提供 Dockerfile 与构建上下文")
                configuration = (
                    devcontainer_configuration(read_input(project_path(devcontainer), 64_000)) if devcontainer else {}
                )
                if standalone_compose:
                    configuration = {"dockerComposeFile": parsed.compose_files, "service": parsed.compose_service}
                if parsed.setup_command is not None:
                    if devcontainer:
                        raise ValueError("请选择项目声明的初始化脚本或显式 setup_command")
                    configuration["postCreateCommand"] = parsed.setup_command
                setup_script = project_setup_script(configuration, project)
                if setup_script and not profile_allows_tool(str(extra.get("execution_profile") or ""), "exec"):
                    raise ValueError("当前执行模式不允许运行项目初始化脚本")

                if "dockerComposeFile" in configuration:
                    if setup_script or parsed.apt_packages or parsed.system_packages or parsed.system_packages_file:
                        raise ValueError("Compose 环境的依赖请通过各服务的镜像或 Dockerfile 声明")
                    config_path = project / "devcontainer.json" if standalone_compose else Path(project_path(devcontainer))
                    files = compose_paths(configuration["dockerComposeFile"], config_path, project)
                    main = configuration.get("service")
                    services = parse_compose([read_input(file, 64_000) for file in files], main, configuration.get("runServices"))
                    all_reused = True
                    for service in services:
                        requested = parsed.runtime if service["name"] == main else ""
                        if "build" in service:
                            build = service.pop("build")
                            if isinstance(build, str):
                                build = {"context": build}
                            if not isinstance(build, dict):
                                raise ValueError("Compose build 须使用项目内 Dockerfile")
                            context_name = build.get("context", ".")
                            dockerfile_name = build.get("dockerfile", "Dockerfile")
                            if not isinstance(context_name, str) or not isinstance(dockerfile_name, str):
                                raise ValueError("Compose 构建上下文和 Dockerfile 须是项目内路径")
                            build = {**build, "dockerfile": str(Path(context_name) / dockerfile_name)}
                            dockerfile, context_path, options = project_build({"build": build}, Path(files[0]), project)
                            base, reused, runtime_name = await build_environment(dockerfile, context_path, options, requested)
                        else:
                            runtime_name = devcontainer_runtime({"image": service.pop("image")}, requested)
                            base, reused = await prepare_container_environment(
                                workspace, runtime_name, [], assert_active=assert_active,
                            )
                        if service["name"] == main:
                            selected_runtime = runtime_name
                        _, digest = await container_environment(workspace, base, runtime_name)
                        service.update(base=base, digest=digest)
                        all_reused = all_reused and reused
                    environment, reused = await prepare_compose(workspace, services, main, project, assert_active=assert_active)
                    reused = reused and all_reused
                    compose_ready = {
                        "service": main,
                        "companion_services": [service["name"] for service in services if service["name"] != main],
                        "network": "internal",
                    }
                elif "build" in configuration or parsed.dockerfile:
                    if parsed.apt_packages or parsed.system_packages or parsed.system_packages_file:
                        raise ValueError("Dockerfile 构建目前不与独立的系统包准备合并")
                    if devcontainer:
                        dockerfile, context_path, options = project_build(configuration, Path(project_path(devcontainer)), project)
                    else:
                        dockerfile, context_path, options = project_path(parsed.dockerfile), project_path(parsed.build_context or "."), []
                    environment, reused, selected_runtime = await build_environment(
                        dockerfile, context_path, options, parsed.runtime,
                    )
                else:
                    selected_runtime = devcontainer_runtime(configuration, parsed.runtime) if devcontainer else parsed.runtime or "default"
                    if parsed.apt_packages and (parsed.system_packages or parsed.system_packages_file):
                        raise ValueError("请选择在线系统包或本地 Debian 包清单")
                    packages = [project_path(path) for path in parsed.system_packages]
                    if parsed.system_packages_file:
                        if packages:
                            raise ValueError("请选择系统包清单或直接提供本地包路径")
                        manifest = project_path(parsed.system_packages_file)
                        parent = Path(manifest).parent
                        packages = [
                            str(parent / line) for raw in read_input(manifest, 32_000).decode("utf-8-sig").splitlines()
                            if (line := raw.strip()) and not line.startswith("#")
                        ]
                        if len(packages) > 100:
                            raise ValueError("系统包数量超过 100")
                    debs: list[bytes] = []
                    remaining = MAX_BYTES
                    for path in packages:
                        if Path(path).suffix.lower() != ".deb":
                            raise ValueError("系统依赖清单须指向本地 .deb 文件")
                        data = read_input(path, remaining)
                        debs.append(data)
                        remaining -= len(data)
                    apt_base = ""
                    if parsed.apt_packages:
                        apt_base, debs = await debian_packages(
                            selected_runtime, parsed.apt_packages, approve_network=approve_network, assert_active=assert_active,
                        )
                    environment, reused = await prepare_container_environment(
                        workspace, selected_runtime, debs, assert_active=assert_active, apt_base=apt_base,
                    )
                if setup_script:
                    grant, relative = project_directory(project.as_posix())
                    roots = project_roots.list_roots(runtime, scope)
                    primary = next((row for row in roots if row["root_id"] == "primary"), None)
                    shell_root = Path(primary["path"]) if primary else workspace
                    if Path(relative or ".") != project or Path(grant["path"]) != shell_root:
                        raise ValueError("初始化脚本须使用当前任务执行所用的项目目录")

                    with project_files.opened(grant, relative, directory=True, environment=True) as descriptor:
                        environment, reused = await prepare_project_setup(
                            workspace, project, descriptor, environment, selected_runtime, setup_script,
                            assert_active=assert_active,
                            approve=lambda: approve_execution(
                                "run_project_setup", command=setup_script, workdir=str(Path("/workspace") / project),
                                backend="linux",
                                runtime=selected_runtime, source=project_path(devcontainer) if devcontainer else parsed.project,
                            ),
                        )
            elif parsed.ecosystem == "node":
                if parsed.requirements or parsed.requirements_file or parsed.wheels:
                    raise ValueError("Node.js 环境从 package-lock.json 读取依赖")
                project = Path(parsed.project)
                if project.is_absolute() or ".." in project.parts or "," in parsed.project:
                    raise ValueError("请提供工作区内的 Node.js 项目目录")
                archives: list[bytes] = []
                remaining = MAX_BYTES
                for path in parsed.archives:
                    data = read_input(path, remaining)
                    archives.append(data)
                    remaining -= len(data)
                environment, reused = await prepare_node_environment(
                    workspace, read_input(str(project / "package.json"), 1_000_000),
                    read_input(str(project / "package-lock.json"), 4_000_000), str(project),
                    runtime=parsed.runtime, archives=archives, approve_network=approve_network, assert_active=assert_active,
                )
            else:
                if parsed.archives or parsed.runtime or Path(parsed.project) != Path("."):
                    raise ValueError("Python 环境请使用 requirements_file 或 requirements")
                requirements = list(parsed.requirements)
                if parsed.requirements_file:
                    if requirements:
                        raise ValueError("请选择依赖清单或直接提供包名")
                    requirements = [
                        line.split(" #", 1)[0].strip()
                        for raw in read_input(parsed.requirements_file, 32_000).decode("utf-8-sig").splitlines()
                        if (line := raw.strip()) and not line.startswith("#")
                    ]
                normalized = normalize_requirements(requirements)
                wheels: dict[str, bytes] = {}
                remaining = MAX_BYTES
                for path in parsed.wheels:
                    name = Path(path).name
                    if name in wheels:
                        raise ValueError("wheel 文件重名")
                    data = read_input(path, remaining)
                    wheels[name] = data
                    remaining -= len(data)

                environment, reused = await prepare_python_environment(
                    workspace, normalized, wheels=wheels, approve_network=approve_network, assert_active=assert_active,
                )
        except (OSError, ValueError, HTTPException, TimeoutError) as exc:
            detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
            return ToolResult(title=title, output="", error=str(detail or "准备环境超时"))
        if parsed.ecosystem == "node":
            selected_runtime = node_runtime(workspace, environment)
        await report_progress_line(context, "已复用缓存环境" if reused else f"{name} 环境已准备完成", seq=2, stream="stdout")
        backend = "native" if parsed.ecosystem == "python" else "linux"
        compose_usage = ""
        if compose_ready:
            peers = "、".join(compose_ready["companion_services"]) or "无"
            compose_usage = (
                f"执行命令会由平台启动依赖并直接进入 Compose 主服务 {compose_ready['service']}。"
                f"内部服务名：{peers}。请直接请求服务地址，无需查询 Docker 容器或执行 compose up。"
            )
        return ToolResult(
            title=title,
            output=(
                f"{'已复用' if reused else '已准备'} {name} 环境。"
                f"继续原任务时，将 `{environment}` 传给 exec 的 environment 参数，并使用 backend={backend}。"
                + compose_usage
            ),
            metadata={
                "environment": environment, "reused": reused, "backend": backend,
                **({"runtime": selected_runtime} if selected_runtime else {}),
                **compose_ready,
            },
        )

    @classmethod
    def register(cls) -> None:
        from ..registry import ToolRegistry

        ToolRegistry.register(cls())
