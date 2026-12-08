"""Create-phase Dev Container hooks over a private, reusable project overlay."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import tempfile
import uuid

from .base import SandboxSpec, WorkspacePathMap
from .container_environment import _docker, _LOCKS, _receipt, _repository, container_environment
from .desktop_container import container_command

CREATE_HOOKS = ("onCreateCommand", "updateContentCommand", "postCreateCommand")
_ENVIRONMENT = re.compile(r"linux-setup-[0-9a-f]{64}")


def project_setup_script(configuration: dict, project: Path) -> str:
    def invocation(value) -> str:
        if isinstance(value, str) and value.strip():
            args = ["/bin/sh", "-c", value]
        elif isinstance(value, list) and value and all(isinstance(arg, str) for arg in value) and value[0]:
            args = value
        else:
            raise ValueError("初始化命令须为非空字符串、参数列表或命名的并行命令对象")
        if any("\0" in arg for arg in args):
            raise ValueError("初始化命令含无效字符")
        return shlex.join([
            arg.replace("${containerWorkspaceFolder}", (Path("/workspace") / project).as_posix())
            for arg in args
        ])

    lines = ["set -eu"]
    if "waitFor" in configuration and configuration["waitFor"] not in CREATE_HOOKS:
        raise ValueError("waitFor 必须指向当前支持的容器创建阶段")
    for hook in CREATE_HOOKS:
        if hook not in configuration:
            continue
        lines.append(f"printf '%s\\n' {hook}")
        value = configuration[hook]
        if isinstance(value, dict):
            if not value or len(value) > 16:
                raise ValueError("并行初始化命令数量须在 1 到 16 之间")
            for index, action in enumerate(value.values()):
                lines.extend([f"( {invocation(action)} ) &", f"pid{index}=$!"])
            lines.append("status=0")
            lines.extend(f'wait "$pid{index}" || status=$?' for index in range(len(value)))
            lines.append('test "$status" -eq 0')
        else:
            lines.append(invocation(value))
    return "\n".join(lines) if len(lines) > 1 else ""


def _directory(workspace: Path, environment: str) -> Path:
    if not _ENVIRONMENT.fullmatch(environment):
        raise ValueError("未知项目初始化环境")
    return _receipt(workspace, environment).with_suffix(".setup")


def _load_setup(workspace: Path, environment: str) -> tuple[Path, dict]:
    directory = _directory(workspace, environment)
    try:
        if directory.resolve() != directory:
            raise ValueError("项目初始化缓存路径无效")
        state = json.loads((directory / "setup.json").read_bytes())
        if not isinstance(state, dict) or not re.fullmatch(r"linux-[0-9a-f]{64}", state["base"]):
            raise ValueError("项目初始化缓存无效")
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise ValueError("当前工作区没有此项目初始化环境，请重新准备") from exc
    return directory, state


async def project_setup_image(workspace: Path, environment: str, runtime: str) -> tuple[str, str]:
    _, state = _load_setup(workspace, environment)
    selected, image = await container_environment(workspace, state["base"], runtime)
    if state["image"] != image:
        raise ValueError("项目工具链已变更，请重新准备环境")
    return selected, image


def _executable_hashes(root: Path, hashes: dict[str, str]) -> dict[str, str]:
    return {path: f"{digest}:{(root / path).stat().st_mode & 0o111:o}" for path, digest in hashes.items()}


def _directories(root: Path) -> set[str]:
    return {
        (Path(parent) / name).relative_to(root).as_posix()
        for parent, directories, _ in os.walk(root)
        for name in directories
    }


async def prepare_project_setup(
    workspace: Path, project: Path, source: int, base: str, runtime: str, script: str,
    *, assert_active, approve,
) -> tuple[str, bool]:
    from .macos_native import copy_tree

    assert_active()
    runtime, image = await container_environment(workspace, base, runtime)
    cache = _receipt(workspace, base).parent
    with tempfile.TemporaryDirectory(prefix=".setup-stage-", dir=cache) as temporary:
        stage = Path(temporary).resolve()
        work = stage / "work"
        project_copy = work / project
        project_copy.mkdir(parents=True)
        before = _executable_hashes(project_copy, copy_tree(source, project_copy, preserve_executable=True))
        before_dirs = _directories(project_copy)
        signature = json.dumps(
            {"schema": 1, "base": base, "image": image, "project": project.as_posix(),
             "script": script, "inputs": before, "input_dirs": sorted(before_dirs)},
            sort_keys=True,
        )
        environment = "linux-setup-" + hashlib.sha256(signature.encode()).hexdigest()
        destination = _directory(workspace, environment)
        lock = _LOCKS.setdefault(f"{_repository(workspace)}:{environment}", asyncio.Lock())
        async with lock:
            assert_active()
            if destination.is_dir():
                _load_setup(workspace, environment)
                return environment, True
            if not await approve():
                raise ValueError("项目初始化脚本执行未获授权")
            assert_active()
            identifier = "tcode-setup-" + uuid.uuid4().hex
            spec = SandboxSpec(
                "exec", "", WorkspacePathMap("", work), project_copy,
                (Path("/workspace") / project).as_posix(), 120, "none",
                metadata={"direct_argv": ["/bin/sh", "-c", script]},
            )
            argv, cleanup = container_command(spec, work, identifier, runtime=runtime, image_id=image, setup=True)

            def check_active_and_limits():
                assert_active()
                size = entries = 0
                for parent, directories, files in os.walk(work):
                    entries += len(directories) + len(files)
                    for name in files:
                        try:
                            size += (Path(parent) / name).lstat().st_size
                        except FileNotFoundError:
                            continue
                    if entries > 4000 or size > 64 * 1024 * 1024:
                        raise ValueError("初始化临时工作区超过 4000 项或 64 MiB")

            try:
                await _docker(argv, timeout=120, assert_active=check_active_and_limits)
                check_active_and_limits()
            except (OSError, TimeoutError, ValueError) as exc:
                raise ValueError(f"项目初始化失败：{str(exc) or '执行超时'}") from exc
            finally:
                try:
                    await _docker(cleanup)
                except (OSError, TimeoutError, ValueError):
                    pass
            result = stage / "result"
            overlay = result / "files"
            overlay.mkdir(parents=True)
            links = {}
            after = _executable_hashes(overlay, copy_tree(
                project_copy, overlay, preserve_executable=True, setup_links=links,
            ))
            after_dirs = _directories(overlay)
            updates = {path: digest for path, digest in after.items() if before.get(path) != digest}
            for path in after.keys() - updates.keys():
                (overlay / path).unlink()
            (result / "setup.json").write_text(json.dumps({
                "base": base, "image": image, "project": project.as_posix(),
                "inputs": before, "updates": updates, "removed": sorted(before.keys() - after.keys()),
                "new_dirs": sorted(after_dirs - before_dirs),
                "removed_dirs": sorted(before_dirs - after_dirs, key=lambda path: (-path.count("/"), path)),
                "links": links,
            }), encoding="utf-8")
            assert_active()
            result.rename(destination)
            return environment, False


def apply_project_setup(
    workspace: Path, environment: str, work: Path, hashes: dict[str, str],
) -> tuple[dict[str, str], frozenset[str]]:
    from .macos_native import _excluded

    directory, state = _load_setup(workspace, environment)
    project = Path(state["project"])
    target = work / project
    if not target.is_dir():
        raise ValueError("当前执行工作区缺少初始化项目")
    paths = {path: (project / path).as_posix() for path in state["inputs"]}
    current = {path: hashes[full] for path, full in paths.items() if full in hashes}
    if _executable_hashes(target, current) != state["inputs"]:
        raise ValueError("项目文件在初始化后已变更，请重新准备环境")
    for relative in state["updates"].keys() | state["links"].keys():
        if relative not in state["inputs"] and relative not in state["removed_dirs"] and (target / relative).exists():
            raise ValueError("初始化输出与项目新文件同名，请重新准备环境")
    initialized = hashes.copy()
    for relative in state["removed"]:
        (target / relative).unlink()
        initialized.pop(paths[relative])
    for relative in state["removed_dirs"]:
        directory_to_remove = target / relative
        if directory_to_remove.is_dir():
            try:
                directory_to_remove.rmdir()
            except OSError as exc:
                raise ValueError("初始化删除的目录包含新文件，请重新准备环境") from exc
    for relative in state["new_dirs"]:
        (target / relative).mkdir(parents=True, exist_ok=True)
    for relative, digest_and_mode in state["updates"].items():
        path = target / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(directory / "files" / relative, path)
        digest, mode = digest_and_mode.split(":", 1)
        path.chmod(0o644 | int(mode, 8))
        relative_to_workspace = project / relative
        if not any(_excluded(part) and part != ".devcontainer" for part in relative_to_workspace.parts):
            initialized[relative_to_workspace.as_posix()] = digest
    for relative, destination in state["links"].items():
        path = target / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(destination)
    return initialized, frozenset((project / relative).as_posix() for relative in state["links"])


def purge_project_setups(directory: Path) -> None:
    for path in directory.glob("linux-setup-*.setup"):
        if _ENVIRONMENT.fullmatch(path.stem):
            shutil.rmtree(path)
