"""Exercise memory publication, lifecycle and callable tool paths in disposable workspaces."""
import asyncio
import json
from pathlib import Path

import pytest

from tcode_agent.memory.manager import MemoryManager as Memory
from tcode_agent.runtime.workspace_registry import registry_workspace
from tcode_agent.tools.base import ToolContext
from tcode_agent.tools.builtin.memory_cleanup import MemoryCleanupTool
from test_relocate import seed


@pytest.fixture
def work(home, desktop, monkeypatch):
    from tcode_agent.session.manager import SessionManager
    # Each managed project in this module owns a distinct test instance.
    monkeypatch.setattr(SessionManager, "_sessions", {})
    monkeypatch.setattr(SessionManager, "_lock", None)
    monkeypatch.setattr(SessionManager, "_loaded", False)
    monkeypatch.setenv("TCODE_EMBEDDING_STRATEGY", "local_only")
    with desktop() as (root, actor, _):
        path = str(seed(root, actor))
        with registry_workspace(path):
            yield path


def context(work, **extra):
    return ToolContext(session_id="session", message_id="message", agent="build", abort=None,
                       extra={"workdir": work, **extra})


def run(coro):
    return asyncio.run(coro)


def test_manual_archive_does_not_publish_a_partial_copy(work, monkeypatch):
    from datetime import datetime, timezone
    class Past(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2020, 1, 1, tzinfo=timezone.utc)

    with monkeypatch.context() as m:
        m.setattr("tcode_agent.memory.manager.datetime", Past)
        old = Memory.add("old untagged", workdir=work)
        kept = Memory.add("still in use", tags=["keep"], workdir=work)
    path = Path(Memory._memory_path(work))
    archive = path.with_name("memory_archive.json")
    archive.write_text("corrupted")
    initial = path.read_bytes()
    tool = MemoryCleanupTool()
    assert run(tool.execute(dict(action="archive"), context(work))).error
    assert path.read_bytes() == initial and archive.read_text() == "corrupted"
    archive.unlink()
    report = run(tool.execute(dict(action="archive"), context(work)))
    assert report.metadata["archived"] == 1
    assert json.loads(archive.read_text())[0]["id"] == old.id
    assert [e.id for e in Memory.load(work)] == [kept.id]
    assert run(tool.execute(dict(action="archive"), context(work))).metadata["archived"] == 0
    assert run(tool.execute(dict(action="stats"), context(work))).metadata["count"] == 1
