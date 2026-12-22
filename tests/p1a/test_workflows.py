"""C13/C15: actual APIs and stores, deterministic failure boundaries and a counting executor."""
from __future__ import annotations

import hashlib
import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tcode_agent.maintenance import inventory
from tcode_agent.runtime.workspace_registry import registry_workspace
from tcode_agent.server import workdirs, workflow_api as api, swarm_api
from tcode_agent.server.auth import desktop_local_user
from tcode_agent.server.desktop_launcher import DesktopGate
from tcode_agent.server.state import ServerState
from tcode_agent.session.store_sqlite import SessionSQLiteStore
from tcode_agent.swarm.observability import SwarmTraceStore
from tcode_agent.workflow import desktop_actions as actions, manager, private_templates
from tcode_agent.workflow.drafts import WorkflowDraftStore as Drafts
from tcode_agent.workflow.manager import WorkflowRunManager as Runs
from tcode_agent.workflow.registry import WorkflowTemplateRegistry as Registry

DEMO = {"template_key": "desktop-proof", "display_name": "Offline", "domain": "test",
        "stages": [{"stage_id": "check", "depends_on": [], "label": "verify", "owner": "build",
                    "call_type": "agent", "prompt": "workspace only", "allowed_tools": []}]}
WF = "/api/workflow/"
SWARM = "/api/swarm/sessions/sid/runs"
SCOPE = {"session_id": "sid", "workdir_name": "demo"}


def fingerprint(folder):
    return {str(path.relative_to(folder)): ((path.stat().st_size, path.stat().st_mtime_ns,
             hashlib.sha256(path.read_bytes()).hexdigest()) if path.is_file() else "directory")
            for path in folder.rglob("*") if not path.name.endswith(("-shm", "-wal"))}


def session(root, owner, workspace="demo", sid="sid"):
    kw = dict(tenant_id=owner.tenant_id, user_id=owner.user_id)
    path = workdirs.resolve_user_workdir_path(str(root), workspace, **kw)
    if not path.is_dir():
        workdirs.create_user_workdir(str(root), workspace, **kw)
    SessionSQLiteStore.upsert(dict(id=sid, workspace_id=workspace, workdir=str(path), metadata={"workspace_generation": 1}, **kw), str(root))
    return path


@pytest.fixture
def harness(desktop, monkeypatch):
    seen = {"dispatch": [], "journal": [], "scheduled": []}

    def count(run, *, workdir):
        assert Runs.get(run.run_id, workdir=workdir) is not None
        seen["scheduled"].append(run.run_id)
        if not actions.claim_dispatch(run, workdir):
            return False
        seen["dispatch"].append((run.run_id, run.version))
        return True

    def journal(run, workdir):
        assert Runs.get(run.run_id, workdir=workdir) is not None
        seen["journal"].append((run.run_id, run.version))

    monkeypatch.setattr(manager, "_append_research_workflow_snapshot", journal)
    monkeypatch.setattr(api, "_schedule_workflow_auto_continue_for_run", count)

    @contextmanager
    def start(name="instance"):
        with desktop(name) as (root, owner, control):
            monkeypatch.setattr(ServerState, "_workdir", str(root))
            path = workdirs.resolve_user_workdir_path(str(root), owner.workspace_id, tenant_id=owner.tenant_id,
                                                    user_id=owner.user_id)
            if not SessionSQLiteStore.db_path(str(root)).exists():
                path = session(root, owner)
            app = FastAPI()
            app.include_router(api.router)
            app.include_router(swarm_api.router)
            gate = DesktopGate(app, token=uuid4().hex, port=8181, local_user=desktop_local_user())
            with TestClient(gate, base_url=gate.origin, headers={
                "origin": gate.origin, "cookie": "tcode_desktop_gate=" + gate.token}) as client:
                yield path, client, seen, root, owner
    return start


def ok(response, code=200):
    assert response.status_code == code, (response.status_code, response.text[:450])
    return response.json()


