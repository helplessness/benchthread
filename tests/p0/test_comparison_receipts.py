"""The host indexes only approved structured receipts, with no network or provider."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from tcode_agent.presentation import research_compare as compare
from tcode_agent.presentation.comparison_data import record_receipt
from tcode_agent.presentation.result_selection import (
    latest_selections, read_selected_item, retained_selection_messages,
)
from tcode_agent.session.manager import SessionManager
from tcode_agent.tools.builtin.research_compare import ResearchCompareTool
from tcode_agent.types import Message, ToolCall, ToolResult, ToolState

OWNER = dict(tenant_id="one", user_id="alice", workspace_id="demo")


def data(amount=3):
    return {"schema": "tcode.comparison-data.v1", "result_id": "print", "title": "Page layout",
            "item_type": "layout", "max_selection": 1, "actions": {"keep": "保留"},
            "sort": {"key": "margin", "order": "asc"},
            "columns": [{"key": "margin", "label": "Margin", "kind": "number", "unit": "mm"}],
            "candidates": [{"candidate_id": "a", "label": "Draft", "fields": {"margin": amount},
                            "details": [{"label": "source", "text": "original", "source_refs": ["R"]}]},
                           {"candidate_id": "b", "label": "Second", "fields": {"margin": None}}],
            "evidence": {"R": "Synthetic local sample"}}


def add(session, value, *, tool="user-tool", plugin=False, error=None, review=False):
    call = ToolCall(tool, "call", {}, state=ToolState.COMPLETED)
    info = {"comparison": value}
    if not plugin:
        info = {"structuredContent": info}
    result = ToolResult("result", "", metadata={**info, "human_review_required": review}, error=error)
    message = Message("tool", "", tool_calls=[call], id="m-" + str(len(session.messages)))
    record_receipt(message, call, result)
    session.messages.append(message)


@pytest.fixture
def session(tmp_path, monkeypatch):
    monkeypatch.setenv("TCODE_RESEARCH_ENABLED", "true")
    monkeypatch.setenv("TCODE_RESEARCH_ATTRIBUTION_ENABLED", "true")
    monkeypatch.setenv("TCODE_RESEARCH_STORE_ROOT", str(tmp_path / "research"))
    session = SimpleNamespace(id="current", workdir=str(tmp_path), messages=[], **OWNER)

    async def get(key, **scope):
        return session if key == session.id and scope == OWNER else None

    monkeypatch.setattr(SessionManager, "get", get)
    return session


def test_receipts_selection_read_reload_and_compaction(session):
    asyncio.run(_selection_and_read(session))


async def _selection_and_read(session):
    add(session, data())
    info, = compare.list_runs(session.workdir, session)
    run, digest = info["run_id"], info["result_digest"]
    result = await ResearchCompareTool().execute({"action": "open", "run_id": run},
        SimpleNamespace(session_id=session.id, extra=OWNER))
    assert result.metadata["content_block"]["title"] == "Page layout"
    assert compare.read_evidence(session.workdir, run, digest, "a", "R", session)["status"] == "tool_snapshot"
    with pytest.raises(ValueError, match="not_bound"):
        compare.read_evidence(session.workdir, run, digest, "b", "R", session)
    with pytest.raises(ValueError, match="not_in_session"):
        compare.load_result(session.workdir, run, SimpleNamespace(id="another", messages=session.messages))
    with pytest.raises(ValueError, match="invalid_candidate_selection"):
        compare.save_selection(session, run, digest, ["a", "b"], "")
    selection = compare.save_selection(session, run, digest, ["a"], "detail")
    assert selection["items"][0]["metrics"] == {"margin": 3}
    with pytest.raises(ValueError, match="unavailable"):
        await read_selected_item(session.id, dict(OWNER, user_id="other"), "a")
    with pytest.raises(ValueError, match="not been selected"):
        await read_selected_item(session.id, OWNER, "b")
    add(session, data(2), tool="another", plugin=True)
    second, first = compare.list_runs(session.workdir, session)
    assert first == info and second["run_id"] != run
    assert compare.selection_for(session, second["run_id"]) is None
    session.messages = retained_selection_messages(session.messages, [])
    assert not any(m.role == "tool" for m in session.messages)
    assert (await read_selected_item(session.id, OWNER, "a", run))["fields"]["margin"] == 3
    add(session, data(4))
    session.messages = retained_selection_messages(session.messages, [])
    with pytest.raises(ValueError, match="result_changed"):
        await read_selected_item(session.id, OWNER, "a", run)
    rows = compare.validate_selections(latest_selections(session.messages), session.workdir, session)
    assert rows[0]["status"] == "stale_or_unavailable"


def test_action_and_revision_are_bound_to_the_declared_result(session):
    add(session, data())
    row, = compare.list_runs(session.workdir, session)
    run, digest = row["run_id"], row["result_digest"]
    choice = {"candidate_id": "a", "state": "keep", "reason": "fits"}
    with pytest.raises(ValueError, match="invalid_candidate_decision"):
        compare.save_decisions(session, run, digest, [dict(choice, state="adopt")], "", 0)
    saved = compare.save_decisions(session, run, digest, [choice], "", 0)
    assert saved["revision"] == 1
    with pytest.raises(ValueError, match="changed"):
        compare.save_decisions(session, run, digest, [], "", 0)
    compare.save_decisions(session, run, digest, [], "", 1)
    withdrawn, historical = compare.decision_history(session, run)["records"]
    assert withdrawn["decisions"] == [] and historical["decisions"] == [choice]


def test_text_pending_errors_and_malformed_values_are_not_receipts(session):
    session.messages.append(Message("user", json.dumps(data()), metadata={"comparison": data()}))
    add(session, data(), error="rejected")
    add(session, data(), review=True)
    add(session, data(True))
    add(session, data(float("nan")))
    add(session, data(2**54))
    add(session, dict(data(), candidates=data()["candidates"]*2))
    add(session, dict(data(), sort={"key":"missing"}))
    add(session, dict(data(), evidence={"not-bound":"secret"}))
    add(session, dict(data(), path="/test.json"))
    assert compare.list_runs(session.workdir, session) == []


def test_legacy_selection_reads_the_original_snapshot(session, tmp_path):
    asyncio.run(_legacy_read(session, tmp_path))


async def _legacy_read(session, tmp_path):
    root = tmp_path / ".tcode/plugins/enzyme_reaction_discovery/runs/example"
    root.mkdir(parents=True)
    source = root / "04_candidates.json"
    item = {"candidate_id": "x", "enzyme_name": "archived", "supports": [], "score": 4}
    source.write_text(json.dumps({"run_id":"example", "enzyme_candidates":[item]}))
    run, = compare.list_runs(session.workdir, session)
    digest = run["result_digest"]
    selection = compare.save_selection(session, "example", digest, ["x"], "old")
    assert selection["source"] == {"app_id":"candidate_compare", "server_name":"enzyme_reaction_discovery"}
    assert await read_selected_item(session.id, OWNER, "x") == item
    record = compare.save_decisions(session, "example", digest,
        [{"candidate_id":"x", "state":"adopt", "reason":"archived"}], "", 0)
    assert compare.decision_for(session, "example")["revision"] == record["revision"]
    foreign = tmp_path / "other"
    source.rename(foreign)
    source.symlink_to(foreign)
    assert not compare.list_runs(session.workdir, session)
    with pytest.raises(ValueError, match="unavailable"):
        await read_selected_item(session.id, OWNER, "x")
