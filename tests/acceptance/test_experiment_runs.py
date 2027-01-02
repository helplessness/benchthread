"""Local rounds over a synthetic text tool and ordinary Job Protocol declarations."""
from __future__ import annotations

import asyncio
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException

from tcode_agent.mcp import _proxy, _review, artifact_boundary
from tcode_agent.mcp.manager_auto import MCPManager
from tcode_agent.research import experiment_runs as runs
from tcode_agent.research.experiment_store import ResearchExperimentStore as Experiments
from tcode_agent.research.topic_store import ResearchTopicStore as Topics
from tcode_agent.research.workspace_service import ResearchWorkspaceService
from tcode_agent.runtime.shared_tracker import SharedTracker
from tcode_agent.server import _shared, goal_computation, goal_research, human_review_api, research_api
from tcode_agent.server.job_protocol import _file_contract
from tcode_agent.session.manager import SessionManager
from tcode_agent.tools.base import ToolContext
from tcode_agent.workspace import AgentWorkspaceManager


_persist_review = _review.enqueue_human_review_issue
TARGET = ("notes-mcp", "summarize_mcp_server")
OWNER = dict(tenant_id="t", user_id="u", workspace_id="w")


def call(coro):
    return asyncio.run(coro)


def context(root):
    return ToolContext("session", "turn", "build", None, extra={**OWNER, "workdir": str(root)})


