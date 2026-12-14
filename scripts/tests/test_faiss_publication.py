import os
import subprocess
import sys
from pathlib import Path

import pytest

from tcode_agent.memory.vector_store import FaissVectorStore


pytest.importorskip("faiss")


def vector(name):
    return [0.0, 1.0] if name == "new" else [1.0, 0.0]


def write(base, name):
    FaissVectorStore.write(base_path=base, ids=[name], vectors=[vector(name)],
                           embedding_version=name, record_digests=[name])


def search(base, name):
    return FaissVectorStore.search(base_path=base, query_vector=vector(name), limit=1,
                                  expected_embedding_version=name, expected_digests={name: name})


@pytest.mark.parametrize("existing", [False, True])
def test_metadata_replace_failure_reverts_pair(tmp_path, monkeypatch, existing):
    base = tmp_path / "snapshot"
    index = base.with_suffix(".faiss")
    metadata = base.with_suffix(".faiss.meta.json")
    if existing:
        write(base, "old")
        before = index.read_bytes(), metadata.read_bytes()
    replace = os.replace

    def fail_metadata(source, target):
        if Path(target) == metadata:
            raise OSError("failed to publish metadata")
        return replace(source, target)

    with monkeypatch.context() as fault:
        fault.setattr(os, "replace", fail_metadata)
        with pytest.raises(OSError, match="failed to publish metadata"):
            write(base, "new")
    if existing:
        assert (index.read_bytes(), metadata.read_bytes()) == before
        assert search(base, "old") == [("old", 1.0)]
    else:
        assert not index.exists() and not metadata.exists()
    assert not list(tmp_path.glob("*.publish"))
    write(base, "new")
    assert search(base, "new") == [("new", 1.0)]


def test_metadata_staging_failure_cleans_up(tmp_path, monkeypatch):
    base = tmp_path / "snapshot"
    write(base, "old")
    touch = Path.touch

    def fail_metadata(path, *args, **kwargs):
        if path.parent.name.endswith(".faiss.publish") and path.name == "metadata":
            raise OSError("failed to stage metadata")
        return touch(path, *args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(Path, "touch", fail_metadata)
        with pytest.raises(OSError, match="failed to stage metadata"):
            write(base, "new")
    assert search(base, "old") == [("old", 1.0)]
    assert not list(tmp_path.glob("*.publish"))


def test_recovers_writer_exit_between_replacements(tmp_path):
    base = tmp_path / "snapshot"
    write(base, "old")
    script = """
import os
import sys
from pathlib import Path
from tcode_agent.memory.vector_store import FaissVectorStore

base = Path(sys.argv[1])
replace = os.replace
def crash_on_metadata(source, target):
    if Path(target) == base.with_suffix('.faiss.meta.json'):
        os._exit(42)
    return replace(source, target)

os.replace = crash_on_metadata
FaissVectorStore.write(base_path=base, ids=['new'], vectors=[[0.0, 1.0]], embedding_version='new')
"""
    result = subprocess.run([sys.executable, "-c", script, str(base)], timeout=15, check=False)
    assert result.returncode == 42 and list(tmp_path.glob("*.publish"))
    assert search(base, "old") == [("old", 1.0)]
    assert not list(tmp_path.glob("*.publish"))
    write(base, "new")
    assert search(base, "new") == [("new", 1.0)]


def test_prune_and_cleanup_preserve_active_pair_and_directory_lock(tmp_path):
    active = tmp_path / "active"
    retired = tmp_path / "retired"
    write(active, "active")
    write(retired, "retired")
    pending = tmp_path / ".abandoned.faiss.publish"
    pending.mkdir()
    guard = tmp_path / ".faiss.lock"
    for entry in tmp_path.iterdir():
        os.utime(entry, (10, 10))
    FaissVectorStore.prune_generations(tmp_path, keep=str(active), older_than=20)
    assert not FaissVectorStore.exists(retired) and not pending.exists()
    assert search(active, "active") == [("active", 1.0)] and guard.exists()

    canonical = tmp_path / "memory.json"
    write(canonical, "canonical")
    write(canonical.with_suffix(""), "legacy")
    assert set(FaissVectorStore.remove(canonical, legacy=True)) == {
        "memory.json.faiss", "memory.json.faiss.meta.json", "memory.faiss", "memory.faiss.meta.json",
    }
    assert guard.exists()
