"""Offline regression of review boundaries, partial staging and non-forcing sync."""
import asyncio
import subprocess

import pytest
from fastapi import HTTPException, Response

from test_drafts import page
from tcode_agent.server import project_roots
from tcode_agent.server.desktop_git import GitRequest, desktop_git
from tcode_agent.server.state import ServerState


def git(path, *args):
    return subprocess.check_output(["git", *args], cwd=path).decode().strip()


def init(path):
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", "main")
    git(path, "config", "user.name", "Review")
    git(path, "config", "user.email", "review@example.invalid")
    return path


@pytest.fixture
def project(home, desktop, monkeypatch):
    with desktop() as (root, owner, _):
        monkeypatch.setattr(ServerState, "_workdir", str(root))
        repo = init(home / "workspace" / "app")
        project_roots.attach(str(root), owner, str(repo.parent), "rw", primary=True)
        request = page(owner)

        def call(action, **fields):
            payload = GitRequest(workspace_id=owner.workspace_id, action=action, **fields)
            return asyncio.run(desktop_git(request, payload, Response()))

        key = call("repos")["repos"][0]["id"]

        def run(action, **fields):
            return call(action, repo=key, **fields)
        yield repo, run, root, owner, request


def test_only_granted_repos_and_matching_versions_can_change(project, home):
    repo, run, root, owner, request = project
    for name in (".hidden", "app-copy", "fixtures", "tests/full", "tmp", "nested/review"):
        init(repo.parent / name)
    (repo.parent / "alias").symlink_to(repo, target_is_directory=True)
    assert [r["name"] for r in run("repos")["repos"]] == ["workspace/app"]
    (repo / "notes").write_text("edit")
    state = run("status")
    token = state["work"][0]["token"]
    (repo / "notes").write_text("new edit")
    for path in ("notes", "../outside", ":(glob)**"):
        with pytest.raises(HTTPException, match="变化"):
            run("stage", version=state["version"], token=token, path=path)
    assert not git(repo, "diff", "--cached", "--name-only")
    (repo / "alias").symlink_to(home / "outside")
    assert not next(i for i in run("status")["work"] if i["path"] == "alias")["token"]
    project_roots.update(str(root), owner, "primary", access="ro")
    with pytest.raises(HTTPException, match="授权"):
        run("status")
    readonly = run("repos")["repos"][0]
    with pytest.raises(HTTPException, match="只读"):
        asyncio.run(desktop_git(request, GitRequest(action="stage", workspace_id=owner.workspace_id,
                                                    repo=readonly["id"]), Response()))
    request.scope["state"].clear()
    with pytest.raises(HTTPException) as refused:
        run("repos")
    assert refused.value.status_code == 403


def test_commit_exact_staged_subset_preserves_index_and_newer_edits(project):
    repo, run, *_ = project
    name = "-笔记 [1].py"
    target = repo / name
    target.write_text("staged\n")
    (repo / "other").write_text("keep\n")
    git(repo, "add", "--", name, "other")
    target.write_text("later\n")
    state = run("status")
    assert run("diff", version=state["version"], area="staged", path=name)["diff"].endswith("+staged\n")
    opts = dict(version=state["version"], paths=[name], message="first")
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\necho 'check failed' >&2\nexit 1\n")
    hook.chmod(0o755)
    with pytest.raises(HTTPException, match="check failed"):
        run("commit", **opts)
    assert run("status")["version"] == state["version"]
    hook.unlink()
    oid = run("commit", **opts)["commit"]
    assert git(repo, "show", f"HEAD:{name}") == "staged" and target.read_text() == "later\n"
    assert git(repo, "diff", "--cached", "--name-only") == "other"
    assert run("history")["commits"][0]["id"] == oid
    assert run("files", oid=oid)["files"][0]["path"] == name
    with pytest.raises(HTTPException, match="变化"):
        run("commit", **opts)
    state = run("status")
    run("discard", version=state["version"], path=name, token=state["work"][0]["token"])
    assert target.read_text() == "staged\n"
    run("unstage", version=state["version"], path="other")
    assert not git(repo, "diff", "--cached", "--name-only") and (repo / "other").is_file()


