import json
from contextlib import closing
from dataclasses import replace
from unittest.mock import Mock, patch

import pytest

from tcode_agent.research.attribution import AttributionShadowDispatcher
from tcode_agent.research.config import load_research_settings
from tcode_agent.research.journal import ResearchEventSink
from tcode_agent.research.models import ResearchEventInput
from tcode_agent.research.store import ResearchEventStore
from tcode_agent.workflow import WorkflowRun, WorkflowRunManager, WorkflowStageState


@pytest.fixture
def settings():
    return replace(
        load_research_settings(), enabled=True, journal_enabled=True,
        attribution_enabled=False, store_root="journal", write_fail_open=True,
    )


def event_input(source_id, *, user="alice"):
    return ResearchEventInput(
        event_type="workflow.started", source_kind="workflow_run", source_id=source_id,
        tenant_id="tenant", user_id=user, workspace_id="workspace", payload={"status": "pending"},
    )


def test_workflow_save_batches_events_and_keeps_existing_rows(tmp_path, settings, monkeypatch):
    monkeypatch.setattr("tcode_agent.research.config.load_research_settings", lambda: settings)
    run = WorkflowRun(
        "fixture", "fixture", "session", status="completed",
        metadata={"tenant_id": "tenant", "user_id": "alice", "workspace_id": "workspace"},
        stage_states=[
            WorkflowStageState(f"step-{number}", "Step", "build", "agent", status="committed", attempt=1)
            for number in range(32)
        ],
    )
    workdir = str(tmp_path)
    WorkflowRunManager._save(run, workdir)
    with closing(ResearchEventStore._connect(workdir, settings=settings)) as conn:
        original = conn.execute("SELECT event_id, user_id FROM research_events ORDER BY rowid").fetchall()
    with patch.object(ResearchEventStore, "_connect", wraps=ResearchEventStore._connect) as connect:
        WorkflowRunManager._save(run, workdir, expected_version=run.version)
    assert connect.call_count == 1
    with closing(ResearchEventStore._connect(workdir, settings=settings)) as conn:
        rows = conn.execute("SELECT event_id, user_id FROM research_events ORDER BY rowid").fetchall()
    assert rows == original and len(rows) == 34
    assert {row["user_id"] for row in rows} == {"alice"}


def test_batch_dedup_stays_with_each_owner_even_if_legacy_row_is_deleted(tmp_path, settings):
    workdir = str(tmp_path)
    first, other = (event_input("shared", user=user).build(settings) for user in ("alice", "bob"))
    assert first.idempotency_key == other.idempotency_key
    initial = ResearchEventStore.append(first, workdir=workdir, settings=settings)
    rows = ResearchEventStore.append_many([first, other, other], workdir=workdir, settings=settings)
    assert [item.user_id for item, _ in rows] == ["alice", "bob", "bob"]
    assert [created for _, created in rows] == [False, True, False]
    assert rows[0][0] == initial and rows[1][0] == rows[2][0]
    assert rows[0][0].idempotency_key == first.idempotency_key

    with closing(ResearchEventStore._connect(workdir, settings=settings)) as conn:
        conn.execute("DELETE FROM research_events WHERE event_id=?", (initial.event_id,))
    persisted, created = ResearchEventStore.append_with_status(
        event_input("shared", user="bob").build(settings), workdir=workdir, settings=settings,
    )
    assert not created and persisted == rows[1][0]


def test_batch_retries_routing_per_owner_and_does_not_dispatch_duplicates(tmp_path, settings, monkeypatch):
    settings = replace(
        settings, attribution_enabled=True, attribution_shadow_mode=True,
        attribution_auto_dispatch=True, topics_enabled=True, routing_enabled=True,
    )
    assert settings.routing_active
    submit = Mock()
    retry = Mock(side_effect=RuntimeError("router unavailable"))
    monkeypatch.setattr("tcode_agent.research.journal._ROUTING_RETRY_WORKDIRS", {})
    monkeypatch.setattr(AttributionShadowDispatcher, "submit", submit)
    monkeypatch.setattr(ResearchEventSink, "retry_pending_routing", retry)
    workdir = str(tmp_path)
    inputs = [event_input("shared"), event_input("other"), event_input("shared", user="bob")]
    first = ResearchEventSink.append_many(inputs, workdir=workdir, settings=settings)
    assert len(first) == submit.call_count == 3
    assert {call.kwargs["owner"] for call in retry.call_args_list} == {
        ("tenant", "alice", "workspace"), ("tenant", "bob", "workspace"),
    }
    assert retry.call_count == 2
    assert ResearchEventSink.append_many(inputs, workdir=workdir, settings=settings) == first
    assert submit.call_count == 3 and retry.call_count == 4
    with closing(ResearchEventStore._connect(workdir, settings=settings)) as conn:
        rows = conn.execute("SELECT event_id FROM research_routing_outbox").fetchall()
    assert {row[0] for row in rows} == {event.event_id for event in first}


def test_batch_rolls_back_event_and_outbox_together(tmp_path, settings):
    settings = replace(settings, attribution_enabled=True, attribution_shadow_mode=True,
                       topics_enabled=True, routing_enabled=True)
    workdir = str(tmp_path)
    event = event_input("first").build(settings)
    conflict = replace(event_input("other").build(settings), event_id=event.event_id)
    with pytest.raises(ValueError, match="identity conflicts"):
        ResearchEventStore.append_many([event, conflict], workdir=workdir, settings=settings)
    with closing(ResearchEventStore._connect(workdir, settings=settings)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM research_events").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM research_routing_outbox").fetchone()[0] == 0


@pytest.mark.parametrize("fail_open", [True, False])
def test_bad_batch_input_keeps_individual_failure_semantics(tmp_path, settings, fail_open):
    workdir = str(tmp_path)
    settings = replace(settings, write_fail_open=fail_open)
    inputs = [event_input("first"), ResearchEventInput(event_type=""), event_input("last")]
    if fail_open:
        result = ResearchEventSink.append_many(inputs, workdir=workdir, settings=settings)
        assert [event.source_id for event in result] == ["first", "last"]
    else:
        with pytest.raises(ValueError, match="event_type is required"):
            ResearchEventSink.append_many(inputs, workdir=workdir, settings=settings)
    with closing(ResearchEventStore._connect(workdir, settings=settings)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM research_events").fetchone()[0] == (2 if fail_open else 1)
    dead_letter = settings.dead_letter_path(workdir)
    record, = [json.loads(line) for line in dead_letter.read_text(encoding="utf-8").splitlines()]
    assert record["error_type"] == "ValueError"
