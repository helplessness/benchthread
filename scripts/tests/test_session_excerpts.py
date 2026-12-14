"""Exercise the same file preview and read-only transfer API used by the UI."""
from hashlib import sha256

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tcode_agent.server import files_api, managed_files, workdirs
from tcode_agent.session.manager import Session


@pytest.fixture
def excerpts(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    source = "原始文件 🔭\r\n01 更换探头\r\n02 校准完成\r\n其他记录"
    (root / "记录.txt").write_bytes(source.encode())
    owner = dict(tenant_id="t", user_id="u", workspace_id="w")
    sessions = {
        sid: Session(sid, **owner, workdir=str(root), messages=[{"role": "user", "content": "private"}])
        for sid in ("a", "b")
    }
    context = workdirs.WorkspaceContext(**owner)

    async def fetch(sid, **kwargs):
        assert kwargs == owner
        item = sessions.get(sid)
        if item and all(getattr(item, key) == value for key, value in kwargs.items()):
            return item
        return None

    monkeypatch.setattr(files_api.SessionManager, "get", fetch)
    monkeypatch.setattr(files_api.ServerState, "get_workdir", lambda: "")
    monkeypatch.setattr(files_api.ServerState, "is_running", lambda _: False)
    monkeypatch.setattr(files_api, "_workspace_context_from_request", lambda *a, **k: context)
    monkeypatch.setattr(files_api, "_resolve_user_workdir_path", lambda *args: root)
    monkeypatch.setattr(files_api.project_roots, "inventory", lambda *_: None)
    monkeypatch.setattr(workdirs, "assert_workspace_active", lambda *args: None)
    app = FastAPI()
    app.include_router(files_api.router)
    with TestClient(app) as client:
        preview = client.get("/api/files/content", params={"path": "记录.txt", "workspace_id": "w"})
        assert preview.status_code == 200
        assert preview.json()["sha256"] == sha256(source.encode()).hexdigest()
        first = source.replace("\r\n", "\n").index("更换")
        payload = dict(source_session_id="a", workspace_id="w", path="记录.txt", sha256=preview.json()["sha256"],
                       start=first, end=first + len("更换探头\n02 校准完成"))

        def post(**changes):
            return client.post("/api/sessions/b/file-excerpt", json={**payload, **changes})

        yield post, sessions, root


def test_only_requested_selection_is_returned(excerpts):
    post, sessions, root = excerpts
    result = post()
    assert result.status_code == 200, result.text
    assert result.json() == {
        "text": "更换探头\n02 校准完成", "start_line": 2, "end_line": 3,
        "display_path": "记录.txt", "sha256": sha256((root / "记录.txt").read_bytes()).hexdigest(),
    }
    assert post().json() == result.json()
    assert all(not item.metadata and len(item.messages) == 1 for item in sessions.values())


@pytest.mark.parametrize("sid", ["a", "b"])
@pytest.mark.parametrize("attr,value,code", [
    ("workspace_id", "x", 404), ("tenant_id", "new", 404), ("user_id", "other", 404),
    ("parent_id", "parent", 404), ("metadata", {"archived_at": 1234}, 409),
    ("metadata", {"archive_locked": True}, 409), ("workdir", None, 409),
])
def test_both_sessions_must_be_active_and_owned(excerpts, sid, attr, value, code):
    post, sessions, _ = excerpts
    setattr(sessions[sid], attr, value)
    assert post().status_code == code


def test_busy_missing_or_invalid_selection(excerpts, monkeypatch):
    post, _, _ = excerpts
    for patch in (dict(start=-1), dict(start=10, end=10), dict(end=9000), dict(end=300),
                  dict(start=True), dict(source_session_id="b"), dict(sha256="bad"), dict(text="injected")):
        assert post(**patch).status_code == 422
    assert post(workspace_id="x").status_code == 404
    assert post(source_session_id="gone").status_code == 404
    monkeypatch.setattr(files_api.ServerState, "is_running", lambda sid: sid == "b")
    assert post().status_code == 409


def test_preview_must_still_be_current_visible_and_complete(excerpts, monkeypatch):
    post, _, root = excerpts
    assert post(path="../记录.txt").status_code == 400
    assert post(path="@roots/removed/记录.txt").status_code == 403
    (root / ".secret").write_bytes((root / "记录.txt").read_bytes())
    assert post(path=".secret").status_code == 403
    with monkeypatch.context() as short:
        short.setattr(managed_files, "TEXT_PREVIEW_BYTES", 12)
        assert post().status_code == 409
    (root / "记录.txt").write_text("已更正")
    assert post().status_code == 409
    (root / "记录.txt").unlink()
    assert post().status_code == 404