def create(client, scope=SCOPE):
    row = ok(client.post(WF + "drafts", json={**scope, "goal": "verify", "template": DEMO}))["draft"]
    return WF + "drafts/" + row["draft_id"]


def action(revision=1, **extras):
    return dict(**SCOPE, operation_id=uuid4().hex, expected_revision=revision, **extras)


def get_draft(client, url):
    rows = ok(client.get(WF + "drafts", params=SCOPE))["drafts"]
    return next(row for row in rows if row["draft_id"] == url.split("/")[-1])


def finish(path, client, url, *, accepted=False):
    rid = get_draft(client, url)["source_run_id"]
    Runs.update_status(rid, status="completed", workdir=path)
    if accepted:
        Runs.set_delivery_acceptance(rid, acceptance="accepted", workdir=path)
    return get_draft(client, url)


def template_request(row, publish=False, key="stable", version=0, overwrite=False):
    fields = dict(template_key=key, display_name="Private", source_run_id=row["source_run_id"],
                  expected_run_version=row["source_run_version"])
    if publish:
        fields.update(overwrite=overwrite, saved_template_digest=row["saved_template_digest"],
                      expected_template_version=version)
    else:
        fields.update(description="keep original")
    return action(row["revision"], **fields)


def test_desktop_draft_autosave_reopen_history_restore_and_confirm(harness):
    with harness() as (path, client, seen, root, owner):
        url = create(client)
        session(root, owner, sid="second")
        draft = get_draft(client, url)
        plan = {**draft["template"], "display_name": "new definition"}
        data = {**SCOPE, "inputs": {"flag": "false"}, "expected_revision": 1, "json_text": json.dumps(plan)}
        assert ok(client.put(url + "/autosave", json=data))["draft"]["revision"] == 2
        pending = {**data, "expected_revision": 2, "json_text": "{"}
        ok(client.put(url + "/autosave", json=pending))
    with harness() as (path, client, seen, root, owner):
        before = fingerprint(path)
        head = get_draft(client, url)
        assert head["editor"]["json_text"] == "{" and head["editor"]["inputs"]["flag"] == "false"
        assert head["revision"] == 3 and head["definition"]["revision"] == 2
        assert "editor" not in ok(client.get(WF+"drafts", params={**SCOPE, "session_id": "second"}))["drafts"][0]
        versions = ok(client.get(url+"/versions", params=SCOPE))["versions"]
        assert [r["revision"] for r in versions] == [2, 1]
        assert ok(client.get(url+"/versions", params={**SCOPE, "revision": 1}))["version"]["template"] == draft["template"]
        ok(client.get(url+"/versions", params={**SCOPE, "workdir_name": "missing"}), 404)
        ok(client.post(url+"/confirm", json=action(3)), 400)
        ok(client.post(url+"/restore", json={**SCOPE, "expected_revision": 1, "revision": 1}), 409)
        ok(client.put(url+"/autosave", json=pending), 409)
        assert fingerprint(path) == before and not seen["dispatch"]
        restored = ok(client.post(url+"/restore", json={**SCOPE, "expected_revision": 3, "revision": 1}))["draft"]
        assert restored["revision"] == 4 and restored["template"] == draft["template"]
        assert "editor" not in restored and not seen["dispatch"]
        assert all(k not in restored for k in ("_history", "_editors", "decisions", "reservation"))
        ok(client.put(url+"/autosave", json={**SCOPE, "expected_revision": 4, "inputs": {"text": "not sent"}}))
        run = ok(client.post(url+"/confirm", json=action(5)))["run"]
        assert run["metadata"]["plan"]["revision"] == 4 and run["metadata"]["draft_revision"] == 5
        assert "text" not in run["input_payload"] and len(seen["dispatch"]) == 1
        locked = get_draft(client, url)
        assert not locked.get("editor")
        ok(client.post(url+"/restore", json={**SCOPE, "expected_revision": locked["revision"], "revision": 2}), 400)
        assert [v["revision"] for v in ok(client.get(url+"/versions", params=SCOPE))["versions"]] == [4, 2, 1]
        assert len(seen["dispatch"]) == 1


