"""C13. Positive results on the original desktop routes, with the watcher stopped."""

import asyncio
import hashlib
import json
import sqlite3
from threading import Lock
from contextlib import closing
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tcode_agent.runtime.async_completion import ASYNC_COMPLETION_EVENTS_KEY
from tcode_agent.runtime.shared_tracker import SharedTracker
from tcode_agent.runtime.task_runtime import TaskRuntimeStore
from tcode_agent.server import job_runtime_api, sessions_api, symphony_api, workdirs
from tcode_agent.server.auth import desktop_local_user
from tcode_agent.server.desktop_launcher import DesktopGate
from tcode_agent.server.state import ServerState
from tcode_agent.session.manager import SessionManager
from tcode_agent.session.store_sqlite import SessionSQLiteStore


@pytest.mark.parametrize("busy_phase", ["owner", "projection"])
def test_station_job_read_waits_for_short_state_lock_without_blocking_loop(tmp_path, monkeypatch, busy_phase):
    from tcode_agent.file_lock import state_thread_lock
    from tcode_agent.runtime.jobs import JobAccessError, JobOwner
    from tcode_agent.server.compute.sessions import SessionJobs

    owner = JobOwner("org", "member", "demo")
    provider = SessionJobs(str(tmp_path), "chat", None, None)
    record = dict(session_id="chat", runtime_id="runtime", runtime_kind="mcp_job",
                  metadata={**owner.to_dict(), "site_execution": "external"})
    monkeypatch.setattr(provider, "_resolve_record", lambda job: record)
    checked = []

    async def run():
        loop = asyncio.get_running_loop()

        def station(item, subject, *, detail=False):
            phase = "projection" if detail else "owner"
            checked.append(phase)
            assert item is record and subject == owner
            if phase == busy_phase:
                # A concurrent state reader can release only after the loop yields.
                gate = Lock()
                gate.acquire()
                loop.call_soon_threadsafe(gate.release)
                with state_thread_lock(gate):
                    pass
            return dict(allowed_actions=[], execution_state="succeeded", attempt=1, revision=3,
                        stop_origin="", timeline=[])

        monkeypatch.setattr(provider, "_station", station)
        view = await provider.read("external", owner)
        assert view.status == "completed" and view.owner == owner and view.revision == 3
        with pytest.raises(JobAccessError):
            await provider.read("external", JobOwner("org", "other", "demo"))
        assert checked == ["owner", "projection"]

    asyncio.run(run())


def records(workspace):
    tables = (
        "tracker_tasks",
        "tracker_task_events",
        "task_runtime_records",
        "task_runtime_imports",
        "task_runtime_events",
    )
    filename = SharedTracker.db_path(str(workspace))
    with closing(sqlite3.connect(filename.as_uri() + "?mode=ro", uri=True)) as db:
        return {
            table: hashlib.sha256(repr(db.execute("SELECT * FROM " + table).fetchall()).encode()).hexdigest()
            for table in tables
        }


