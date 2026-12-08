"""Prepare a desktop chat's project worktree using the local toolchain."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import tempfile
import shlex
from weakref import WeakValueDictionary

from . import project_files, project_roots, workdirs
from ..workspace.manager import AgentWorkspaceManager

_SETUP = Path(".tcode/setup.sh")
_locks: WeakValueDictionary[Path, asyncio.Lock] = WeakValueDictionary()


def _receipt(managed: Path, session_id: str) -> Path:
    name = hashlib.sha256(session_id.encode()).hexdigest()
    path = managed / ".tcode" / "native-projects" / (name + ".json")
    if not session_id or path.resolve() != path:
        raise ValueError("本地项目会话路径无效")
    return path


def _managed(runtime, scope):
    return workdirs.resolve_user_workdir_path(
        runtime, scope.workspace_id, tenant_id=scope.tenant_id, user_id=scope.user_id,
    ).resolve()


def _source(runtime, scope, source: Path, grant_id: str | None = None):
    managed = _managed(runtime, scope)
    if source.is_relative_to(managed) and grant_id in (None, ""):
        info = managed.stat()
        row = {"path": managed, "device": info.st_dev, "inode": info.st_ino, "grant_id": ""}
    else:
        rows = project_roots.list_roots(runtime, scope)
        row = next((item for item in sorted(rows, key=lambda entry: -len(entry["path"]))
                    if item["access"] == "rw" and source.is_relative_to(Path(item["path"]))
                    and grant_id in (None, item["grant_id"])), None)
    if row is None or source.resolve() != source:
        raise ValueError("本地项目目录未授权或已变更")
    relative = source.relative_to(Path(row["path"]))
    with project_files.opened(row, "" if relative == Path(".") else relative.as_posix(), directory=True) as fd:
        info = os.fstat(fd)
        return str(row["grant_id"]), (info.st_dev, info.st_ino)


def load(runtime: str, scope, session_id: str):
    return _load(runtime, scope, session_id, cleanup=False)


def _load(runtime, scope, session_id, *, cleanup):
    path = _receipt(_managed(runtime, scope), session_id)
    if not path.exists():
        return None
    entry = json.loads(path.read_bytes())
    source = Path(entry["source"])
    if cleanup:
        # Revoking a grant stops execution. Its original directory identity still
        # identifies the session-owned worktree for deletion.
        if source.resolve(strict=True) != source:
            raise ValueError("本地项目目录已变更")
        info = source.stat()
        identity = info.st_dev, info.st_ino
    else:
        _, identity = _source(runtime, scope, source, entry["grant"])
    if list(identity) != entry["identity"]:
        raise ValueError("本地项目目录已移动或替换")
    workspace = AgentWorkspaceManager.load(control_workdir=source, workspace_id=entry["worktree"])
    if (not workspace or workspace.session_id != session_id or workspace.strategy != "git_worktree"
        or Path(workspace.control_workdir) != source
        or workspace.task_id != f"{scope.tenant_id}:{scope.user_id}:{scope.workspace_id}:{session_id}"
        or not workspace.isolated or workspace.status == "cleaned"
        or workspace.execution_workdir != entry["execution"] or not workspace.execution_path.is_dir()
        or workspace.execution_path.resolve() != workspace.execution_path
        or workspace.worktree_path != AgentWorkspaceManager._workspace_root(Path(workspace.repo_root)) / workspace.workspace_id):
        raise ValueError("本地项目 worktree 已变更，请新建会话")
    return workspace


def cleanup(runtime: str, scope, session_id: str) -> None:
    workspace = _load(runtime, scope, session_id, cleanup=True)
    if workspace:
        result = AgentWorkspaceManager.cleanup(workspace, force=True)
        if not result.removed:
            raise ValueError(f"本机项目 worktree 清理未完成：{result.reason}")
        _receipt(_managed(runtime, scope), session_id).unlink(missing_ok=True)


def changed_paths(workspace) -> set[str]:
    relative = workspace.execution_path.relative_to(workspace.worktree_path)
    return {
        Path(name).relative_to(relative).as_posix()
        for name in AgentWorkspaceManager._fork_candidates(workspace.worktree_path, workspace.base_sha)
        if Path(name).is_relative_to(relative)
    }


async def prepare(runtime: str, scope, session_id: str, *, source=None, command=None, hosts=(), approve=None,
                  assert_active=None):
    """Prepare a declared or explicitly requested setup in one worktree per chat."""
    if os.environ.get("TCODE_DESKTOP_MANAGED") != "1" or os.environ.get("TCODE_DESKTOP_NATIVE_READY") != "1":
        return False
    path = _receipt(_managed(runtime, scope), session_id)
    automatic = source is None
    if automatic:
        grant = next((row for row in project_roots.list_roots(runtime, scope)
                      if row["root_id"] == "primary" and row["access"] == "rw"), None)
        if not path.exists() and (grant is None or not (Path(grant["path"]) / _SETUP).is_file()):
            return False
        if grant:
            source = Path(grant["path"])
    elif isinstance(command, str) and command.strip() and len(command) <= 20_000 and "\0" not in command:
        command = ["/bin/bash", "--noprofile", "--norc", "-c", command]
    elif not isinstance(command, list) or not command or not command[0] or any(
        not isinstance(value, str) or "\0" in value for value in command
    ) or len(shlex.join(command)) > 20_000:
        raise ValueError("请提供可执行的项目 setup 命令或参数列表")
    assert_active = assert_active or (lambda: workdirs.assert_workspace_active(runtime, scope))
    lock = _locks.setdefault(path, asyncio.Lock())
    async with lock:
        assert_active()
        current = await asyncio.to_thread(load, runtime, scope, session_id)
        if current:
            if not automatic and Path(current.control_workdir) != source:
                raise ValueError("当前会话已关联不同项目，请为另一个仓库新建会话")
            if not automatic:
                from ..runtime.sandbox.macos_native import run_project_setup

                await run_project_setup(current.execution_path, command, hosts=hosts, approve=approve,
                                        assert_active=assert_active)
            return True
        grant_id, identity = _source(runtime, scope, source)
        if automatic:
            tracked = await asyncio.to_thread(
                AgentWorkspaceManager._run_git, source, "ls-tree", "HEAD", "--", _SETUP.as_posix(), check=False,
            )
            if not tracked.stdout:
                return False
        workspace = await asyncio.to_thread(
            AgentWorkspaceManager.create, control_workdir=source,
            task_id=f"{scope.tenant_id}:{scope.user_id}:{scope.workspace_id}:{session_id}",
            session_id=session_id, kind="desktop-project", strategy="git_worktree",
        )
        try:
            if not workspace.isolated or workspace.strategy != "git_worktree":
                raise ValueError("项目 setup 需要支持 Git worktree 的项目目录")
            if automatic:
                script = workspace.execution_path / _SETUP
                if script.resolve() != script or not script.is_file():
                    raise ValueError("请将 .tcode/setup.sh 提交到创建 worktree 的 Git 版本")
                command = ["/bin/bash", "--noprofile", "--norc", str(script)]
            from ..runtime.sandbox.macos_native import run_project_setup

            await run_project_setup(workspace.execution_path, command, hosts=hosts, approve=approve,
                                    assert_active=assert_active)
            assert_active()
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
                staged = Path(stream.name)
                json.dump({"grant": grant_id, "identity": identity, "source": str(source),
                           "worktree": workspace.workspace_id, "execution": workspace.execution_workdir}, stream)
            try:
                staged.replace(path)
            finally:
                staged.unlink(missing_ok=True)
        except BaseException:
            if workspace.isolated:
                await asyncio.to_thread(AgentWorkspaceManager.cleanup, workspace, force=True)
            raise
    return True