def test_draft_poll_during_session_journal_write(harness, monkeypatch):
    """A short journal write must not make a desktop refresh fail or drop the draft."""
    import asyncio
    from threading import Event

    from tcode_agent.session import preflight

    with harness() as (_, client, seen, root, _):
        url = create(client)
        rid = ok(client.post(url + "/confirm", json=action()))["run"]["run_id"]
        before, counts = fingerprint(root), json.dumps(seen)
        checked = Event()
        on_loop = []
        visible = preflight.visible

        def check(*args, **kwargs):
            checked.set()
            # Event-loop callers try the journal lock once and fail on contention.
            try:
                on_loop.append(asyncio.get_running_loop())
            except RuntimeError:
                pass
            return visible(*args, **kwargs)

        monkeypatch.setattr(preflight, "visible", check)
        with ThreadPoolExecutor(max_workers=1) as pool:
            for endpoint, params in [("runs", {"workdir_name": "demo"}), ("drafts", SCOPE),
                                     ("runs", SCOPE), ("drafts", {"workdir_name": "demo"})]:
                checked.clear()
                with preflight._LOCK:
                    pending = pool.submit(client.get, WF + endpoint, params=params)
                    assert checked.wait(3)
                item, = ok(pending.result(timeout=5))[endpoint]
                assert not on_loop, f"{endpoint} checked the journal on the event loop"
                assert item["run_id" if endpoint == "runs" else "source_run_id"] == rid
        assert fingerprint(root) == before and json.dumps(seen) == counts


def test_get_is_observation_only(harness):
    with harness() as (path, client, seen, root, owner):
        empty = fingerprint(root)
        for _ in range(2):
            for url in [WF+"drafts", WF+"runs", SWARM]:
                assert not ok(client.get(url, params=SCOPE))[url.split("/")[-1]]
            for url in [WF+"runs/no-run", SWARM+"/no-run"]:
                ok(client.get(url, params=SCOPE), 404)
        assert fingerprint(root) == empty
        url = create(client)
        draft = get_draft(client, url)
        assert draft["revision"] == 1
        rid = ok(client.post(url + "/confirm", json=action()))["run"]["run_id"]
        SwarmTraceStore.start(run_id="swarm", session_id="sid", workdir=str(path), topology="test",
                              bus_backend="local", agent_names=["m"], max_rounds=1)
        session(root, owner, sid="other")
        session(root, owner, "other", "elsewhere")
        before, counts = fingerprint(root), json.dumps(seen)
        for _ in range(2):
            for endpoint in [WF+"runs", WF+"runs/"+rid]:
                assert "queued" in str(ok(client.get(endpoint, params=SCOPE)))
                for bad in [{"sync": True}, {"auto_continue": True}, {"sync": True, "auto_continue": True}]:
                    error = ok(client.get(endpoint, params={**SCOPE, **bad}), 400)
                    assert error["detail"]["code"] == "invalid_request"
                ok(client.get(endpoint, params={**SCOPE, "workdir_name": "other"}), 404)
            assert get_draft(client, url)["status"] == "running"
            assert ok(client.get(SWARM))["runs"][0]["run_id"] == "swarm"
            assert ok(client.get(SWARM + "/swarm"))["session_id"] == "sid"
            ok(client.get(SWARM.replace("sid", "other") + "/swarm"), 404)
            ok(client.get(SWARM, params={"workspace_id": "other"}), 404)
            assert ok(client.get(WF+"templates", params=SCOPE))["count"] > 0
        assert fingerprint(root) == before and json.dumps(seen) == counts
        print("GET x2 empty + queued + swarm, sync/auto rejected x12; file/message/dispatch delta=0")
        bad = path / ".tcode/runtime/swarm_runs/bad.json"
        bad.write_text("{")
        before = fingerprint(root)
        ok(client.get(SWARM + "/bad"), 409)
        assert fingerprint(root) == before
        workdirs.set_workspace_state(str(root), owner, status="deleted")
        ok(client.get(SWARM), 404)
        ok(client.get(WF+"runs", params=SCOPE), 404)