def test_all_projects_keep_same_id_separate_and_remove_only_original_generation(desktop, monkeypatch):
    with desktop() as (root, actor, _):
        monkeypatch.setattr(ServerState, "_workdir", str(root))
        scope = dict(tenant_id=actor.tenant_id, user_id=actor.user_id)
        workdirs.create_user_workdir(str(root), "second", **scope)
        directories = {}
        for name in ("demo", "second"):
            path = workdirs.resolve_user_workdir_path(str(root), name, **scope)
            directories[name] = str(path)
            link = dict(**scope, workdir=str(path), workspace_id=name, session_id="sid-" + name)
            SharedTracker.upsert_issue(
                dict(id="same", identifier="AB-1", state="Done", status="completed", title="result-" + name,
                     workspace=link, submit_input={"workspace": link}), workdir=str(path))
        foreign = dict(**scope, workdir=str(root), workspace_id="second") | {"user_id": "unrelated"}
        SharedTracker.upsert_issue(
            dict(id="foreign", identifier="ZZ-9", state="Done", status="completed", title="private",
                 workspace=foreign, submit_input={"workspace": foreign}), workdir=str(root))
        app = FastAPI()
        app.include_router(symphony_api.router)
        gate = DesktopGate(app, token=uuid4().hex, port=8181, local_user=desktop_local_user())
        listing = "/api/symphony/local-issues?account=true"
        action = "/api/symphony/local-issue?workspace_id=second&workspace_generation="
        with TestClient(gate, base_url=gate.origin, headers={
            "origin": gate.origin, "cookie": "tcode_desktop_gate=" + gate.token,
        }) as client:
            a = client.get(listing + "&limit=1").json()
            assert a["total"] == 2 and a["next"] == 1
            b = client.get(listing + "&limit=1&after=1").json()
            assert b["next"] is None
            assert {i["title"] for i in a["issues"] + b["issues"]} == {"result-demo", "result-second"}
            [match] = client.get(listing + "&q=result-second").json()["issues"]
            assert match["workspace"]["workspace_generation"] == 1
            key = dict(id="same",identifier="AB-1")
            assert client.request("DELETE", action+"2", json=key).status_code == 409
            assert client.patch(action+"2", json={**key,"state":"Cancelled"}).status_code == 409
            assert client.get(listing).json()["total"] == 2
            response = client.request("DELETE", action+"1", json=key)
            assert response.status_code == 200 and response.json()["status"] == "deleted", response.text[:160]
            assert client.request("DELETE", action+"1", json=key).json()["status"] == "already_deleted"
            assert [i["title"] for i in client.get(listing).json()["issues"]] == ["result-demo"]


def test_job_protocol_location_uses_frozen_target_without_disclosing_url():
    from tcode_agent.server.job_protocol import JobProtocol
    row = dict(job_id="A", process_id="B", status="running", submitted_at="now")
    for url, location in [("http://127.0.0.1:8888", "local"), ("http://[::1]:8888", "local"),
                          ("https://lab.test/private/path", "external")]:
        receipt = JobProtocol.receipt(dict(row, target={"url": url}))
        assert receipt == {**row, "execution_location": location}


def test_desktop_unread_matches_visible_workspaces_with_and_without_loaded_sessions(desktop, monkeypatch):
    from tcode_agent.runtime.async_completion import list_completion_events, mark_completion_read

    with desktop() as (root, actor, _):
        monkeypatch.setattr(ServerState, "_workdir", str(root))
        monkeypatch.setattr(SessionManager, "_loaded", False)
        monkeypatch.setattr(SessionManager, "_sessions", {})
        owner = dict(tenant_id=actor.tenant_id, user_id=actor.user_id)
        workdirs.create_user_workdir(str(root), "second", **owner)
        for folder in ("demo", "second"):
            path = workdirs.resolve_user_workdir_path(str(root), folder, **owner)
            notice = dict(id=folder, session_id=folder, identifier=folder)
            SessionSQLiteStore.upsert(dict(
                id=folder, **owner, workdir=str(path), workspace_id=folder,
                metadata={"workspace_generation": 1, ASYNC_COMPLETION_EVENTS_KEY: [notice]},
            ), str(root))

        def unread():
            return {e["id"] for e in asyncio.run(list_completion_events(unread_only=True, **owner))}

        assert unread() == {"demo", "second"}
        workdirs.set_workspace_state(str(root), actor, "deleted")
        assert unread() == {"second"}
        workdirs.set_workspace_state(str(root), actor, "active")
        assert asyncio.run(SessionManager.get("demo", **owner))
        assert unread() == {"demo", "second"}
        workdirs.set_workspace_state(str(root), actor, "deleted")
        assert unread() == {"second"}
        app = FastAPI()
        app.include_router(sessions_api.router)
        gate = DesktopGate(app, token=uuid4().hex, port=8181, local_user=desktop_local_user())
        with TestClient(
            gate, base_url=gate.origin,
            headers={"origin": gate.origin, "cookie": "tcode_desktop_gate=" + gate.token},
        ) as client:
            assert client.post("/api/sessions/demo/async-completions/read").status_code == 404
            assert client.post("/api/sessions/demo/async-completions/demo/continued").status_code == 404
            assert client.post("/api/sessions/second/async-completions/second/continued").status_code == 409
        assert asyncio.run(mark_completion_read(**owner)) == 1
        workdirs.set_workspace_state(str(root), actor, "active")
        assert unread() == {"demo"}
        for status in ("purging", "purged", "active"):
            workdirs.set_workspace_state(str(root), actor, status)
            assert not unread()


