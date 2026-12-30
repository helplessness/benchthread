"""Neutral worker fixtures. No installed application or private registry."""
import asyncio
import sqlite3
from contextlib import nullcontext
from pathlib import Path

import httpx
import pytest
from pydantic import BaseModel, Field

from tcode_artifacts import _job_store as store
from tcode_artifacts.compute import File, Tool
from tcode_artifacts.compute_worker import Worker
from tcode_artifacts.space import Problem


def test_revision_tracks_implementation_and_single_execution_after_upgrade(tmp_path):
    def first(text: str):
        return {"size": len(text)}

    def replacement(text: str):
        raise AssertionError("must not be called")

    def host(fn):
        task = Tool(fn, files={}, name="count")
        return Worker(tmp_path / "jobs", "test", [task], "v1", stations={"site": None})

    old = host(first)
    saved = old.submit("site", "", "pending", "count", {"text": "test"})
    next_worker = host(replacement)
    assert old.versions != next_worker.versions
    path = next_worker.directory("site", "")
    next_worker.step(path)
    info, _ = store.record(path, saved["job_id"])
    assert (info["status"], info["executions"]) == ("unknown", 0)
    assert next_worker.submit("site", "", "pending", "count", {"text": "test"})["job_id"] == saved["job_id"]


def test_coroutine_uses_original_model_native_defaults_and_no_second_owner(tmp_path):
    calls = []

    class Options(BaseModel):
        limit: int = 3
        reverse: bool = False
        words: list[str] | None = None
        owner: str = Field("worker", json_schema_extra={"x-tmcp-source": "runtime"})
        engine: str = Field("automatic", json_schema_extra={"x-tmcp-source": "deployment"})

    async def summarize(input_config: Options):
        await asyncio.sleep(0)
        calls.append(input_config)
        return {"count": input_config.limit}

    task = Tool(summarize, files={})
    assert set(task.entry["inputSchema"]["properties"]) == {"limit", "reverse", "words"}
    worker = Worker(tmp_path / "jobs", "test", [task], "v1", stations={"site": None})
    for field in ["owner", "engine", "unlisted"]:
        with pytest.raises(ValueError):
            worker.submit("site", "", "forged", "summarize", {field: "impersonated"})
    for index, args in enumerate([{}, {"limit": 0, "reverse": False, "words": []}, {"words": None}]):
        def submit():
            return worker.submit("site", "", str(index), "summarize", args)["job_id"]
        key = submit()
        path = worker.directory("site", "")
        worker.step(path)
        assert submit() == key
        worker.step(path)
        info, _ = store.record(path, key)
        assert info["status"] == "completed" and info["executions"] == 1
        assert calls[index] == Options(**args) and calls[index].model_fields_set == args.keys()
    assert len(calls) == 3
    with sqlite3.connect(path / "jobs.sqlite") as db:
        assert db.execute("SELECT count(*) FROM jobs").fetchone()[0] == 3


def test_coroutine_file_result_and_invalid_runtime_metadata(tmp_path):
    async def render(text: str, *, output_dir: Path):
        (output_dir / "note.txt").write_text(text)

    task = Tool(render, files={}, output="artifact-bundle-v1")
    task.bind({"text": "ok"}, tmp_path)()
    assert (tmp_path / "note.txt").read_text() == "ok"

    class Options(BaseModel):
        context: str = Field(json_schema_extra={"x-tmcp-source": "runtime"})

    def wrong(input_config: Options):
        return {}

    with pytest.raises(ValueError, match="local defaults"):
        Tool(wrong, files={})


@pytest.mark.parametrize("revision", [None, "old"])
def test_only_current_dispatch_can_reserve_a_file_receipt(tmp_path, revision):
    class Stale:
        def ticket(self, *args):
            return {"assignment": {"method_revision": "old"}}

    def notes(source: str):
        raise AssertionError("must never start")

    task = Tool(notes, files={"source": File()})
    worker = Worker(tmp_path / "jobs", "test", [task], "v1", stations={"site": Stale()})
    ref = dict(kind="artifact", artifact_id="input", version="a" * 64, service_id="lab", space_id="b" * 64)
    with pytest.raises(Problem, match="execution_revision_changed"):
        worker.submit("site", "", "one", "notes", {"source": ref}, "exec-" + "1" * 32, revision=revision)
    with sqlite3.connect(worker.directory("site", "") / "jobs.sqlite") as db:
        assert db.execute("SELECT count(*) FROM jobs").fetchone() == (0,)


@pytest.mark.parametrize("outcome", ["recovered", "exhausted", "late", "wrong_version", "revoked"])
def test_first_grant_is_resumable_by_original_receipt_only(tmp_path, outcome):
    calls = []
    requests = []

    def labels(word: str, *, output_dir: Path):
        calls.append(word)
        (output_dir / "receipt.txt").write_text(word)

    class Issuer:
        def ticket(self, execution, request, signature):
            requests.append((execution, request, signature))
            # Reopen while the remote call is in flight. A database writer
            # must not be held while waiting for a possibly lost response.
            assert get()["status"] == "running" and not get()["executions"]
            with sqlite3.connect(directory / "jobs.sqlite", timeout=0) as db:
                db.execute("BEGIN IMMEDIATE")
                db.rollback()
            if len(requests) == 1 or outcome == "exhausted":
                raise httpx.ConnectTimeout("no handshake")
            if outcome == "late":
                assert worker.cancel("site", "", key)["status"] == "cancelled"
            return {"assignment": {"method_revision": "old" if outcome == "wrong_version" else version,
                                   "members": 1, "budget": 64},
                    "credential": "work.never-persist"}

        def lease(self, execution, request, binding):
            assert binding["method_revision"] == version
            return None, nullcontext(self)

        def publish(self, retained, plan):
            assert (retained / "receipt.txt").read_text() == "test"
            return {"ref": {"kind": "artifact_bundle"}}

    tool = Tool(labels, files={}, output="artifact-bundle-v1")

    def restart():
        return Worker(tmp_path / "jobs", "test", [tool], "v1", stations={"site": Issuer()})

    def submit():
        return worker.submit("site", "", "one", "labels", {"word": "test"},
                             "exec-" + "1" * 32, revision=version)

    def get():
        return store.record(directory, key)[0]

    worker = restart()
    version = worker.versions["labels"]
    directory = worker.directory("site", "")
    original = submit()
    key = original["job_id"]
    assert not requests and original["status"] == "running"
    worker.step(directory)
    assert get()["status"] == "running" and len(requests) == 1
    worker = restart()
    assert submit() == original
    if outcome == "revoked":
        worker.stations.clear()
    for _ in range(9):
        with store.database(directory) as db:
            db.execute("UPDATE jobs SET ready_at=0 WHERE id=?", (key,))
        worker.step(directory)
    info = get()
    assert len(set(requests)) == 1
    if outcome == "recovered":
        assert info["status"] == "completed" and info["executions"] == 1
        assert calls == ["test"] and len(requests) == 2
    else:
        assert info["executions"] == 0 and not calls
        if outcome == "late":
            assert info["status"] == "cancelled"
        else:
            assert info["status"] == "failed" and info["reason_code"] == "file_grant_unavailable"
        assert len(requests) == {"exhausted": 8, "wrong_version": 2, "late": 2, "revoked": 1}[outcome]
    with store.database(directory) as db:
        (stored,), = db.execute("SELECT arguments FROM jobs")
        assert "work.never-persist" not in stored