@pytest.fixture
def lab(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    root.mkdir()
    for name in ("TCODE_DESKTOP_MANAGED", "TCODE_INTERNAL_JOB_PROTOCOL_URL",
                 "TCODE_PROTEIN_RUNS_ROOT", "TCODE_SITE_ORIGIN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TCODE_WORKDIR", str(root))
    monkeypatch.setenv("TCODE_ASYNC_EXECUTION_MODE", "bridge")
    monkeypatch.setenv("TMCP_ARTIFACT_TARGET_SERVICES", json.dumps({TARGET[0]: "test-files"}))
    monkeypatch.setenv("TMCP_ARTIFACT_SERVICES", json.dumps({"test-files": {"url": "https://example.invalid"}}))
    monkeypatch.setenv("TCODE_RESEARCH_ENABLED", "1")
    monkeypatch.setenv("TCODE_RESEARCH_STORE_ROOT", str(tmp_path / "history"))
    monkeypatch.setattr(MCPManager, "_server_configs", {})
    monkeypatch.setattr(MCPManager, "is_initialized", lambda: True)
    monkeypatch.setattr(_proxy, "_list_server_tool_names", AsyncMock(return_value={TARGET[1]}))
    monkeypatch.setattr(_proxy, "get_agent_allowed_routed_servers", lambda *_: None)
    monkeypatch.setattr(_proxy, "_check_human_review_required", AsyncMock(return_value={"requires_review": False}))
    monkeypatch.setattr(_shared, "_approved_proxy_access_denial", lambda *_: None)
    from tcode_agent.runtime import async_watcher
    monkeypatch.setattr(async_watcher, "register", Mock())
    monkeypatch.setattr(async_watcher, "start_watcher", AsyncMock())
    upload = AsyncMock(return_value={"kind": "artifact", "artifact_id": "art-test"})
    monkeypatch.setattr(artifact_boundary, "upload_file_as_artifact", upload)
    monkeypatch.setattr(_review, "enqueue_human_review_issue", AsyncMock(return_value={"id": "review-1"}))
    monkeypatch.setattr(research_api, "_workspace_context", lambda req: SimpleNamespace(**OWNER))
    monkeypatch.setattr(research_api, "_workspace_path", lambda ctx: str(root))
    opts = {**OWNER, "workdir": str(root)}
    project, _ = Topics.ensure_project(title="Text comparison", **opts)
    pid = project.research_id
    session = SimpleNamespace(**opts, id="session", metadata={"research_id": pid}, parent_id="", messages=[])
    monkeypatch.setattr(SessionManager, "get", AsyncMock(return_value=session))
    hyp = Experiments.create_hypothesis(**opts, research_id=pid, statement="Check word counts")
    Experiments.set_hypothesis_status(hyp.hypothesis_id, "approved", **opts)
    def experiment():
        return Experiments.create_experiment(**opts, research_id=pid, hypothesis_id=hyp.hypothesis_id,
                                             title="Compare notes").experiment_id
    eid = experiment()
    for name in ("old.txt", "new.txt"):
        (root / name).write_text(name)
    properties = {"document": {"type": "string"}, "style": {"type": "string"},
                  "count": {"type": "integer"}, "options": {"type": "object"}, "items": {"type": "array"}}
    contract = {**_file_contract(*TARGET, [{"pointer": "/document", "kind": "file", "transport": "artifact"}]),
                "schema_hash": "c"*16, "validation": {"valid": True},
                "input_schema": {"type": "object", "properties": properties}}
    broker = AsyncMock(return_value=contract)
    monkeypatch.setattr(MCPManager, "call_tool", broker)
    return SimpleNamespace(root=root, ctx=context(root), opts=opts, eid=eid, project=pid, session=session,
                           experiment=experiment, contract=contract, broker=broker, upload=upload)


def historical(lab, *, portable=False, status="completed", source="", target=TARGET):
    # Construct a genuine unversioned Run with the old contract and saved bindings.
    old = {"kind": "artifact", "artifact_id": "art-old"} if portable else "old.txt"
    args = {"input_config": {"document": old, "style": "private-value"}}
    workspace = AgentWorkspaceManager.create(
        control_workdir=lab.root, task_id="LOCAL-old", session_id="session", kind="async-mcp",
        strategy="protein_run", domain="protein", agent_name="build",
        resource_context={"async_mcp_submission": {"server": target[0], "tool": target[1], "path_bindings": []}},
        task_contract={"research_experiment_id": lab.eid, "source_protein_run_id": source},
    )
    AgentWorkspaceManager.record_external_job(workspace, identifier="LOCAL-old", target_server=target[0],
        target_tool=target[1], status=status, phase=status, arguments=args, job_id="job-old")
    return workspace


def submit(lab, rid="", *, alias=False, eid=None, changes=None):
    payload = {"target_server": TARGET[0], "target_tool": TARGET[1],
               "_tcode_research_experiment": eid or lab.eid, **(changes or {"document": "new.txt"})}
    if rid:
        payload["_tcode_boltz_from_run" if alias else "_tcode_research_from_run"] = rid
    return _proxy.proxy_submit_job(server_name="job-protocol-mcp", tool_name="submit_job",
                                  description="", input_schema={}, args={"input_config": payload}, context=lab.ctx)


def review():
    result = _review.enqueue_human_review_issue.await_args.kwargs
    return dict(tool_server=result["server_name"], tool_name=result["tool_name"],
                review_data=deepcopy(result["review_data_extra"]), tool_args=deepcopy(result["args"]))


def resume(lab, row):
    return call(_shared._enqueue_approved_proxy_review(
        row, session_id="session", agent_name="build", workdir=str(lab.root), owner=OWNER))


@pytest.mark.parametrize("annotation", [
    {"writeOnly": True}, {"readOnly": True}, {"x-tmcp-source": "deployment"},
    {"x-tmcp-source": "runtime"}, {"$ref": "unavailable"},
])
def test_round_never_reuses_mixed_ownership_objects(annotation):
    from tcode_agent.research.experiment_rounds import _merge
    contract = {"input_schema": {"properties": {
        "style": {"type": "string"},
        "rows": {"type": "array", "items": {"type": "object", "properties": {
            "private": annotation, "name": {"type": "string"}}}},
    }}}
    old = {"rows": [{"private": "do not copy"}], "style": "old"}
    assert _merge(contract, old, {"style": "new"}, derive=True) == {"style": "new"}
    with pytest.raises(ValueError):
        _merge(contract, {}, old, derive=False)
    contract["input_schema"]["properties"]["rows"]["items"]["properties"]["private"] = {}
    assert _merge(contract, old, {"rows": [{"name": "public"}]}, derive=True) == {
        "style": "old", "rows": [{"name": "public"}]}


def test_offline_history_all_readers_and_scope(lab):
    ws = historical(lab, source="prior")
    rid = ws.workspace_id
    before = Path(ws.manifest_path).read_bytes()
    rows = runs.rounds_for(lab.root, [lab.eid])[lab.eid]
    assert rows[0]["source_run_id"] == "prior" and rows[0]["run_id"] == rid
    assert "private-value" not in str(rows)
    public = call(research_api.list_research_experiments(lab.project, None))
    assert public["experiments"][0]["protein_runs"] == rows
    branches = ResearchWorkspaceService(**lab.opts).research_branches(research_id=lab.project)
    assert branches["items"][0]["protein_runs"] == rows
    ref = dict(research_id=lab.project, experiment_id=lab.eid, run_id=rid, display="untrusted")
    expected = {"experiment_id": lab.eid, "source_run_id": rid}
    assert runs.checked_chat_round(ref, session_project=lab.project, **lab.opts) == expected
    session = SimpleNamespace(**lab.opts, metadata={"research_id": lab.project})
    body = SimpleNamespace(round_ref=ref, file_refs=[], wiki_context=None, research_context=None)
    assert goal_research._selection(session, body, None, None)["research_round"] == expected
    for other in ({"user_id": "x"}, {"tenant_id": "x"}, {"workspace_id": "x"}):
        with pytest.raises(ValueError):
            runs.checked_chat_round(ref, session_project=lab.project, **{**lab.opts, **other})
    for bad in (dict(ref, run_id="../wrong"), dict(ref, experiment_id=lab.experiment()),
                dict(ref, research_id="wrong")):
        with pytest.raises(ValueError):
            runs.checked_chat_round(bad, session_project=lab.project, **lab.opts)
    assert before == Path(ws.manifest_path).read_bytes()
    lab.broker.assert_not_awaited()
    lab.upload.assert_not_awaited()


@pytest.mark.parametrize("portable,alias,changes", [
    (False, True, {"document": "new.txt"}),
    (True, False, {"document": "new.txt"}),
    # Inheriting the same document is valid when another parameter actually changes.
    (False, False, {"style": "concise"}),
])
def test_derivation_review_resume_and_receipt(lab, portable, alias, changes):
    ws = historical(lab, portable=portable)
    original = Path(ws.manifest_path).read_bytes()
    result = call(submit(lab, ws.workspace_id, alias=alias, changes=changes))
    assert result.metadata.get("human_review_required"), result.error
    assert not hasattr(lab.ctx, "_experiment_run")
    row = review()
    # The stored attempt used a legacy envelope. The current service declares
    # flat business fields even though its method has an old-looking suffix.
    assert row["tool_args"] == {"document": "old.txt", "style": "private-value", **changes}
    assert "boltz_research" not in row["review_data"]
    assert row["review_data"]["experiment_run"]["source_protein_run_id"] == ws.workspace_id
    assert lab.broker.await_args_list[0].args == ("job-protocol-mcp", "describe_target_tool", {"input": {
        "target_server": TARGET[0], "target_tool": TARGET[1], "detail": "full"}})
    assert all(item.args[1] == "describe_target_tool" for item in lab.broker.await_args_list)
    lab.upload.assert_not_awaited()
    receipt = resume(lab, row)
    assert receipt["status"] == "queued", receipt
    assert receipt["identifier"].startswith("LOCAL-")
    new = Path(receipt["protein_run"]["run_root"]) / "manifest.json"
    manifest = json.loads(new.read_text())
    assert manifest["provenance"]["tool_calls"][0]["arguments"]["document"]["artifact_id"] == "art-test"
    contract = manifest["contract"]
    assert contract["research_experiment_id"] == lab.eid and contract["source_protein_run_id"] == ws.workspace_id
    assert contract["research_round_revision"] == row["review_data"]["experiment_run"]["revision"]
    assert contract["requires_new_review"] is True
    assert receipt["submit_input"]["workspace"]["review_lineage"]["single_use"] is True
    assert "experiment_run" not in str(receipt["submit_input"]["arguments"])
    assert lab.upload.await_count == 1 and lab.broker.await_count == 4
    assert Path(ws.manifest_path).read_bytes() == original
    persisted = SharedTracker.get_task(task_id=receipt["id"], workdir=str(lab.root))
    assert persisted["identifier"] == receipt["identifier"]
    assert new.parent.name in str(runs.rounds_for(lab.root, [lab.eid]))
    assert lab.broker.await_count == 4


def test_parallel_preview_is_once_and_equal_arguments_do_not_merge_experiments(lab):
    async def parallel():
        return await asyncio.gather(submit(lab), submit(lab))
    previews = call(parallel())
    assert all(item.metadata.get("human_review_required") for item in previews), previews
    assert _review.enqueue_human_review_issue.await_count == 1
    first = resume(lab, review())
    assert first["status"] == "queued", first
    other = lab.experiment()
    assert call(submit(lab, eid=other)).metadata.get("human_review_required")
    second = resume(lab, review())
    assert second["status"] == "queued" and first["identifier"] != second["identifier"]
    assert all(len(items) == 1 for items in runs.rounds_for(lab.root, [lab.eid, other]).values())


@pytest.mark.parametrize("fault", ["disabled", "outage", "stale", "frozen", "other_target", "pending",
                                   "outside", "alias_conflict", "malformed", "undeclared", "redirect",
                                   "same_file", "missing_old", "hardlink", "broker_outage", "broker_invalid",
                                   "unknown_field", "reserved_field", "bad_file_hash", "legacy_extra"])
def test_failures_never_fall_back_to_an_ordinary_job(lab, monkeypatch, fault):
    ws = historical(lab, status="running" if fault == "pending" else "completed",
                    target=("other", "tool") if fault == "other_target" else TARGET)
    changes = {"document": "new.txt"}
    if fault == "disabled":
        lab.contract["ok"] = False
    elif fault == "outage":
        lab.broker.side_effect = TimeoutError("do not echo")
    elif fault == "stale":
        lab.contract.pop("schema_hash")
    elif fault == "frozen":
        Experiments.update_experiment(lab.eid, status="completed", decision="", **lab.opts)
    elif fault == "outside":
        outside = lab.root.parent / "outside.txt"
        outside.write_text("outside")
        changes["document"] = str(outside)
    elif fault == "alias_conflict":
        changes["_tcode_boltz_from_run"] = "other"
    elif fault == "malformed":
        changes["_tcode_research_from_run"] = False
    elif fault == "undeclared":
        lab.contract.pop("input_schema")
    elif fault == "same_file":
        changes["document"] = "./old.txt"
    elif fault == "missing_old":
        (lab.root / "old.txt").unlink()
        changes = {"style": "other"}
    elif fault == "hardlink":
        (lab.root / "alias.txt").hardlink_to(lab.root / "old.txt")
        changes["document"] = "alias.txt"
    elif fault == "broker_outage":
        lab.broker.side_effect = [lab.contract, TimeoutError("do not echo")]
    elif fault == "broker_invalid":
        lab.contract["validation"] = {"valid": False, "errors": [{"message": "do not echo"}]}
    elif fault == "unknown_field":
        changes["unlisted"] = "other"
    elif fault == "reserved_field":
        lab.contract["input_schema"]["properties"]["user_id"] = {}
        changes["user_id"] = "other"
    elif fault == "bad_file_hash":
        lab.contract["files_hash"] = "0"*16
    elif fault == "legacy_extra":
        changes["_tcode_research_experiment"] = ""
    elif fault == "redirect":
        lab.contract["target_server"] = "other"
    result = call(submit(lab, "" if fault == "malformed" else ws.workspace_id, changes=changes))
    assert result.error and "do not echo" not in result.error, result
    assert not result.metadata.get("human_review_required")
    _review.enqueue_human_review_issue.assert_not_awaited()
    lab.upload.assert_not_awaited()
    assert len(runs.rounds_for(lab.root, [lab.eid])[lab.eid]) == 1


@pytest.mark.parametrize("fault", ["input", "version", "owner", "overridden", "frozen", "disabled", "old",
                                   "entry_lost", "removed", "different_endpoint", "digest_changed"])
def test_review_rechecked_before_upload(lab, fault):
    ws = historical(lab)
    assert call(submit(lab, ws.workspace_id)).metadata.get("human_review_required")
    row = review()
    if fault == "input":
        (lab.root / "new.txt").write_text("changed")
    elif fault == "version":
        lab.contract["schema_hash"] = "b"*16
    elif fault == "owner":
        row["review_data"]["experiment_run"]["research_experiment_id"] = lab.experiment()
    elif fault == "overridden":
        row["approved_tool_args_override"] = {"document": "new.txt", "style": "changed"}
    elif fault == "frozen":
        Experiments.update_experiment(lab.eid, status="completed", decision="", **lab.opts)
    elif fault == "disabled":
        lab.broker.side_effect = ConnectionError("do not echo")
    elif fault == "old":
        row["review_data"]["boltz_research"] = row["review_data"].pop("experiment_run")
    elif fault == "entry_lost":
        del row["review_data"]["experiment_run"]
    elif fault == "removed":
        Path(ws.manifest_path).unlink()
    elif fault == "different_endpoint":
        lab.contract["target_version"] = "changed"
    elif fault == "digest_changed":
        row["review_data"]["experiment_run"]["revision"] = "x"*64
    result = resume(lab, row)
    assert result["status"] == "failed" and not result.get("identifier"), result
    lab.upload.assert_not_awaited()
    assert len(runs.rounds_for(lab.root, [lab.eid])[lab.eid]) == (0 if fault == "removed" else 1)


def test_ordinary_mcp_does_not_inspect_history(lab, monkeypatch):
    from tcode_agent.research import experiment_rounds
    monkeypatch.setattr(experiment_rounds, "prepare", Mock(side_effect=AssertionError("plain request")))
    lab.broker.reset_mock()
    execute = AsyncMock(return_value=_proxy.ToolResult(title="notes", output="ok"))
    monkeypatch.setattr(_proxy, "_submit_authorized_job", execute)
    ordinary = {"target_server": TARGET[0], "target_tool": TARGET[1], "document": "new.txt", "style": "ok"}
    result = call(_proxy.proxy_submit_job(server_name="job-protocol-mcp", tool_name="submit_job",
        description="", input_schema={}, args={"input_config": ordinary}, context=lab.ctx))
    assert not result.error and execute.await_count == 1
    assert execute.await_args.kwargs["tool_args"] == {"document": "new.txt", "style": "ok"}
    lab.broker.assert_awaited_once()
    assert lab.broker.await_args.args[1] == "describe_target_tool"


def test_user_mcp_two_real_rounds_without_a_special_service(lab, monkeypatch, tmp_path):
    """FastMCP and TCode's gateway run locally. No model, external broker or file service."""
    import sqlite3
    from fastmcp import Client, FastMCP
    from tcode_agent.server import job_protocol as gateway
    from tcode_agent.workspace import async_protein_run as durable

    calls = []
    text_service = FastMCP("text")

    @text_service.tool
    def annotate(text: str, count: int, labels: list[str], options: dict[str, str]) -> dict:
        calls.append((text, count, labels, options))
        return {"text": text * count}

    server, tool = "local-notes", "annotate"
    for key in ("TMCP_ARTIFACT_SERVICES", "TMCP_ARTIFACT_TARGET_SERVICES"):
        monkeypatch.delenv(key)
    monkeypatch.setenv("TCODE_INTERNAL_JOB_PROTOCOL_URL", "http://127.0.0.1:1/mcp")
    state = tmp_path / "active.sqlite3"
    monkeypatch.setenv("TCODE_WORKSPACE_STATE_DB", str(state))
    with sqlite3.connect(state) as db:
        db.execute("CREATE TABLE workspace_states(tenant_id, user_id, workspace_id, status, generation)")
        db.execute("INSERT INTO workspace_states VALUES ('t','u','w','active',1)")
    broker = gateway.JobProtocol(tmp_path)
    entry = {"url": "https://local.example.invalid/mcp", "invocation_mode": "async"}
    monkeypatch.setattr(broker, "configured_entries", lambda: {server: entry})

    def local_client(target, *_, **kwargs):
        assert target["server"] == server
        return Client(text_service)

    monkeypatch.setattr(gateway, "_client", local_client)
    monkeypatch.setattr(_proxy, "_list_server_tool_names", AsyncMock(return_value={tool}))

    async def describe(name, action, data):
        assert (name, action) == ("job-protocol-mcp", "describe_target_tool")
        return await broker.describe(data["input"])

    lab.broker.side_effect = describe

    async def execute(values, previous=""):
        payload = {"target_server": server, "target_tool": tool, "_tcode_research_experiment": lab.eid, **values}
        if previous:
            payload["_tcode_research_from_run"] = previous
        preview = await _proxy.proxy_submit_job(server_name="job-protocol-mcp", tool_name="submit_job",
            args={"input_config": payload}, description="", input_schema={}, context=lab.ctx)
        assert preview.metadata.get("human_review_required"), preview.error
        assert len(calls) == int(bool(previous))
        row = review()
        receipt = await _shared._enqueue_approved_proxy_review(
            row, session_id="session", agent_name="build", workdir=str(lab.root), owner=OWNER)
        assert receipt["status"] == "queued", receipt
        saved = SharedTracker.get_task(task_id=receipt["id"], workdir=str(lab.root))
        link = receipt["protein_run"]
        args, bindings = durable.queued_submission_inputs(link, saved)
        assert not bindings and args == row["tool_args"] and "_tcode" not in str(args)
        request = {**saved["submit_input"], "arguments": args}
        issued = await broker.submit(request)
        await broker.tasks[issued["job_id"]]
        with broker.db() as db:
            job = broker.load(db, issued["job_id"])
        assert job["status"] == "completed" and job["result"]["text"] == args["text"] * args["count"]
        # A lost receipt with the same id must not run the tool again.
        assert (await broker.submit(request))["job_id"] == issued["job_id"]
        assert durable.update_status(link, identifier=receipt["identifier"], status="completed",
            phase="completed", target_server=server, target_tool=tool, metadata={"job_id": issued["job_id"]})
        return link["workspace_id"]

    old = {"text": "just/text", "count": 1, "labels": ["first"], "options": {"case": "keep", "trim": "yes"}}
    first = call(execute(old))
    second = call(execute({"count": 2, "options": {"trim": "no"}}, first))
    assert calls == [(old["text"], 1, ["first"], old["options"]), (old["text"], 2, ["first"], {"trim": "no"})]
    assert first != second and _review.enqueue_human_review_issue.await_count == 2
    lab.broker.side_effect = ConnectionError()
    rows = runs.rounds_for(lab.root, [lab.eid])[lab.eid]
    assert {i["run_id"]: i["source_run_id"] for i in rows} == {first: "", second: first}
    lab.upload.assert_not_awaited()


def test_durable_review_replayed_once_and_no_extra_turn(lab, monkeypatch):
    # Simulate a refused connection to the review UI. Exercise the actual
    # SQLite mirror, approval handler and conflicting resume callbacks.
    import aiohttp
    from tcode_agent.server.state import ServerState
    monkeypatch.setattr(_review, "enqueue_human_review_issue", _persist_review)
    monkeypatch.setattr(_review, "aiohttp", SimpleNamespace(
        ClientSession=Mock(side_effect=aiohttp.ClientConnectorError(None, OSError("offline"))),
        ClientConnectorError=aiohttp.ClientConnectorError, ClientSSLError=aiohttp.ClientSSLError))
    monkeypatch.setattr(ServerState, "is_running", lambda *_: False)
    monkeypatch.setattr(ServerState, "get_or_create_session", lambda *a, **kw: {})
    monkeypatch.setattr(ServerState, "get_or_create_agent", lambda *_: SimpleNamespace(messages=[]))
    preview = call(submit(lab))
    assert preview.metadata.get("tracker") == "sqlite", preview.error
    key = preview.metadata["id"]
    def current():
        return SharedTracker.get_review(review_id=key, workdir=str(lab.root))
    assert current()["review_data"]["experiment_run"]["research_experiment_id"] == lab.eid
    assert not call(goal_computation.auto_approve_computation(current(), lab.session))
    monkeypatch.setattr(human_review_api, "_find_review_for_request", lambda *_: (str(lab.root), current()))
    fired = asyncio.Event()
    original = human_review_api._resume_review_once
    async def double(row, **kw):
        try:
            await asyncio.gather(original(row, **kw), original(row, **kw))
        finally:
            fired.set()
    monkeypatch.setattr(human_review_api, "_resume_review_once", double)
    async def approve():
        response = await human_review_api.approve_human_review(human_review_api.HumanReviewApproveRequest(issue_id=key), None)
        assert response["status"] == "approved"
        await asyncio.wait_for(fired.wait(), 10)
    call(approve())
    done = current()
    assert done["resume_status"] == "completed", done["resume_result"]
    assert done["resume_result"]["started"] is False and done["resume_result"]["approved_action"]["identifier"]
    assert lab.upload.await_count == 1 and len(runs.rounds_for(lab.root, [lab.eid])[lab.eid]) == 1


@pytest.mark.parametrize("legacy", [True, False])
def test_review_handler_rejects_stale_or_mutated_receipts(lab, monkeypatch, legacy):
    row = {"id": "r", "status": "pending_review", "tool_args": {"document": "new.txt"},
           "review_data": {"boltz_research" if legacy else "experiment_run": {}}}
    monkeypatch.setattr(human_review_api, "_find_review_for_request", lambda *_: (str(lab.root), row))
    request = human_review_api.HumanReviewApproveRequest(
        issue_id="r", approved_tool_args_override=None if legacy else {"document": "old.txt"})
    with pytest.raises(HTTPException) as exc:
        call(human_review_api.approve_human_review(request, None))
    assert exc.value.status_code == 409 and row["status"] == "pending_review"
    assert not call(goal_computation.auto_approve_computation(row, lab.session))
    lab.broker.assert_not_awaited()
    lab.upload.assert_not_awaited()


@pytest.mark.parametrize("action", ["retry", "resume"])
def test_manual_job_actions_cannot_replay_an_approved_submission(lab, monkeypatch, action):
    from tcode_agent.server import job_replay, protein_runs_api as api

    # A historical failed run does not carry the new single-use marker.
    ws = historical(lab, status="failed")
    original = Path(ws.manifest_path).read_bytes()
    monkeypatch.setattr(api, "_workspace_context", lambda _: SimpleNamespace(**OWNER))
    monkeypatch.setattr(api, "_workspace_path", lambda _: lab.root.resolve())
    link = {"workspace_id": ws.workspace_id, "control_workdir": str(lab.root)}
    assert job_replay.replay_denial({}, OWNER, {"resume_data":{"protein_run":link}}, {}) == job_replay.FRESH_REVIEW
    assert not job_replay.replay_denial({}, OWNER, {}, {})
    assert job_replay.replay_denial({}, OWNER, {"protein_run":{**link,"control_workdir":"/other"}}, {})
    detail = call(api.get_protein_run(ws.workspace_id, SimpleNamespace(headers={}, query_params={})))
    assert detail["action_policy"]["retry"]["available"] is False
    assert detail["action_policy"]["retry"]["reason"] == job_replay.FRESH_REVIEW
    monkeypatch.setattr(_shared, "_find_related_symphony_issue", lambda _: None)
    monkeypatch.setattr(_shared, "_normalize_lifecycle_status", lambda *_: "failed")
    monkeypatch.setattr(_shared, "_snapshot_job_state", Mock(side_effect=AssertionError("must not snapshot")))
    monkeypatch.setattr(_shared, "_job_workspace_context", lambda _: None)
    for restricted in [
        {"review_lineage":{"identifier":"review-1","status":"approved"}},
        {"custom_mcp_input_transport":{"bindings":[]}}, {"input_file_contract":{"schema_hash":"test"}},
        {"job_protocol_backend":"tcode-local"}, {"protein_run":link},
    ]:
        job = {"submission":{"workspace":restricted, "target_server":"demo"}}
        workspace = {**OWNER, "resume_supported":True}
        diagnostics = call(_shared._job_action_diagnostics("job", job, workspace, lifecycle_status="failed"))
        assert not diagnostics["retry_available"] and not diagnostics["resume_available"]
        with pytest.raises(HTTPException) as exc:
            call(_shared._submit_job_action(job_id="job", action=action, source=(job, workspace)))
        assert exc.value.status_code == 409 and exc.value.detail == job_replay.FRESH_REVIEW
    lab.broker.assert_not_awaited()
    assert Path(ws.manifest_path).read_bytes() == original


def test_local_capability_has_no_dispatch_branch_for_mcp_or_experiment(lab):
    from tcode_agent.protocol.legacy_jobs import LOCAL_CHANNEL_SERVERS
    for server in LOCAL_CHANNEL_SERVERS.values():
        result = call(_proxy.proxy_submit_job(server_name="job-protocol-mcp", tool_name="submit_job",
            description="", input_schema={}, args={"input_config":{"target_server":server, "target_tool":"test", "note":"a"}},
            context=lab.ctx))
        assert result.error and "原入口" in result.error
    lab.broker.assert_not_awaited()
