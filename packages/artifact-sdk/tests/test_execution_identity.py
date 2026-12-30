"""Neutral worker fixtures. No installed application or private registry."""
import asyncio
import sqlite3
from pathlib import Path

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


def test_first_ticket_must_bind_exact_version_before_admission(tmp_path):
    class Stale:
        def ticket(self, *args):
            return {"assignment": {"method_revision": "old"}}

    def notes(source: str):
        raise AssertionError("must never start")

    task = Tool(notes, files={"source": File()})
    worker = Worker(tmp_path / "jobs", "test", [task], "v1", stations={"site": Stale()})
    ref = dict(kind="artifact", artifact_id="input", version="a" * 64, service_id="lab", space_id="b" * 64)
    with pytest.raises(Problem, match="execution_revision_changed"):
        worker.submit("site", "", "one", "notes", {"source": ref}, "exec-" + "1" * 32)
    with sqlite3.connect(worker.directory("site", "") / "jobs.sqlite") as db:
        assert db.execute("SELECT count(*) FROM jobs").fetchone() == (0,)
