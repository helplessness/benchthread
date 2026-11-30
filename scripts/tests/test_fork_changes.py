import subprocess
import pytest
from tcode_agent.workspace.file_transfer import fork_file
from tcode_agent.workspace.file_transfer import preview_diff


def test_delete_preserves_concurrent_replacement(tmp_path, monkeypatch):
    from tcode_agent.workspace import file_transfer as transfer
    path = tmp_path / "result.txt"
    path.write_bytes(b"preview")
    replace = transfer.os.replace
    def replace_after_edit(src, dest):
        path.write_bytes(b"new")
        replace(src, dest)
    monkeypatch.setattr(transfer.os,"replace",replace_after_edit)
    with pytest.raises(ValueError,match="保留"):
        transfer.apply_reviewed_file(path,lambda p:p.read_bytes()==b"preview")
    assert path.read_bytes()==b"new" and list(tmp_path.iterdir())==[path]

from tcode_agent.workspace.manager import AgentWorkspaceManager


def test_snapshot_preview_and_concurrent_save(tmp_path, monkeypatch):
    import os
    from pathlib import Path
    root = tmp_path/"original"
    root.mkdir()
    target = root/"report"
    target.write_bytes(b"base")
    ws = AgentWorkspaceManager.create(control_workdir=root, task_id="save", kind="main-agent", strategy="snapshot")
    (ws.worktree_path/"reports").mkdir()
    (ws.worktree_path/"reports/result.txt").write_text("result")
    with pytest.raises(ValueError, match="缺少文件夹「reports」"):
        fork_file(ws,"reports/result.txt")
    assert not (root/"reports").exists()
    assert "截断" not in preview_diff("a", "b", "原目录", "副本")
    (ws.worktree_path/"report").write_text("x"*25000 + "\nend")
    preview = fork_file(ws,"report")
    assert not preview["conflict"] and "预览已截断" in preview["diff"]
    link = os.link
    def save_at_install(src, dst, **kwargs):
        if Path(dst) == target and not target.exists():
            target.write_bytes(b"editor")
        return link(src, dst, **kwargs)
    monkeypatch.setattr(os,"link",save_at_install)
    with pytest.raises(ValueError, match="原位置未再覆盖"):
        fork_file(ws,"report",preview["confirmation"])
    assert target.read_bytes() == b"editor"
    assert [p.read_bytes() for p in root.glob(".tcode-recover-*")] == [b"base"]


def test_fork_reports_changes_since_copy_not_since_commit(tmp_path,monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    def git(*args):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)
    git("init")
    (root / "README.md").write_text("committed")
    (root / "analysis.py").write_text("original")
    git("add", ".")
    git("-c", "user.name=Fixture", "-c", "user.email=test@example.org", "commit", "-m", "base")
    (root / "README.md").write_text("user edit")
    (root / "notes.txt").write_text("user notes")
    ws = AgentWorkspaceManager.create(control_workdir=root, task_id="fork", kind="main-agent",
                                      strategy="git_worktree", copy_control_changes=True)
    fork = ws.worktree_path
    assert (fork / "README.md").read_text() == "user edit"
    commands = []
    run_git = AgentWorkspaceManager._run_git
    def record(root,*args,**kwargs):
        commands.append(args[0])
        return run_git(root,*args,**kwargs)
    monkeypatch.setattr(AgentWorkspaceManager,"_run_git",staticmethod(record))
    assert AgentWorkspaceManager.inspect(ws).changed_files == []
    assert "status" not in commands and "diff" in commands
    (fork / "analysis.py").write_text("agent edit")
    assert AgentWorkspaceManager.inspect(ws).changed_files == ["analysis.py"]
    assert (root / "analysis.py").read_text() == "original"
    (fork / "README.md").write_text("committed")
    (fork / "notes.txt").unlink()
    assert AgentWorkspaceManager.inspect(ws).changed_files == ["README.md", "analysis.py", "notes.txt"]
    assert (root / "README.md").read_text() == "user edit"
    assert (root / "notes.txt").read_text() == "user notes"
    preview = fork_file(ws, "analysis.py")
    assert not preview["conflict"] and "agent edit" in preview["diff"]
    (root / "analysis.py").write_text("later manual edit")
    with pytest.raises(ValueError):
        fork_file(ws, "analysis.py", preview["confirmation"])
    assert (root / "analysis.py").read_text() == "later manual edit"
    assert fork_file(ws, "analysis.py")["conflict"]
    readme = fork_file(ws, "README.md")
    assert not readme["conflict"]
    assert fork_file(ws, "README.md", readme["confirmation"])["applied"]
    assert (root / "README.md").read_text() == "committed"


def test_fork_route_checks_session_binding_before_reading_files(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from fastapi import HTTPException
    from tcode_agent.server import sessions_api as api

    root = tmp_path / "original"
    root.mkdir()
    ws = AgentWorkspaceManager.create(control_workdir=root, task_id="fork", session_id="fork",
                                      kind="main-agent", strategy="snapshot")
    keys = ("workspace_id", "strategy", "control_workdir", "execution_workdir", "base_sha")
    session = SimpleNamespace(parent_id=None, metadata={"agent_workspace": {k:getattr(ws,k) for k in keys}})
    monkeypatch.setattr(api.SessionManager, "get", AsyncMock(return_value=session))
    monkeypatch.setattr(api, "_workspace_context_from_request", lambda _: None)
    assert asyncio.run(api._main_agent_workspace("fork", None)).worktree_path == ws.worktree_path
    ws.workspace_root = str(tmp_path)
    AgentWorkspaceManager._write_metadata(ws)
    with pytest.raises(HTTPException) as error:
        asyncio.run(api._main_agent_workspace("fork", None))
    assert error.value.status_code == 409
def test_snapshot_return_keeps_original_executable_bit(tmp_path):
    import os
    if os.name != "posix":
        pytest.skip("POSIX execute bit")
    root = tmp_path / "lab"
    root.mkdir()
    original = root / "check.sh"
    original.write_bytes(b"old")
    original.chmod(0o644)
    ws = AgentWorkspaceManager.create(control_workdir=root, task_id="mode", kind="main-agent", strategy="snapshot")
    (ws.worktree_path/"check.sh").write_bytes(b"new")
    original.chmod(0o755)
    preview = fork_file(ws,"check.sh")
    fork_file(ws,"check.sh",preview["confirmation"])
    assert original.read_bytes() == b"new" and original.stat().st_mode & 0o777 == 0o755
