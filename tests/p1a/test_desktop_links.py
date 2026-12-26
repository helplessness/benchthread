"""P7-A. Only synthetic stored facts and local files. No computation or provider calls."""

import asyncio
import json
from contextlib import closing
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, Response
from test_drafts import page, seed

from tcode_agent.runtime import async_resume as resume
from tcode_agent.protocol.compute import Submission
from tcode_agent.server import desktop_compute as compute
from tcode_agent.server import project_roots
from tcode_agent.server import desktop_files as files
from tcode_agent.server import desktop_links as links
from tcode_agent.server.compute.gateway import outcome
from tcode_agent.server.state import ServerState
from tcode_agent.session.manager import SessionManager

run = asyncio.run


def cold(mp):
    for name, value in [("_loaded", False), ("_sessions", {}), ("_lock", None)]:
        mp.setattr(SessionManager, name, value)


@pytest.fixture
def linked(desktop, monkeypatch):
    with desktop() as (root, owner, _):
        cold(monkeypatch)
        monkeypatch.setattr(ServerState, "_workdir", str(root))
        original = "请在计算完成后核对保存数量。"
        reference = resume.SITE_PREFIX + "f" * 32
        seed(root, owner, messages=[
            {"role": "user", "id": "one", "content": "private previous turn"},
            {"role": "user", "id": links._message(reference), "content": original},
        ])
        station = {
            "site": "s1",
            "origin": "https://s1.test",
            "label": "Lab",
            "binding": "a" * 64,
            "instance": "S1",
            "tenant": "lab",
            "user": "alice",
        }
        project = files.Project.get(owner)
        window = page(owner)
        scope = {"workspace_id": owner.workspace_id, "session_id": "same"}
        task = Submission(
            request_id="my-origin",
            origin_ref="opaque",
            target_id="example",
            target_version="v1",
            digest_profile="jcs-v1",
            parameters={},
            inputs=[],
            output_contract="artifact-bundle-v1",
            contract_digest="sha256:" + "1" * 64,
        )
        manifest = {
            "files": [
                {"relative_path": "never-saved.txt", "size": 4},
                {"relative_path": "saved.txt", "size": 4},
            ]
        }
        ref = {"kind": "artifact_bundle", "bundle_id": "private-bundle"}
        job = {
            "instance_id": "S1",
            "request_id": task.request_id,
            "execution_id": "exec-" + "1" * 32,
            "source": "desktop",
            "request_digest": task.checksum(compute._identity(station)),
            "origin_ref": task.origin_ref,
            "acceptance": "accepted",
            "attempt": 1,
            "revision": 7,
            "target_id": task.target_id,
            "target_tool": "process",
            "target_version": task.target_version,
            "contract_digest": task.contract_digest,
            "execution_state": "succeeded",
            "handoff_state": "finished",
            "check_state": "known",
            "publication_state": "published",
            "result_available": True,
            "continuation_ready": True,
            "artifact": {
                "ref": ref,
                "source": "site",
                "verification": "registered",
                "conclusion": "unconfirmed",
                "manifest_digest": compute.digest(manifest),
                "count": 2,
                "size": 8,
            },
        }
        t = SimpleNamespace(
            owner=owner,
            station=station,
            actors=[station],
            project=project,
            root=root,
            receipt=job,
            calls=[],
            copies={1: "delivered"},
            window=window,
            original=original,
            status=200,
        )

        async def relay(action, **kwargs):
            if action == "compute-sites":
                return t.actors
            assert action == "compute" and not kwargs.get("body")
            assert kwargs["target"]["binding"] == t.actors[0]["binding"]
            op = kwargs["op"]
            t.calls.append(op)
            assert op == "requests/my-origin"
            return {"status": t.status, "value": dict(job)}

        async def channel(a):
            return {"binding": station["binding"]}

        async def info(a, channel):
            assert a.ref == ref
            return {"ref": ref, "count": 2, "size": 8, "manifest": manifest}

        def call(action, **opts):
            payload = compute.Operation(action=action, target=links._target(t.actors[0]), **scope, **opts)
            return run(compute.desktop_compute(payload, window, Response()))

        monkeypatch.setattr(compute.site, "available", lambda: True)
        monkeypatch.setattr(compute.site, "call", relay)
        t.original_file_ops = {key: getattr(files, key) for key in ("_open", "_info", "_copies")}
        monkeypatch.setattr(files, "_open", channel)
        monkeypatch.setattr(files, "_info", info)
        monkeypatch.setattr(files, "_copies", lambda *a, **kwargs: t.copies)
        # The public desktop handler cannot create a link. Seed an existing
        # record as it appeared on disk before that entry point was removed.
        with project_roots.database(str(root)) as db, db:
            db.execute("""CREATE TABLE desktop_compute_refs (
                subject TEXT,request_id TEXT,digest TEXT,source TEXT,workspace_id TEXT,generation INTEGER,
                session_id TEXT,target_id TEXT,target_version TEXT,delivery TEXT,binding TEXT,execution_id TEXT,
                state TEXT,created INTEGER,local_task_ref TEXT,session_stamp TEXT,instruction_hash TEXT,
                follow_up INTEGER,contract_digest TEXT,PRIMARY KEY(subject,request_id))""")
            db.execute("""INSERT INTO desktop_compute_refs VALUES
                (?,?,?,?,?,?,?,?,?,'site',?,NULL,'pending',unixepoch(),?,?,?,1,?)""",
                (compute._scope(station), task.request_id, job["request_digest"], task.origin_ref, owner.workspace_id,
                 project.generation, "same", task.target_id, task.target_version, station["binding"], reference,
                 links.stamp(project, "same"), compute.digest(original), task.contract_digest))
        t.call = call
        t.ref = call("links")["links"][0]["reference"]
        t.read = lambda: call("linked", key=t.ref)
        t.claim = lambda proof: run(
            links.claim(window, owner, run(SessionManager.get("same")), t.ref, "user-request", proof)
        )
        yield t


