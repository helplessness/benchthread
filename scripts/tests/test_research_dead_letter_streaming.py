import json
import os
from dataclasses import replace
from pathlib import Path

import pytest

from tcode_agent.research.config import load_research_settings
from tcode_agent.research.journal import ResearchDeadLetterReplayer, ResearchEventSink
from tcode_agent.research.models import ResearchEventInput
from tcode_agent.research.store import ResearchEventStore


OWNER = {"tenant_id": "tenant", "user_id": "alice", "workspace_id": "workspace"}


@pytest.fixture
def settings():
    return replace(load_research_settings(), enabled=True, journal_enabled=True,
                   attribution_enabled=False, store_root="journal")


def record(source_id, *, user="alice", suffix=b"\n"):
    raw = {**OWNER, "user_id": user, "event_type": "workflow.started", "source_id": source_id}
    return json.dumps({"event_input": raw}, ensure_ascii=False).encode("utf-8") + suffix


def test_health_counts_physical_lines_without_loading_the_file(tmp_path, settings, monkeypatch):
    workdir = str(tmp_path)
    path = settings.dead_letter_path(workdir)
    assert ResearchDeadLetterReplayer.health(workdir=workdir, settings=settings)["exists"] is False
    path.parent.mkdir(parents=True)
    data = record("with\u2028unicode separator", suffix=b"\r\n") + b"x" * 70_000 + b"\n\xff"
    path.write_bytes(data)

    def fail_if_read_text(*_args, **_kwargs):
        raise AssertionError("must not read the complete dead-letter log as text")

    monkeypatch.setattr(Path, "read_text", fail_if_read_text)
    assert ResearchDeadLetterReplayer.health(workdir=workdir, settings=settings) == {
        "exists": True, "line_count": 3, "size_bytes": len(data),
    }


def test_replay_retains_exact_unprocessed_bytes_and_counts_tail(tmp_path, settings, monkeypatch):
    workdir = str(tmp_path)
    path = settings.dead_letter_path(workdir)
    path.parent.mkdir(parents=True)
    replayed = record("good\u2028input")
    foreign = record("foreign", user="bob", suffix=b"\r\n")
    invalid = b"{bad json\n\xff malformed UTF-8\n"
    failed = record("store-failed")
    tail = record("not-scanned") + b"\xfe" * 130_000
    path.write_bytes(replayed + foreign + invalid + failed + tail)
    append = ResearchEventStore.append

    def append_except_one(event, **kwargs):
        if event.source_id == "store-failed":
            raise RuntimeError("unavailable storage")
        return append(event, **kwargs)

    monkeypatch.setattr(ResearchEventStore, "append", append_except_one)
    report = ResearchDeadLetterReplayer.replay(**OWNER, workdir=workdir, settings=settings, limit=5)
    assert report == {"scanned": 5, "replayed": 1, "retained": 6, "invalid": 2, "foreign_owner": 1, "failed": 1}
    assert path.read_bytes() == foreign + invalid + failed + tail
    events = ResearchEventStore.list_events(**OWNER, workdir=workdir, settings=settings)
    assert [event.source_id for event in events] == ["good\u2028input"]


def test_delete_rewrites_only_matching_owner_entries(tmp_path, settings):
    workdir = str(tmp_path)
    path = settings.dead_letter_path(workdir)
    path.parent.mkdir(parents=True)
    kept = b"\xff\n" + record("foreign", user="bob", suffix=b"\r\n") + b"malformed tail"
    path.write_bytes(record("owned") + kept)
    assert ResearchDeadLetterReplayer.delete_workspace_data(**OWNER, workdir=workdir, settings=settings) == 1
    assert path.read_bytes() == kept


@pytest.mark.parametrize("operation", ["replay", "delete_workspace_data"])
def test_replace_failure_preserves_original_log(tmp_path, settings, monkeypatch, operation):
    workdir = str(tmp_path)
    path = settings.dead_letter_path(workdir)
    path.parent.mkdir(parents=True)
    data = record("owned") + record("foreign", user="bob")
    path.write_bytes(data)
    replace_file = os.replace

    def reject_publish(source, target, *args, **kwargs):
        if Path(target) == path:
            raise OSError("failed to publish replacement")
        return replace_file(source, target, *args, **kwargs)

    with monkeypatch.context() as fail:
        fail.setattr(os, "replace", reject_publish)
        with pytest.raises(OSError, match="failed to publish replacement"):
            getattr(ResearchDeadLetterReplayer, operation)(**OWNER, workdir=workdir, settings=settings)
    assert path.read_bytes() == data
    assert {item.name for item in path.parent.iterdir()} == {path.name, path.name + ".lock"}
    if operation == "replay":
        report = ResearchDeadLetterReplayer.replay(**OWNER, workdir=workdir, settings=settings)
        assert report["replayed"] == 1
        assert len(ResearchEventStore.list_events(**OWNER, workdir=workdir, settings=settings)) == 1


def test_new_dead_letter_starts_after_an_unterminated_line(tmp_path, settings):
    workdir = str(tmp_path)
    path = settings.dead_letter_path(workdir)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"\xff unfinished line")
    ResearchEventSink._write_dead_letter(
        ResearchEventInput(event_type="workflow.started", source_id="new", **OWNER),
        ValueError("fixture"), workdir=workdir, settings=settings,
    )
    original, appended = path.read_bytes().splitlines()
    assert original == b"\xff unfinished line"
    assert json.loads(appended)["event_input"]["source_id"] == "new"
