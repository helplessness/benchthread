"""C13. Positive results on the original desktop routes, with the watcher stopped."""

from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient

from tcode_agent.runtime.shared_tracker import SharedTracker
from tcode_agent.server import symphony_api, workdirs
from tcode_agent.server.auth import desktop_local_user
from tcode_agent.server.desktop_launcher import DesktopGate
from tcode_agent.server.state import ServerState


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