def test_first_read_after_restart_loads_bundled_sdk_before_space(linked, monkeypatch):
    calls = []
    load, start = files.sdk, files._open

    def sdk():
        calls.append("load")
        return load()

    async def open_space(request):
        calls.append("open")
        return await start(request)

    cold(monkeypatch)
    monkeypatch.setattr(files, "sdk", sdk)
    monkeypatch.setattr(files, "_open", open_space)
    assert linked.read()["continuation"] == "ready"
    assert calls == ["load", "open"]


def test_overview_is_local_only_and_does_not_rebind_pending_receipts(linked):
    from tcode_agent.protocol.compute import receipt_key

    t = linked
    job = t.receipt
    [item] = t.call("overview")["links"]
    assert item["target"]["site"] == "s1" and item["session_id"] == "same"
    assert item["later"] is True
    assert item["execution_id"] is None and item["receipt"] == receipt_key(
        job["request_id"], job["request_digest"], job["origin_ref"], job["target_id"],
        job["target_version"], job["contract_digest"])
    assert "my-origin" not in str(item)
    t.actors[0]["user"] = "other"
    [other] = t.call("overview")["links"]
    assert other["target"] is None and "receipt" not in other and "execution_id" not in other
    assert t.calls == [] and links._link(t.ref)["state"] == "pending"
    t.actors[0]["user"] = "alice"
    with pytest.raises(HTTPException) as error:
        t.call("unlink", key=t.ref)
    assert error.value.status_code == 409
    assert t.read()["continuation"] == "ready"
    assert t.call("overview")["links"][0]["execution_id"] == job["execution_id"]
    assert t.call("unlink", key=t.ref)["detached"]
    assert t.call("overview") == {"links": []}