def test_list_done_without_advancing_running_job(desktop, monkeypatch):
    with desktop() as (root, actor, _):
        monkeypatch.setattr(ServerState, "_workdir", str(root))
        monkeypatch.setattr(SessionManager, "_loaded", False)
        monkeypatch.setattr(SessionManager, "_sessions", {})
        scope = dict(tenant_id=actor.tenant_id, user_id=actor.user_id)
        path = workdirs.resolve_user_workdir_path(str(root), "demo", **scope)
        scope.update(workspace_id="demo")
        notice = dict(read_at="", id="n1", session_id="sid", status="completed", identifier="P4-1")
        SessionSQLiteStore.upsert(
            dict(
                id="sid",
                **scope,
                workdir=str(path),
                title="P4-search",
                metadata={"workspace_generation": 1, ASYNC_COMPLETION_EVENTS_KEY: [notice]},
            ),
            str(root),
        )
        link = dict(**scope, workdir=str(path), session_id="sid")
        SharedTracker.upsert_issue(
            dict(
                id="issue-1",
                identifier="P4-1",
                state="Done",
                status="completed",
                session_id="sid",
                title="P4-search",
                description="submit_job.input: " + json.dumps({"workdir": str(path)}),
                workspace=link,
                submit_input={"workspace": link},
            ),
            workdir=str(path),
        )
        TaskRuntimeStore.record_event(
            runtime_id="mcp_job:P4-1",
            runtime_kind="mcp_job",
            status="running",
            session_id="sid",
            external_id="P4-1",
            tracker_task_id="issue-1",
            metadata=scope,
            workdir=str(path),
        )
        app = FastAPI()
        for api in (symphony_api, sessions_api, job_runtime_api):
            app.include_router(api.router)
        gate = DesktopGate(app, token=uuid4().hex, port=8181, local_user=desktop_local_user())
        with TestClient(
            gate,
            base_url=gate.origin,
            headers={"origin": gate.origin, "cookie": "tcode_desktop_gate=" + gate.token},
        ) as client:
            # A contradictory process exit would trigger legacy reconciliation from a list GET.
            (path / "job.exitcode").write_text("17")
            before = records(path)
            for _ in range(3):
                listing = client.get("/api/symphony/local-issues?workspace_id=demo")
                assert listing.status_code == 200 and listing.json()["count"] == 1, listing.text[:250]
                assert listing.json()["issues"][0]["state"] == "Done"
                assert (
                    client.get("/api/symphony/local-issues?q=P4-search&workspace_id=demo").json()["count"] == 1
                )
                assert client.get("/api/async-completions?session_id=sid").json()["events"] == [notice]
                query = "?session_id=sid&workspace_id=demo"
                url = "/api/runtime/jobs/P4-1"
                assert client.get(url + query).json()["job"]["status"] == "running"
                assert client.get(url + "/events" + query).json()["next_cursor"] == 1
                assert records(path) == before
            print("P4_LOCAL_GET", json.dumps(dict(before=before, after=records(path), repeats=3)))
        from tcode_agent.server import _shared

        processed = _shared._load_symphony_memory_issue_store(str(path), reconcile=True)
        assert processed["issues"][0]["state"] == "Failed"
        assert records(path) != before
        print("P4_WATCHER", json.dumps(dict(reads_changed=False, authorized_process_exit=17, state="Failed")))