@pytest.mark.parametrize("point", ["reservation", "run", "link", "dispatch", "response"])
@pytest.mark.parametrize("activity", ["confirm", "restart"])
def test_crash_restart_exactly_one_run(harness, monkeypatch, point, activity):
    with harness() as (path, client, seen, root, owner):
        url = create(client)
        original = None
        if activity == "restart":
            previous = ok(client.post(url+"/confirm", json=action()))["run"]["run_id"]
            row = finish(path, client, url)
            original = Runs._run_path(previous, path).read_bytes()
            body = action(row["revision"], previous_run_id=previous, input_payload={"check": "one"})
            for calls in seen.values():
                calls.clear()
        else:
            body = action(input_payload={"check": "one"})
        endpoint = url + "/" + activity
        op = body["operation_id"]
        with monkeypatch.context() as patch:
            if point in {"reservation", "link"}:
                replace = Drafts._write

                def crash(draft, directory):
                    replace(draft, directory)
                    if ("reservation" in draft) == (point == "reservation"):
                        raise OSError("simulated interruption")
                patch.setattr(Drafts, "_write", crash)
            elif point == "run":
                create_run = Runs.create_run_from_template

                def crash(**kwargs):
                    create_run(**kwargs)
                    raise OSError("interrupted")
                patch.setattr(Runs, "create_run_from_template", crash)
            elif point == "dispatch":
                claim = api._schedule_workflow_auto_continue_for_run

                def crash(*args, **kwargs):
                    claim(*args, **kwargs)
                    raise OSError("lost ack")
                patch.setattr(api, "_schedule_workflow_auto_continue_for_run", crash)
            ok(client.post(endpoint, json=body), 200 if point == "response" else 503)
        query = url+"/operations/"+op
        if point in {"reservation", "run"}:
            answer = ok(client.get(query, params=SCOPE), 202)
            assert answer["code"] == "outcome_unknown" and "run" not in answer
            assert len(Runs.list_runs(workdir=path)) == int(original is not None)
            ok(client.get(WF+"runs/"+answer["run_id"], params=SCOPE), 404)
            assert not any(seen.values())
            ok(client.delete(url, params={**SCOPE, "expected_revision": body["expected_revision"] + 1}), 409)
            ok(client.post(endpoint, json={**body, "operation_id": uuid4().hex}), 409)
    with harness() as (path, client, seen, root, owner):
        api.recover_desktop_workflows_on_startup(str(root))
        first = ok(client.post(endpoint, json=body))
        rid = first["run"]["run_id"]
        assert seen["dispatch"] == seen["journal"] == [(rid, 1)]
        assert ok(client.get(query, params=SCOPE))["decision"]["run_id"] == rid
        ok(client.post(endpoint, json={**body, "input_payload": {}}), 409)
        assert len(Runs.list_runs(workdir=path)) == 1 + int(original is not None)
        if original is not None:
            assert rid != previous and Runs._run_path(previous, path).read_bytes() == original
            assert ok(client.get(WF+"runs/"+previous, params=SCOPE))["run"]["status"] == "completed"
        print(activity, point, "-> 1 run", rid, "dispatch", len(seen["dispatch"]), "journal", len(seen["journal"]))