def test_two_historical_sites_same_job_and_local_session_stay_independent(linked, monkeypatch):
    t = linked
    second = dict(t.station, site="s2", origin="https://s2.test", instance="S2", binding="b" * 64)
    other = resume.SITE_PREFIX + "e" * 32
    key = t.receipt["execution_id"]
    with project_roots.database(str(t.root)) as db, db:
        db.execute("UPDATE desktop_compute_refs SET state='accepted',execution_id=?", (key,))
        db.execute("""INSERT INTO desktop_compute_refs
            SELECT ?,request_id,?,source,workspace_id,generation,session_id,target_id,target_version,
                delivery,?,execution_id,state,created,?,session_stamp,instruction_hash,follow_up,contract_digest
            FROM desktop_compute_refs WHERE local_task_ref=?""",
            (compute._scope(second), compute.digest("second"), second["binding"], other, t.ref))
    t.actors = [second, t.station]
    cold(monkeypatch)
    overview = {v["reference"]: v for v in t.call("overview")["links"]}
    assert set(overview) == {t.ref, other}
    assert {v["execution_id"] for v in overview.values()} == {key}
    assert {v["session_id"] for v in overview.values()} == {"same"}
    assert overview[t.ref]["target"]["site"] == "s1" and overview[other]["target"]["site"] == "s2"
    # Even if the numeric execution and request IDs match, S2 cannot use S1's reference.
    with pytest.raises(HTTPException):
        t.call("unlink", key=t.ref)
    t.actors = [second]
    by_ref = {v["reference"]: v for v in t.call("links")["links"]}
    assert by_ref[t.ref]["target"] is None and by_ref[other]["target"]["site"] == "s2"
    assert t.call("unlink", key=other)["detached"]
    t.actors = [t.station]
    assert t.calls == [] and t.read()["continuation"] == "ready"
    assert t.calls == ["requests/my-origin"]
    assert [v["reference"] for v in t.call("links")["links"]] == [t.ref]


def test_cold_recover_and_detach(linked, monkeypatch):
    t = linked
    assert t.ref.startswith(resume.SITE_PREFIX) and "S1" not in t.ref
    assert not t.calls
    cold(monkeypatch)
    assert t.read()["continuation"] == "ready"
    assert t.calls == ["requests/my-origin"]
    assert links._link(t.ref)["session_id"] == "same"
    assert len(t.call("links")["links"]) == 1
    assert links._link(t.ref)["state"] == "accepted"
    assert t.call("unlink", key=t.ref)["detached"]
    assert not t.call("links")["links"]
    with pytest.raises(HTTPException):
        t.read()
    with pytest.raises(HTTPException):
        t.call("unlink", key=t.ref)
    assert t.calls == ["requests/my-origin"]
    assert t.receipt["execution_state"] == "succeeded"


@pytest.mark.parametrize("state", ["running", "succeeded", "stopping", "downloading"])
def test_unlink_never_stops_remote_or_takes_away_saved_files(linked, state, home, monkeypatch):
    from copy import deepcopy
    from test_desktop_files import managed_files

    t = linked
    if state in ("running", "stopping"):
        t.receipt.update(execution_state="running", handoff_state="running", result_available=False,
                         continuation_ready=False, publication_state="none", artifact=None,
                         stop_origin="user" if state == "stopping" else None)
    before = deepcopy(t.receipt)
    previous = t.project.directory / "previous.txt"
    previous.write_text("previously copied")
    snapshot = t.read()
    if state == "downloading":
        for key, operation in t.original_file_ops.items():
            monkeypatch.setattr(files, key, operation)
        local = managed_files(home, t.root, t.owner, monkeypatch, station=links._target(t.station).model_dump())
        data = b"s" * (local.segment + 23)
        (local.base / "approved.bin").write_bytes(data)
        ref = local.call("confirm", ticket=local.call("upload", file="approved.bin")["ticket"])["ref"]

        async def during_download():
            local.during_download = None
            assert 0 < local.received < len(data)
            cmd = compute.Operation(action="unlink", target=links._target(t.station),
                                    workspace_id=t.owner.workspace_id, session_id="same", key=t.ref)
            assert (await compute.desktop_compute(cmd, t.window, Response()))["detached"]

        local.during_download = during_download
        local.call("confirm", ticket=local.call("save", ref=ref)["ticket"])
        assert (local.base / "upload/approved.bin").read_bytes() == data
        assert local.call("stat", ref=ref)["size"] == len(data)
    else:
        assert t.call("unlink", key=t.ref)["detached"]
    assert not t.call("overview")["links"] and not t.call("links")["links"]
    assert previous.read_text() == "previously copied"
    assert t.receipt == before and t.calls == ["requests/my-origin"]
    with pytest.raises(HTTPException):
        t.read()
    if snapshot.get("proof"):
        with pytest.raises(ValueError, match="原会话"):
            t.claim(snapshot["proof"])


