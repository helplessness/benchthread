"""C13/C15: actual APIs and stores, deterministic failure boundaries and a counting executor."""
from __future__ import annotations

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tcode_agent.maintenance import inventory
from tcode_agent.server import workdirs, workflow_api as api, swarm_api
from tcode_agent.server.auth import desktop_local_user
from tcode_agent.server.desktop_launcher import DesktopGate
from tcode_agent.server.state import ServerState
from tcode_agent.session.store_sqlite import SessionSQLiteStore
from tcode_agent.workflow import desktop_actions as actions, manager
from tcode_agent.workflow.manager import WorkflowRunManager as Runs

DEMO = {"template_key": "desktop-proof", "display_name": "Offline", "domain": "test",
        "stages": [{"stage_id": "check", "depends_on": [], "label": "verify", "owner": "build",
                    "call_type": "agent", "prompt": "workspace only", "allowed_tools": []}]}
WF = "/api/workflow/"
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
