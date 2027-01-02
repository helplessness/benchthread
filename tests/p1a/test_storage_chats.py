"""Desktop storage must retire only an exact, idle selection."""
import asyncio
from pathlib import Path

from test_phone_actions import fixture
from tcode_agent.server import native_project, session_lifecycle
from tcode_agent.server.state import ServerState
from tcode_agent.server.storage_chats import storage_chats
from tcode_agent.server.workbench import ReviewChats, RemoveChat
from tcode_agent.session.manager import SessionManager
from tcode_agent.tools.builtin.process_runtime import ManagedProcess, ProcessRuntime


def test_review_changes_children_and_protected_worktree(desktop, monkeypatch):
    monkeypatch.setattr(session_lifecycle, "_SESSION_DELETE_OWNERS", {})
    monkeypatch.setattr(session_lifecycle, "_SESSION_DELETE_ERRORS", {})
    monkeypatch.setattr(ProcessRuntime, "_loaded", True)
    monkeypatch.setattr(ProcessRuntime, "_processes", {})

    async def exercise():
        async with fixture(desktop, monkeypatch) as f:
            async def inspect():
                row, = (await storage_chats(f.root, f.actor, ReviewChats(action="review_chats")))["chats"]
                return row

            async def remove(row, check=None):
                cmd = RemoveChat(action="remove_chat", **{k: row[k] for k in (
                    "session_id", "workspace_id", "generation", "confirmation_token")})
                return await storage_chats(f.root, f.actor, cmd, check=check)

            before = await inspect()
            assert not before["protected"] and before["children"] == 0
            # Race the background job against the last foreground guard.
            def late_start():
                ProcessRuntime._processes["late"] = ManagedProcess(
                    "late", "example", f.s.workdir, session_id=f.s.id, **f.scope)
            blocked = await remove(before, check=late_start)
            assert blocked == {"status": "partial", "deleted": [], "freed": 0}
            assert ProcessRuntime._processes.pop("late").status == "running"
            assert await SessionManager.get(f.s.id, **f.scope)

            with monkeypatch.context() as changes:
                async def late_edit(*args, **kwargs):
                    await SessionManager.update(f.s.id, title="Changed after scheduling", **f.scope)
                changes.setattr(ProcessRuntime, "purge_for_sessions", late_edit)
                assert (await remove(before))["status"] == "partial"
                assert (await SessionManager.get(f.s.id, **f.scope)).title == "Changed after scheduling"
            before = await inspect()
            child = await SessionManager.create(title="child", workdir=f.s.workdir, parent_id=f.s.id,
                                                metadata={"side_question": True}, **f.scope)
            assert (await remove(before))["status"] == "skipped"
            group = await inspect()
            assert group["children"] == 1 and group["size"] > before["size"]
            path = native_project._receipt(Path(f.s.workdir), child.id)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{}")
            assert (await inspect())["protected"]
            assert (await remove(group))["status"] == "skipped"
            path.unlink()
            # A turn starting on a child blocks the entire reviewed tree.
            ServerState.turn_tasks[child.id] = asyncio.current_task()
            try:
                assert (await inspect())["protected"]
                assert (await remove(group))["status"] == "skipped"
            finally:
                ServerState.turn_tasks.pop(child.id)
            assert await SessionManager.get(child.id, **f.scope)
            # An edit can win the race after review. A retained child must
            # still have a parent and be visible in the next review.
            with monkeypatch.context() as changes:
                async def edit_child(ids, **kwargs):
                    if child.id in ids:
                        await SessionManager.update(child.id, title="Late edit", **f.scope)
                changes.setattr(ProcessRuntime, "purge_for_sessions", edit_child)
                assert (await remove(await inspect())) == {"status": "partial", "deleted": [], "freed": 0}
                assert (await SessionManager.get(child.id, **f.scope)).title == "Late edit"
                assert (await inspect())["children"] == 1
            monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1")
            def never_remove_worktree(*args):
                raise AssertionError("history cleanup must not touch native worktrees")
            monkeypatch.setattr(native_project, "cleanup", never_remove_worktree)
            async def never_cancel(*args, **kwargs):
                raise AssertionError("history cleanup must not terminate work")
            monkeypatch.setattr(ServerState, "cancel_session", never_cancel)
            monkeypatch.setattr(session_lifecycle, "_cancel_symphony_issues_for_session", never_cancel)
            monkeypatch.setattr(session_lifecycle, "_terminate_session_processes", never_cancel)
            result = await remove(await inspect())
            assert result["status"] == "deleted" and set(result["deleted"]) == {child.id, f.s.id}
            assert result["freed"] > 0 and Path(f.s.workdir).is_dir()

    asyncio.run(exercise())