def test_only_original_user_and_selected_copy(linked, monkeypatch):
    t = linked
    t.copies = {}
    preview = t.read()
    assert preview["continuation"] == "save"
    with pytest.raises(ValueError):
        t.claim(preview["proof"])
    t.copies = {1: "delivered"}
    accepted = t.read()
    assert accepted["saved"] == 1 and accepted["continuation"] == "ready"
    t.actors = [dict(t.station, user="bob", binding="b" * 64)]
    cold(monkeypatch)
    assert t.call("links") == {"links": [{"reference": t.ref, "target": None}]}
    with pytest.raises(HTTPException):
        t.read()
    with pytest.raises(ValueError):
        t.claim(accepted["proof"])
    t.actors = [dict(t.station, binding="c" * 64)]
    with pytest.raises(ValueError):
        t.claim(accepted["proof"])
    proof = t.read()["proof"]
    assert proof != accepted["proof"]
    scope = t.claim(proof)
    with pytest.raises(ValueError):
        t.claim(proof)
    payload = resume.resume_context_json(scope)
    assert t.original in payload
    assert not any(
        s in payload
        for s in [
            "private previous turn",
            "never-saved",
            "saved.txt",
            "private-bundle",
            "alice",
            "exec-",
            "my-origin",
            "s1.test",
        ]
    )
    token = resume.active_resume.set(scope)
    try:
        with pytest.raises(PermissionError):
            resume.assert_submission_allowed("example", "process")
        with pytest.raises(PermissionError):
            resume.assert_submission_allowed("job-protocol-mcp", "submit_job")
    finally:
        resume.active_resume.reset(token)
    run(resume.commit_resume(scope, session_id="same"))
    assert t.read()["continuation"] == "continued"
    cold(monkeypatch)
    with pytest.raises(ValueError):
        t.claim(proof)
    assert t.calls.count("requests/my-origin") > 1 and "jobs" not in t.calls


@pytest.mark.parametrize(
    "field,bad",
    [
        ("target_id", "other"),
        ("target_tool", ""),
        ("target_tool", "another-tool"),
        ("target_version", "v2"),
        ("source", "site"),
        ("instance_id", "copy"),
        ("execution_id", "exec-" + "9" * 32),
        ("request_digest", "different"),
        ("attempt", 2),
        ("revision", 8),
        ("execution_state", "failed"),
        ("handoff_state", "unknown"),
        ("check_state", "unknown"),
        ("result_available", False),
        ("continuation_ready", False),
        ("publication_state", "pending"),
        ("contract_digest", "other"),
        ("origin_ref", "fake"),
    ],
)
def test_no_claim_for_forged_changed_or_incomplete_receipt(linked, field, bad):
    t = linked
    proof = t.read()["proof"]
    t.receipt[field] = bad
    with pytest.raises(ValueError):
        t.claim(proof)
    assert not resume.site_claim_state(t.owner, "same", t.ref)


@pytest.mark.parametrize(
    "case", ["revoked", "copy", "context", "contract", "gate", "fake", "removed", "detached"]
)
def test_reject_before_claim_or_prompt(linked, case):
    t = linked
    proof = t.read()["proof"]
    if case == "revoked":
        t.status = 403
    if case == "copy":
        t.copies = {1: "changed"}
    if case == "context":
        run(SessionManager.mutate("same", lambda s: s.messages.pop()))
    if case == "contract":
        t.receipt["continuation_ready"] = False
    if case == "gate":
        t.window.scope["headers"].pop()
    if case == "fake":
        proof = "forged"
    if case == "removed":
        t.actors = []
    if case == "detached":
        t.call("unlink", key=t.ref)
    with pytest.raises(ValueError):
        t.claim(proof)
    assert not resume.site_claim_state(t.owner, "same", t.ref)
    with pytest.raises(ValueError):
        resume.claim_resume(None, t.ref, "pretend")


