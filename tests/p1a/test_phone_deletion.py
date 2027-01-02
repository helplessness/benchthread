"""Only disposable desktop histories. Retain project files and reject stale/active requests."""
import asyncio

import pytest

from test_phone_actions import fixture
from test_phone_workspace import grant
from tcode_agent.server.mobile import deletion
from tcode_agent.session.manager import SessionManager


@pytest.fixture(autouse=True)
def isolated_history(monkeypatch):
    # Each fixture has an independent desktop account, but uses the same
    # deterministic session ID. Completion ownership survives in the process.
    monkeypatch.setattr(deletion.session_lifecycle, "_SESSION_DELETE_OWNERS", {})


def test_only_authorized_children_may_be_deleted_and_new_children_void_review(desktop, monkeypatch):
    async def exercise():
        async with fixture(desktop, monkeypatch) as f:
            cookie, single = grant(f, delete_sessions=True)
            project_cookie, project = grant(f, scope="workspace", delete_sessions=True)
            target = dict(as_cookie=project_cookie, focus=project.focus, key=project.focus)
            review = await f.post("review-delete", **target)
            child = await SessionManager.create(title="侧聊", workdir=f.s.workdir, parent_id=f.s.id,
                                                metadata={"side_question": True}, **f.scope)
            await f.post("review-delete", 403, as_cookie=cookie, focus=single.focus, key=single.focus)
            await f.post("delete", 409, **target, confirmation=review["confirmation"])
            assert await SessionManager.get(child.id, **f.scope)
            review = await f.post("review-delete", **target)
            assert review["children"] == 1
            await f.post("delete", **target, confirmation=review["confirmation"])
            assert await SessionManager.get(child.id, **f.scope) is None
            assert await SessionManager.get(f.s.id, **f.scope) is None
            await f.post("view", 401, as_cookie=cookie)
    asyncio.run(exercise())
