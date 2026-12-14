import asyncio
import json

import pytest

from tcode_agent.memory.service import MemoryOperationRejected, MemoryServiceError, ScopedMemoryService
from tcode_agent.plugins.hooks import HookEvent, HookRegistry
from tcode_agent.team.memory import TeamMemoryManager
from tcode_agent.team.worker_memory import WorkerMemoryManager


def write_memory(path, *ids):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps([{"id": item, "content": "Garden note"} for item in ids]), encoding="utf-8")


def test_cleanup_counts_session_records_without_rebuilding_or_archiving(tmp_path, monkeypatch):
    service = ScopedMemoryService(str(tmp_path))
    base = service._scope_path("session", "fixture")
    write_memory(base, *(f"entry-{i}" for i in range(20)))
    monkeypatch.setenv("TCODE_SESSION_MEMORY_MAX_BYTES", "4096")

    def unexpected_rebuild(*args, **kwargs):
        pytest.fail("cleanup must not rebuild the vector index")

    monkeypatch.setattr(TeamMemoryManager, "_rebuild_vector_index", unexpected_rebuild)
    result = asyncio.run(service.cleanup_scope(scope="session", scope_key="fixture"))
    assert result["deleted_count"] == 20
    assert result["removed_files"] == [base.name]
    assert not base.exists()


def test_worker_cleanup_prevents_reimport_from_legacy_team(tmp_path):
    service = ScopedMemoryService(str(tmp_path))
    legacy = WorkerMemoryManager._legacy_path("fixture", str(tmp_path))
    write_memory(legacy, "old")
    previous = legacy.read_bytes()
    result = asyncio.run(service.cleanup_scope(scope="worker", scope_key="fixture"))
    assert result["deleted_count"] == 1
    assert WorkerMemoryManager.load("fixture", str(tmp_path)) == []
    assert legacy.read_bytes() == previous


@pytest.mark.parametrize("mode", ["deny", "change"])
def test_cleanup_preserves_memory_on_veto_or_change(tmp_path, monkeypatch, mode):
    service = ScopedMemoryService(str(tmp_path))
    base = service._scope_path("session", "fixture")
    write_memory(base, "old")

    async def dispatch(event, *, input_data, output_data=None, **kwargs):
        if event != HookEvent.MEMORY_DELETE_BEFORE:
            return {}
        assert input_data["cleanup_scope"] is True
        assert output_data["request"] == {"count": 1}
        if mode == "deny":
            return {"action": "deny", "reason": "fixture veto"}
        write_memory(base, "old", "new")
        return output_data

    monkeypatch.setattr(HookRegistry, "dispatch", dispatch)
    error = MemoryOperationRejected if mode == "deny" else MemoryServiceError
    with pytest.raises(error):
        asyncio.run(service.cleanup_scope(scope="session", scope_key="fixture"))
    assert [entry["id"] for entry in json.loads(base.read_text())] == ["old"] + (["new"] if mode == "change" else [])