def test_interrupted_claim_is_not_reissued_even_if_process_exited(linked, monkeypatch):
    t = linked
    proof = t.read()["proof"]
    scope = t.claim(proof)
    t.actors = []
    with pytest.raises(ValueError):
        run(resume.recheck_site(scope))
    t.actors = [t.station]
    with closing(resume._connect()) as db, db:
        db.execute(
            "UPDATE claims SET process=? WHERE identifier=?", (resume.socket.gethostname() + ":999995", t.ref)
        )
    cold(monkeypatch)
    assert t.read()["continuation"] == "review"
    with pytest.raises(ValueError):
        t.claim(proof)
    resume.finish_resume(scope, completed=False)
    with pytest.raises(ValueError):
        t.claim(proof)


@pytest.mark.parametrize(
    "flag",
    [
        {"isError": True},
        {"target_result": {"isError": True}},
        {"validated": False},
        {"rejected_artifacts": ["x"]},
        {"rejected_artifact_count": 1},
    ],
)
def test_a_tool_error_is_not_success(flag):
    assert outcome(dict(status="completed", **flag)) == "unknown"


@pytest.mark.parametrize("revoked", [False, True])
def test_one_minimal_prompt_under_current_authority(linked, monkeypatch, revoked):
    from tcode_agent.harness.prompt_builder import AgentPromptBuilder, ChatResponse

    t = linked
    t.copies = {1: "delivered"}
    scope = t.claim(t.read()["proof"])
    agent = SimpleNamespace(agent_info=SimpleNamespace(temperature=0), _reasoning_effort=None)
    builder = AgentPromptBuilder(agent)
    sent = []

    async def model(messages, tools, **_):
        assert tools is None
        sent.append(json.loads(messages[1].content))
        return ChatResponse(content="只核对件数")

    monkeypatch.setattr(builder, "_provider_chat", model)
    monkeypatch.setattr(builder, "_provider_max_input_chars", lambda: 4000)
    if revoked:
        t.actors = []
    token = resume.active_resume.set(scope)
    try:
        if not revoked:
            assert run(builder.call_llm([object()]))[:2] == ("只核对件数", None)
        with pytest.raises(ValueError):
            run(builder.call_llm([object()]))
        assert sent == (
            []
            if revoked
            else [
                {
                    "original_request": t.original,
                    "saved_files": 1,
                    "registered_files": scope["result"]["registered_files"],
                }
            ]
        )
    finally:
        resume.active_resume.reset(token)
        resume.finish_resume(scope, completed=not revoked)


def test_simultaneous_lease_requests(linked):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    linked.read()
    session = run(SessionManager.get("same"))
    rendezvous = Barrier(2)

    def try_claim(_):
        rendezvous.wait(timeout=5)
        try:
            return resume._reserve(session, linked.ref, managed=True)
        except ValueError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(r is not None for r in pool.map(try_claim, range(2))) == 1

def test_receipt_only_turn_cannot_discover_resume_or_launch_workflows(monkeypatch):
    from tcode_agent.server import workflow_dispatch as workflow

    def unexpected(*args, **kwargs):
        pytest.fail("a receipt must not reach the workflow catalog, model, or executor")

    monkeypatch.setattr(workflow, "background_allowed", lambda: True)
    monkeypatch.setattr(workflow, "import_module", unexpected)
    options = dict(workdir="demo", session_id="same", message="继续此任务。")
    token = resume.active_resume.set({"site_guard": unexpected})
    try:
        decision = run(workflow.discover_workflow(**options))
        assert not decision.should_start
        assert workflow.resume_workflow_route(decision=decision, **options) is decision
        admission = run(workflow.prepare_workflow(
            agent=None, owner_kwargs={}, question_handler=unexpected, decision=decision, **options,
        ))
        assert admission.run is None
    finally:
        resume.active_resume.reset(token)
    assert workflow._routing_allowed()
