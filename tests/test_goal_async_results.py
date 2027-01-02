"""Goal execution and acceptance must use the same complete, owned MCP data."""
import asyncio
import json

import pytest

from test_goal_mode import create, env as env
from tcode_agent.runtime.async_watcher import _build_continuation_payload
from tcode_agent.runtime.goal_evidence import measurement_sources, resolve_goal_evidence
from tcode_agent.server.goal_jobs import goal_result_entries, retain_goal_receipts


REF = {"broker": "tcode-local", "job_id": "job-1"}
DATA = {"run": "RUN-1", "rows": [dict(index=i, measurement=3000 + i, units="mV") for i in range(36)]}
QUOTE = '"index":35,"measurement":3035,"units":"mV"'
KEY = "LOCAL-test"


def collected(**changes):
    return {**REF, "validated": True, "status": "completed", "result_type": "generic",
            "target_result": DATA, **changes}


def payload(goal=True, *, ref=REF, summary="clipped preview", **changes):
    return _build_continuation_payload(
        identifier=KEY, reg={"session_id": "session", "target_tool": "scan"},
        issue={"state": "Done", "workspace": {"job_ref": ref}, "result_summary": summary},
        result_output=json.dumps({"content": [{"type": "text", "text": json.dumps(collected(**changes))}]}),
        goal_owned=goal,
    )


def receipt(key=KEY, **changes):
    return dict({"identifier": key, "session_id": "session", "origin_request_id": "mine",
                 "status": "completed", "job_id": "job-1", "result_receipt": payload()["result_receipt"]},
                **changes)


def bundle_inputs(**changes):
    bundle = {"kind": "artifact_bundle", "service_id": "lab", "bundle_id": "bundle-1"}
    member = {"artifact_id": "artifact-1", "sha256": "1" * 64}
    values = {"count": 9, "score_min": -1.23, "seed": 41}
    target = dict(job_id="remote-1", output_bundle=bundle, artifact_metrics={**member, "values": values})
    data = collected(result_type=None, target_result=target, remote_job_id="remote-1",
                     output_bundle={**bundle, "binding_fingerprint": "private-binding"})
    path = "artifacts/jobs/q/lab--bundle-1/measurements.dat"
    workspace = dict(job_ref=REF, expected_artifacts=["mcp_result.json"], transfer_state="ready",
                     artifacts=["/private/work/" + path], returned_file_preview=[path],
                     returned_file_receipts=[dict(**member, **bundle)])
    for key, value in changes.items():
        if key == "workspace":
            workspace.update(value)
        elif key == "metrics":
            target["artifact_metrics"].update(value)
        else:
            data[key] = value
    raw = json.dumps({"content": [{"type": "text", "text": json.dumps(data)}]})
    return dict(
        identifier=KEY, reg={"session_id": "session", "target_tool": "measure"},
        issue={"state": "Done", "workspace": workspace, "result_summary": raw},
        result_output=raw, goal_owned=True, materialized_output_path=".tcode/runs/private",
        additional_artifacts=[".tcode/runs/private/measurements.dat"],
    )


def test_restart_after_settlement_before_chat_delivery_keeps_complete_receipt(tmp_path, monkeypatch):
    from tcode_agent.runtime import async_watcher as watcher
    from tcode_agent.runtime.shared_tracker import SharedTracker

    root = str(tmp_path)
    monkeypatch.setenv("TCODE_WORKDIR", root)
    args = bundle_inputs(result_app={"server": "lab", "tool": "measure", "uri": "ui://lab/table"})
    raw = args["result_output"]
    args["reg"].update(sync_status="syncing", workdir=root)
    SharedTracker.upsert_issue({"id": "one", "identifier": KEY, "title": "measure", **args["issue"]},
                               workdir=root)
    continuation = _build_continuation_payload(**args)
    watcher._record_tracker_result(identifier=KEY, reg=args["reg"], issue=args["issue"],
                                   continuation=continuation, result_output=raw, workdir=root)
    # Re-open the tracker like a new process with no in-memory continuation.
    disk = SharedTracker.get_issue(identifier=KEY, workdir=root)
    reg = dict(session_id="session", workdir=root, sync_status="syncing")
    restored = asyncio.run(watcher._collect_job_result(KEY, reg, disk))
    assert restored == raw
    replayed = _build_continuation_payload(identifier=KEY, reg=reg, issue=disk, result_output=restored)
    assert replayed["result_receipt"] == continuation["result_receipt"]
    assert any(block.get("resource_uri") == "ui://lab/table" for block in replayed["content_blocks"])
    reg["sync_status"] = "succeeded"
    watcher._persist_sync_outcome(identifier=KEY, reg=reg, issue=disk, workdir=root,
                                  status="completed", phase="result_delivered", continuation=replayed)
    task = SharedTracker.get_task(identifier=KEY, workdir=root)
    assert task["metadata"]["async_watcher"]["sync_status"] == "succeeded"
    assert task["result_summary"] == continuation["result_receipt"]["inline_json"]


@pytest.fixture
def receipt_goal(env):
    session, _, client = env
    create(client)
    goal = session.metadata["goal_mode"]
    goal["run_ids"] = ["mine"]
    return session, goal


@pytest.fixture
def measurement_entries(receipt_goal):
    session, goal = receipt_goal
    retain_goal_receipts(session, goal, [receipt()])
    return goal_result_entries(session, goal)


def test_explicit_measurement_citations_require_the_same_job_and_exact_same_row(measurement_entries):
    entries = measurement_entries
    text = "| `LOCAL-test` | `index=35` | **measurement=3035** |"
    hints, mismatch = measurement_sources(text, entries)
    assert not mismatch and [h["claim"] for h in hints] == ["index=35", "measurement=3035"]
    assert all(hint["quote"] == "{" + QUOTE + "}" for hint in hints)
    assert len(measurement_sources(text, entries, 11)[0]) == 1
    bindings, bad = resolve_goal_evidence(text, hints, [], async_results=entries)
    assert not bad and len(bindings) == 2
    for other in ("3034", "30350", "-3035", "3035.1", "3.035e3"):
        assert measurement_sources(text.replace("3035", other), entries) == ([], True)
    for other in ("3035%", "3035e", "3035mV"):
        assert measurement_sources(text.replace("3035", other), entries) == ([], False)
    for other in ("LOCAL-notmine", "LOCAL-test2", "LOCAL-test LOCAL-2", "LOCAL-test\n", ""):
        assert measurement_sources(text.replace("`LOCAL-test`", other), entries) == ([], False)
    entries[0].content_preview = json.dumps({"rows": DATA["rows"][-1:] * 2})
    assert measurement_sources(text, entries) == ([], True)  # ambiguous row
    entries[0].truncated = True
    assert measurement_sources(text, entries) == ([], False)