def test_retries_double_click_and_restart(harness):
    with harness() as (path, client, seen, _, _):
        url = create(client)
        operation = action()
        missing = ok(client.post(url+"/confirm", json=SCOPE), 422)
        assert missing["detail"][0]["loc"][-1] == "expected_revision"
        assert ok(client.post(url+"/confirm", json={**SCOPE, "expected_revision": 1}), 400)["detail"]["code"] == "invalid_request"
        assert not seen["dispatch"] and not Runs.list_runs(workdir=path)
        with ThreadPoolExecutor(2) as pool:
            responses = list(pool.map(lambda _: ok(client.post(url+"/confirm", json=operation)), range(2)))
        first = responses[0]["run"]["run_id"]
        assert len({row["run"]["run_id"] for row in responses}) == 1
        assert len(seen["dispatch"]) == 1
        ok(client.post(url+"/confirm", json=action()), 409)
        row = get_draft(client, url)
        ok(client.post(url+"/restart", json=action(row["revision"], previous_run_id=first)), 409)
        row = finish(path, client, url)
        second = action(row["revision"], previous_run_id=first)
        run = ok(client.post(url+"/restart", json=second))["run"]
        ok(client.post(url+"/restart", json=second))
        assert run["run_id"] != first and len(seen["dispatch"]) == 2
        assert ok(client.post(url+"/confirm", json=operation))["run"]["run_id"] == first
        with pytest.raises(ValueError):
            Runs.update_status(first, status="failed", workdir=path)
        assert Runs.get(first, workdir=path).status == "completed"
        assert len(Runs.list_runs(workdir=path)) == 2
        assert not inventory.workflows(path)[1]
        print("concurrent identical requests=2, confirmed=1, explicit restart=1, historic callback rejected")


@pytest.mark.parametrize("point", ["before-save", "after-save", "before-template", "after-template", "after-publish"])
def test_publish_after_interruption(harness, monkeypatch, tmp_path, point):
    install = tmp_path/"install"
    install.mkdir()
    monkeypatch.setattr(Registry, "template_root", lambda: install)
    with harness() as (path, client, seen, _, _):
        url = create(client)
        ok(client.post(url+"/confirm", json=action()))
        row = finish(path, client, url)
        body = template_request(row)
        with monkeypatch.context() as patch:
            if "save" in point:
                write = Drafts._write

                def interrupt(row, folder):
                    if point == "after-save":
                        write(row, folder)
                    raise OSError("break save")
                patch.setattr(Drafts, "_write", interrupt)
                ok(client.post(url+"/save-template-draft", json=body), 503)
                current = get_draft(client, url)
                assert bool(current.get("saved_template")) == (current["status"] == "saved")
        saved = ok(client.post(url+"/save-template-draft", json=body))["draft"]
        assert saved["saved_template_digest"]
        ok(client.post(url+"/save-template-draft", json=body))
        body = template_request(saved, True)
        with monkeypatch.context() as patch:
            if "template" in point:
                replace = private_templates.write_json

                def interrupt(target, value):
                    if point == "after-template":
                        replace(target, value)
                    raise OSError("break publication")
                patch.setattr(private_templates, "write_json", interrupt)
            if point == "after-publish":
                replace = Drafts._write

                def interrupt(row, folder):
                    replace(row, folder)
                    if row["status"] == "published":
                        raise OSError("lost publication response")
                patch.setattr(Drafts, "_write", interrupt)
            ok(client.post(url+"/publish", json=body), 503 if "save" not in point else 200)
        if "template" in point:
            assert bool(ok(client.get(WF+"templates", params=SCOPE))["count"]) == (point == "after-template")
            ok(client.get(url+"/operations/"+body["operation_id"], params=SCOPE), 202)
            ok(client.post(WF+"templates", json={**SCOPE, "operation_id": uuid4().hex,
                "expected_template_version": 0, "template": {**DEMO, "template_key": "stable"}}), 409)
        assert not list(install.iterdir())
    install = tmp_path/"fresh-install"
    install.mkdir()
    with harness() as (path, client, seen, root, owner):
        api.recover_desktop_workflows_on_startup(str(root))
        done = ok(client.post(url+"/publish", json=body))
        assert done["decision"]["template_version"] == 1 and done["workflow_maturity"] == "experimental"
        before = fingerprint(path)
        result = ok(client.get(WF+"templates/stable", params=SCOPE))["template"]
        assert result["source"] == "private" and result["metadata"]["routing"]["enabled"] is False
        assert ok(client.get(WF+"templates", params=SCOPE))["count"] == 1
        assert before == fingerprint(path)
        second = session(root, owner, "other", "elsewhere")
        with registry_workspace(second):
            assert not Registry.get("stable")
        with registry_workspace(path):
            assert Registry.get("stable").stages[0].metadata["prompt"] == "workspace only"
        assert len(seen["dispatch"]) == 1
        assert not list(install.iterdir())
        assert not inventory.workflows(path, {})[1]
        print(point, "-> publication v1, installation writes 0, additional dispatch 0")