def test_local_upstream_pull_fast_forward_and_push(project, home):
    repo, run, *_ = project
    remote = home / "origin.git"
    git(home, "init", "-q", "--bare", "-b", "main", str(remote))
    git(repo, "commit", "-qm", "base", "--allow-empty")
    git(repo, "remote", "add", "origin", str(remote))
    state = run("status")
    assert not state["upstream"]
    run("push", version=state["version"])
    assert run("status")["upstream"] == "origin/main"
    peer = init(home / "peer")
    git(peer, "pull", str(remote), "main")
    git(peer, "commit", "-qm", "next", "--allow-empty")
    git(peer, "push", str(remote), "main")
    git(repo, "fetch", "-q")
    state = run("status")
    assert state["behind"] == 1 and state["remote"]["branch"] == "main"
    run("pull", version=state["version"])
    git(repo, "commit", "-qm", "local", "--allow-empty")
    state = run("status")
    assert state["ahead"] == 1
    run("push", version=state["version"])
    assert git(remote, "rev-parse", "main") == git(repo, "rev-parse", "HEAD")
    assert run("status")["ahead"] == 0
    state = run("status")
    git(repo, "remote", "set-url", "--push", "origin", str(peer))
    # Never send to a destination configured after the confirmation was shown.
    with pytest.raises(HTTPException, match="变化"):
        run("push", version=state["version"])


def test_replacing_file_with_directory_cannot_include_unchecked_paths(project):
    repo, run, *_ = project
    target = repo / "old"
    target.write_text("initial")
    git(repo, "add", "old")
    git(repo, "commit", "-qm", "base")
    target.unlink()
    target.mkdir()
    (target / "child").write_text("new")
    git(repo, "add", "-A")
    state = run("status")
    with pytest.raises(HTTPException, match="文件和目录"):
        run("commit", paths=["old/child"], message="test", version=state["version"])
    with pytest.raises(HTTPException, match="文件和目录"):
        run("unstage", path="old", version=state["version"])
    assert run("status")["version"] == state["version"]
    run("commit", paths=["old", "old/child"], message="full transition", version=state["version"])
    assert git(repo, "show", "HEAD:old/child") == "new"
    assert not git(repo, "status", "--porcelain")


def test_message_consent_binds_staged_content_and_model(project, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from test_drafts import seed
    from tcode_agent.server import catalog_api, desktop_git as api

    repo, run, root, owner, _ = project
    seed(root, owner)
    (repo / "a.py").write_text('print("staged")\n')
    (repo / "b.py").write_text('print("not selected")\n')
    (repo / ".env").write_text('PRIVATE_DATA=do-not-send\n')
    git(repo, "add", "a.py", "b.py", ".env")
    (repo / "a.py").write_text('print("new work")\n')
    cfg = {"provider": {"stub": {"models": {"fixture": {}}, "options": {"baseURL": "http://localhost"}}}}
    monkeypatch.setattr(catalog_api, "_load_tcode_config", lambda workdir: cfg)
    provider = SimpleNamespace(chat=AsyncMock(return_value=SimpleNamespace(content="更新输出")), close=AsyncMock())
    monkeypatch.setattr(api, "create_provider", lambda **kwargs: provider)
    fields = dict(version=run("status")["version"], paths=["a.py", ".env"], session_id="same")
    preview = run("message_preview", **fields)
    assert "staged" in preview["context"]
    assert not any(s in preview["context"] for s in ("do-not-send", "not selected", "new work"))
    with pytest.raises(HTTPException):
        run("message", **fields)
    cfg["provider"]["stub"]["options"]["baseURL"] = "http://localhost:9011"
    with pytest.raises(HTTPException):
        run("message", approval=preview["approval"], **fields)
    provider.chat.assert_not_called()
    refreshed = run("message_preview", **fields)
    result = run("message", approval=refreshed["approval"], **fields)
    assert result["message"] == "更新输出"
    provider.chat.assert_awaited_once()
    assert provider.chat.await_args.args[0][-1].content == refreshed["context"]
    assert provider.chat.await_args.kwargs["tools"] is None
    provider.close.assert_awaited_once()
