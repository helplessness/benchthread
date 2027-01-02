from pathlib import Path

import pytest

from tcode_agent.desktop_scope import Unavailable
from tcode_agent.memory import lineage
from tcode_agent.memory.manager import MemoryManager as Memory
from tcode_agent.memory.service import ScopedMemoryService
from tcode_agent.memory.session_memory import SessionMemoryManager as Sessions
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