def test_desktop_template_tombstones_and_contention(harness):
    with harness() as (path, client, seen, root, owner):
        directory = session(root, owner, "other", "second")
        other = dict(session_id="second", workdir_name="other")
        template = {**DEMO, "template_key": "personal"}
        bodies = [{**scope, "operation_id": uuid4().hex, "expected_template_version": 0,
                   "template": template} for scope in (SCOPE, other)]
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda p: ok(client.post(WF+"templates", json=p)), bodies))
        assert {r["decision"]["version"] for r in results} == {1}
        with ThreadPoolExecutor(2) as pool:
            responses = list(pool.map(lambda _: client.post(WF+"templates", json={**bodies[0],
                "operation_id": uuid4().hex, "expected_template_version": 1, "overwrite": True}), range(2)))
        assert sorted(r.status_code for r in responses) == [200, 409]
        delete = {**SCOPE, "operation_id": uuid4().hex, "expected_template_version": 2}
        assert ok(client.delete(WF+"templates/personal", params=delete))["decision"]["version"] == 3
        ok(client.get(WF+"templates/personal", params=SCOPE), 404)
        assert ok(client.get(WF+"templates/personal", params=other))["template"]["version"] == 1
        assert ok(client.post(WF+"templates", json=bodies[0]))["decision"]["version"] == 1
        ok(client.get(WF+"templates/personal", params=SCOPE), 404)
        ok(client.post(WF+"templates", json={**bodies[0], "operation_id": uuid4().hex}), 409)
        body = {**bodies[0], "operation_id": uuid4().hex, "expected_template_version": 3}
        assert ok(client.post(WF+"templates", json=body))["decision"]["version"] == 4
        assert not seen["dispatch"] and path != directory
        print("isolated concurrent v1+v1, CAS winner v2, delete v3, stale resurrection denied, explicit recreate v4")


def test_same_operation_number_in_other_draft_cannot_shadow_an_existing_decision(harness):
    with harness() as (path, client, seen, _, _):
        first, second = [create(client) for _ in range(2)]
        shared = action()
        token = uuid4().hex
        saved = []
        for url in (first, second):
            ok(client.post(url + "/confirm", json=shared))
            body = template_request(finish(path, client, url))
            saved.append(ok(client.post(url + "/save-template-draft", json=body))["draft"])

        def publish(index, version):
            body = template_request(saved[index], True, version=version, overwrite=bool(version))
            body["operation_id"] = token
            return client.post([first, second][index] + "/publish", json=body)
        with ThreadPoolExecutor(2) as pool:
            attempts = list(pool.map(lambda i: publish(i, 0), range(2)))
        statuses = [result.status_code for result in attempts]
        assert sorted(statuses) == [200, 409]
        winner, other = statuses.index(200), statuses.index(409)
        assert ok(publish(other, 1))["decision"]["template_version"] == 2
        # The old decision remains readable but may never re-publish v1.
        prior = ok(publish(winner, 0))
        assert prior["decision"]["template_version"] == 1 and "template" not in prior
        assert ok(client.get(WF+"templates/stable", params=SCOPE))["template"]["version"] == 2
        assert len(seen["dispatch"]) == 2
        assert not inventory.workflows(path, {})[1]
        print("two independent draft keys, same operation IDs: one v1, explicit v2, v1 replay writes 0")


