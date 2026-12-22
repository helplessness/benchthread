import asyncio
from pathlib import Path

import pytest

from tcode_agent.desktop_scope import Unavailable
from tcode_agent.memory import lineage
from tcode_agent.memory.manager import MemoryManager as Memory
from tcode_agent.memory.service import ScopedMemoryService
from tcode_agent.memory.session_memory import SessionMemoryManager as Sessions
from tcode_agent.team.memory import TeamMemoryManager as Teams
from tcode_agent.team.worker_memory import WorkerMemoryManager as Workers
from test_relocate import migrate, seed


def test_scoped_origins_and_archival(home, desktop, monkeypatch):
    monkeypatch.setenv("TCODE_MEMORY_MAX_BYTES", "4096")
    monkeypatch.setattr("tcode_agent.memory.manager._memory_max_entries", lambda: 2)
    with desktop() as (root, actor, _):
        work = str(seed(root, actor))
        with pytest.raises(Unavailable):
            Memory.load()
        with pytest.raises(Unavailable):
            Sessions.load("s", "")
        with pytest.raises(Unavailable):
            ScopedMemoryService(str(root))
        first = Memory.add("alpha", workdir=work)
        second = Memory.add("alpha two", workdir=work)
        third = Memory.add("gamma", workdir=work)
        two = Memory.load(work)
        assert len(two) == 2
        merged = next(e for e in two if lineage.trace(work, e.revision_ref)["kind"] == "merge")
        info = lineage.trace(work, merged.revision_ref)
        assert info["kind"] == "merge" and len(info["parents"]) == 2
        originals = {m.id: m for m in [first, second, third]}
        for parent in info["parents"]:
            item = originals[parent["id"]]
            assert item.revision_ref == parent["revision"]
            assert lineage.trace(work, parent["revision"])["body"]["content"] == item.content
        monkeypatch.setenv("TCODE_SESSION_MEMORY_MAX_BYTES", "4096")
        big = Sessions.add("s", work, content="ARCHIVE BODY " * 900)
        row = lineage.trace(work, big.revision_ref)
        assert row["kind"] == "archive"
        original = lineage.trace(work, row["parents"][0]["revision"])
        assert original["body"]["content"] == ("ARCHIVE BODY " * 900).strip()
        archive = Path(str(Sessions._path("s", work)) + ".archive") / (row["archive"] + ".json")
        assert archive.exists()
        assert Sessions.get("s", work, big.id)
        archive.unlink()
        assert Sessions.get("s", work, big.id) is None
        assert Memory.get(merged.id, workdir=work)
        print("merge parents", [p["id"] for p in info["parents"]], "archive original verified and missing file isolated")
    migrate(root, home / "relocated")
    with desktop("relocated") as (new, actor, _):
        path = str(new / Path(work).relative_to(root))
        assert Memory.get(merged.id, workdir=path).revision_ref == merged.revision_ref
        assert lineage.trace(path, merged.revision_ref) == info
        assert Sessions.get("s", path, big.id) is None


def test_promote_copy_move_replay_and_deletion(home, desktop, monkeypatch):
    with desktop() as (root, actor, _):
        work = str(seed(root, actor))
        memory = ScopedMemoryService(work)
        original = Sessions.add("a:b", work, content="private preference")
        assert not Sessions.load("a__b", work)
        assert not Teams.load("a:b", work)

        def transfer(op="copy", move=False, scope="team", key="c"):
            return asyncio.run(memory.promote(source_scope="session", source_scope_key="a:b",
                    memory_id=original.id, target_scope=scope, target_scope_key=key, move=move, operation_id=op))

        copied = transfer()
        assert transfer() == copied
        with pytest.raises(ValueError):
            transfer(key="d")
        promoted = transfer("enlarge", False, "global", "")
        assert Memory.get(promoted["promoted_memory_id"], workdir=work)
        with monkeypatch.context() as m:
            def interrupt(*args):
                raise OSError("after target")
            m.setattr(memory, "_delete_raw", interrupt)
            with pytest.raises(OSError, match="after target"):
                transfer("switch", True, "worker", "x")
        assert Sessions.get("a:b", work, original.id)
        assert len(Workers.load("x", work)) == 1
        result = transfer("switch", True, "worker", "x")
        assert result == transfer("switch", True, "worker", "x")
        assert not Sessions.get("a:b", work, original.id)
        assert len(Workers.load("x", work)) == 1
        for e, kind in [(Workers.load("x", work)[0], "move"), (Teams.load("c", work)[0], "copy"),
                        (Memory.load(work)[0], "promote")]:
            item = lineage.trace(work, e.revision_ref)
            assert item["kind"] == kind and item["parents"][0]["revision"] == original.revision_ref
        asyncio.run(memory.cleanup_scope(scope="session", scope_key="a:b"))
        assert not Workers.load("x", work) and not Teams.load("c", work) and not Memory.load(work)
        print("copy, promote and move. Interrupted after target, source retained. Same operation twice, target count=1. After cleanup=0")


def test_scoped_merge_and_wrong_scope(home, desktop, monkeypatch):
    monkeypatch.setenv("TCODE_TEAM_MEMORY_MAX_ENTRIES", "2")
    with desktop() as (root, actor, _):
        path = seed(root, actor)
        for i in range(3):
            Teams.add("team", str(path), content="scoped item " + str(i))
        entries = Teams.load("team", str(path))
        assert len(entries) == 2
        assert sorted(len(lineage.trace(path, x.revision_ref)["parents"]) for x in entries) == [0, 2]
        old = Path(Teams._path("team", path)).read_bytes()
    with desktop("B") as (other, actor, _):
        work = seed(other, actor)
        Teams.load("team", work)
        copy = Path(Teams._path("team", work))
        copy.write_bytes(old)
        assert Teams.load("team", work) == [] and copy.read_bytes() == old
        with pytest.raises((Unavailable, ValueError)):
            Teams.load("team", path)
