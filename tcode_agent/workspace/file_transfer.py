"""Preview and confirm one ordinary file from a session fork; never stage or commit."""
from contextlib import nullcontext
import difflib
import hashlib
import os
from pathlib import Path
import stat
import subprocess
import tempfile

from .manager import AgentWorkspaceManager
from ..workspace_lifecycle import workspace_mutation_lock


def preview_diff(left, right, original, updated):
    lines = difflib.unified_diff(left.splitlines(True), right.splitlines(True),
                                 fromfile=original, tofile=updated)
    diff = "".join(line if line.endswith("\n") else line + "\n\\ 文件末尾无换行\n"
                   for line in lines)
    return diff if len(diff) <= 24000 else diff[:24000] + "\n… 差异预览已截断；确认将操作整个文件。"


def _read(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None, "missing", 0
    if not stat.S_ISREG(info.st_mode) or info.st_size > 8 * 1024 * 1024:
        raise ValueError("仅支持不超过 8 MB 的普通文件")
    with path.open("rb") as stream:
        data = stream.read(8 * 1024 * 1024 + 1)
        if len(data) != info.st_size or os.fstat(stream.fileno()).st_ino != info.st_ino:
            raise ValueError("文件正在变化，请重新预览")
    return data, f"{info.st_mode & 0o111}:{hashlib.sha256(data).hexdigest()}", stat.S_IMODE(info.st_mode) & 0o777


def apply_reviewed_file(path, matches, replacement=None):
    """Verify the displaced version; never overwrite a concurrent save at path."""
    if not matches(path):
        raise ValueError("文件已变化，未更改")
    with tempfile.NamedTemporaryFile(prefix=".tcode-recover-", dir=path.parent, delete=False) as stream:
        staged = Path(stream.name)
    try:
        os.replace(path, staged)
    except OSError:
        staged.unlink()
        raise
    try:
        accepted = matches(staged)
        if accepted and replacement is not None:
            os.link(replacement, path)
            # An editor may have saved through an open descriptor while we
            # published. Keep the displaced bytes if that write won the race.
            accepted = matches(staged)
    except (OSError, ValueError):
        accepted = False
    if accepted:
        staged.unlink()
        return
    # Do not overwrite another file created at the original name.
    try:
        os.link(staged, path, follow_symlinks=False)
    except OSError as exc:
        raise ValueError(f"原位置未再覆盖；已保留发生冲突的版本，请从 {staged.name} 找回") from exc
    staged.unlink()
    raise ValueError("文件已变化，已保留原文件")


def fork_file(workspace, name: str, confirmation: str | None = None):
    with workspace_mutation_lock if confirmation else nullcontext(), AgentWorkspaceManager._LOCK:
        if workspace.kind != "main-agent" or not workspace.isolated or workspace.status == "cleaned":
            raise ValueError("不是可带回文件的会话副本")
        parts = name.split("/")
        if not name or any(not p or p.startswith(".") or "\\" in p or ":" in p for p in parts):
            raise ValueError("不支持内部路径或无效路径")
        fork = workspace.worktree_path
        control = Path(workspace.control_workdir)
        repo = Path(workspace.repo_root) if workspace.strategy == "git_worktree" else control
        source, target = fork / name, repo / name
        if not target.is_relative_to(control) or not source.is_relative_to(Path(workspace.execution_workdir)):
            raise ValueError("文件不在此任务的目录内")
        for path, root in ((source, fork), (target, repo)):
            if path.resolve(strict=False) != path or not path.is_relative_to(root):
                raise ValueError("不能经符号链接带回文件")
        if workspace.strategy not in {"git_worktree", "snapshot"} or name not in AgentWorkspaceManager.inspect(workspace).changed_files or workspace.error:
            raise ValueError("未找到可核对的文件变化")
        after, new_sig, new_mode = _read(source)
        before, original_sig, old_mode = _read(target)
        if workspace.strategy == "snapshot":
            baseline = workspace.provenance["snapshot_baseline"].get(name, "missing")
            conflict = original_sig.split(":")[-1] != baseline
        else:
            baseline = workspace.provenance.get("fork_baseline")
            if not isinstance(baseline, dict):
                raise ValueError("旧副本未记录起点，不能安全带回")
            if name in baseline:
                conflict = original_sig != baseline[name]
            else:
                git = ["git", "--literal-pathspecs", "-C", str(repo)]
                tracked = subprocess.check_output([*git, "ls-tree", "-z", workspace.base_sha, "--", name])
                conflict = (subprocess.run([*git, "diff", "--quiet", workspace.base_sha, "--", name]).returncode != 0
                            if tracked else before is not None)
        if not target.parent.is_dir():
            raise ValueError(f"原目录缺少文件夹「{Path(name).parent}」，请先创建后重新预览")
        token = hashlib.sha256(f"{workspace.workspace_id}\0{name}\0{original_sig}\0{new_sig}".encode()).hexdigest()
        if confirmation is None:
            try:
                left, right = [(value or b"").decode("utf-8") for value in (before, after)]
                if "\0" in left or "\0" in right or len(left) + len(right) > 200000:
                    raise ValueError
                diff = preview_diff(left, right, "原目录", "隔离副本")
            except ValueError:
                diff = "二进制或较大文件，不展示逐行差异。"
            return {"diff": diff, "conflict": conflict, "confirmation": token,
                    "action": "删除" if after is None else "新增" if before is None else "更新"}
        if conflict or confirmation != token:
            raise ValueError("文件与预览或分叉起点不一致，未更改原目录")
        if after is None:
            apply_reviewed_file(target, lambda p: _read(p)[1] == original_sig)
        else:
            with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
                tmp = Path(stream.name)
            try:
                tmp.write_bytes(after)
                # Snapshot baselines track content, not chmod. Only Git forks
                # can attribute executable-bit changes to the fork.
                tmp.chmod(new_mode if before is None else old_mode if workspace.strategy == "snapshot"
                          else (old_mode & ~0o111) | (new_mode & 0o111))
                if before is None:
                    os.link(tmp, target)
                else:
                    apply_reviewed_file(target, lambda p: _read(p)[1] == original_sig, tmp)
            finally:
                tmp.unlink(missing_ok=True)
        return {"applied": True}