def test_edit_and_required_inputs_before_reserving(harness):
    with harness() as (path, client, seen, root, owner):
        url = create(client)
        form = {**SCOPE, "expected_revision": 1, "name": "validated",
                "template": {**DEMO, "input_contract": {
                    "required": ["count"], "properties": {"count": {"type": "integer"}}}}}
        updated = ok(client.put(url, json=form))["draft"]
        assert updated["revision"] == 2
        ok(client.put(url, json=form), 409)
        ok(client.post(url + "/confirm", json=action(1)), 409)
        before = fingerprint(path)
        for supplied in ({}, {"count": "bad"}):
            refused = ok(client.post(url + "/confirm", json=action(2, input_payload=supplied)), 400)
            assert refused["detail"]["error"] == "workflow_draft_inputs_invalid"
        assert not seen["dispatch"] and not Runs.list_runs(workdir=path)
        assert fingerprint(path) == before
        op = action(2, input_payload={"count": 3})
        first = ok(client.post(url + "/confirm", json=op))["run"]
        assert first["input_payload"]["count"] == 3 and first["metadata"]["plan"]["inputs_validated"]
        assert ok(client.post(url + "/confirm", json=op))["run"]["run_id"] == first["run_id"]
        assert len(seen["dispatch"]) == 1
        print("revision 1 stale, missing and mistyped inputs: reservations=0, runs=0. Valid v2 dispatch=1")


@pytest.mark.parametrize("resolution", ["abandon", "revoke"])
def test_unfinished_action_requires_live_authority(harness, monkeypatch, resolution):
    with harness() as (path, client, seen, root, owner):
        url = create(client)
        op = action()
        query = url + "/operations/" + op["operation_id"]
        with monkeypatch.context() as patch:
            def offline(**_):
                raise OSError("reserved only")
            patch.setattr(Runs, "create_run_from_template", offline)
            ok(client.post(url + "/confirm", json=op), 503)
        assert ok(client.get(query, params=SCOPE), 202)["code"] == "outcome_unknown"
        if resolution == "abandon":
            assert ok(client.post(query + "/abandon", params=SCOPE))["decision"]["status"] == "abandoned"
            assert ok(client.post(url + "/confirm", json=op))["decision"]["status"] == "abandoned"
        else:
            workdirs.set_workspace_state(str(root), owner, status="deleted")
            ok(client.post(query + "/continue", params=SCOPE), 404)
            ok(client.post(url + "/confirm", json=op), 404)
        before = fingerprint(path)
        api.recover_desktop_workflows_on_startup(str(root))
        assert before == fingerprint(path) and not any(seen.values())
        print("reserved then", resolution, "retry + recovery, dispatch/journal/write=0")


def test_distinct_actions_same_revision_and_terminal_get(harness):
    with harness() as (path, client, seen, root, owner):
        url = create(client)
        with ThreadPoolExecutor(2) as pool:
            responses = list(pool.map(lambda body: client.post(url + "/confirm", json=body),
                                      [action(), action()]))
        assert sorted(r.status_code for r in responses) == [200, 409]
        assert len(Runs.list_runs(workdir=path)) == len(seen["dispatch"]) == 1
        row = finish(path, client, url)
        rid = row["source_run_id"]
        before, counts = fingerprint(root), json.dumps(seen)
        for _ in range(2):
            assert get_draft(client, url) == row
            assert ok(client.get(WF+"runs/"+rid, params=SCOPE))["run"]["status"] == "completed"
            assert rid in str(ok(client.get(WF+"runs", params=SCOPE)))
        assert before == fingerprint(root) and counts == json.dumps(seen)
        print("distinct IDs same revision: 200/409, one run. Terminal GET x2 writes=0, scheduling=0")
