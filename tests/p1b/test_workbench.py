"""Named site and native-account endpoints share private sessions and admission."""
import asyncio
from uuid import uuid4

import pytest

from test_devices import Device
from test_site_workflows import signed
from test_surface import start
from tcode_agent.server import site_turns
from tcode_agent.server.workbench import ROOT
from tcode_agent.session.manager import SessionManager


def desktop(site, web):
    d = Device(site, web)
    approval = web.call("devices/approve", request_id=d.request, tenant_id=web.tid, allow=True,
                        workspace_access=True)
    d.material = dict(approval["fields"], redirect_uri=d.redirect, verifier=d.verifier)
    return d.adopt(d.exchange())


def do(d, expected=200, **args):
    response = d.client.request("POST" if args else "GET", ROOT, json=args or None, headers=d.auth)
    assert response.status_code == expected, response.text[:300]
    if expected == 200:
        assert response.json()["device_id"] == d.device
        return response.json()["result"] if args else response.json()["projects"]


def test_new_grant_only_and_same_name_account_boundary(lab):
    a = lab.owner()
    old = Device(lab, a).connect()
    do(old, 403)
    one = desktop(lab, a)
    start(lab, a)
    project, = [p for p in do(one) if p["workspace_id"] == "demo"]
    session, = project["sessions"]
    selection = dict(workspace_id="demo", generation=project["generation"], session_id=session["session_id"])
    assert do(one, action="read", **selection)["draft"]["revision"] == 0
    do(one, 409, action="read", **{**selection, "generation": 99})
    do(one, 422, action="read", workdir="/tmp", **selection)
    a.create("person@example.test")
    other = lab.web("person@example.test")
    two = desktop(lab, other)
    start(lab, other)
    do(two, 404, action="read", **selection)
    assert selection["session_id"] not in str(do(two))
    a.call("devices/" + one.device, "DELETE")
    do(one, 401)
    assert do(two)


def test_native_creation_draft_cas_receipt_and_web_readback(lab):
    web = lab.owner()
    d = desktop(lab, web)
    project = do(d, action="project", name="同名研究")
    row, = [p for p in do(d) if p["workspace_id"] == project["workspace_id"]]
    assert row["name"] == "同名研究"
    create = dict(action="create", generation=row["generation"], operation_id=uuid4().hex, **project)
    sid = do(d, **create)["session_id"]
    assert do(d, **create)["session_id"] == sid
    sel = dict(session_id=sid, generation=row["generation"], **project)
    first = do(d, **sel, action="read")
    assert not first["messages"]
    assert web.get("sessions/" + sid)["metadata"]["chat_version"] == first["chat_version"]
    draft = dict(action="save", draft_id=first["draft"]["draft_id"], **sel, revision=0,
                 text="never forwarded", operation_id=uuid4().hex)
    saved = do(d, **draft)
    assert saved["revision"] == 1 and do(d, **draft) == saved
    do(d, 409, **{**draft, "text": "other"})
    do(d, 409, **{**draft, "operation_id": uuid4().hex})
    assert do(d, action="decision", operation_id=draft["operation_id"], **sel)["status"] == "saved"
    assert web.call("v1/workbench", action="read", **sel)["result"]["draft"]["text"] == draft["text"]
    web.call("v1/workbench", **{**draft, "action": "clear", "revision": 1, "text": "",
                                 "operation_id": uuid4().hex})
    assert not do(d, **sel, action="read")["draft"]["text"]
    assert not web.get("sessions/" + sid)["messages"]


def test_only_matching_committed_user_row_clears_text(lab):
    web = lab.owner()
    _, sid = start(lab, web)
    d = desktop(lab, web)
    sel = dict(workspace_id="demo", generation=1, session_id=sid)
    view = do(d, action="read", **sel)
    do(d, action="save", draft_id=view["draft"]["draft_id"], revision=0, text="exact", operation_id="op", **sel)
    frame = dict(message="exact", request_id="one", session_id=sid, chat_version=view["chat_version"],
                 saved_draft_revision=1)
    with signed(web):
        session = asyncio.run(SessionManager.get(sid))
        with pytest.raises(site_turns.Conflict, match="会话"):
            site_turns.prepare(session, dict(frame, message="different"))
        operation = site_turns.prepare(session, frame)
        asyncio.run(operation.admit(session, "user-1", "exact",
                                    dict(tenant_id=web.tid, user_id=web.uid, workspace_id="demo")))
    assert do(d, action="receipt", operation_id="one", **sel)["status"] == "accepted"
    refreshed = do(d, action="read", **sel)
    assert refreshed["latest"]["user_message_id"] == "user-1"
    assert refreshed["draft"]["revision"] == 2 and not refreshed["draft"]["text"]
    assert refreshed["messages"][0]["text"] == "exact"
    assert web.get("sessions/" + sid)["messages"][0]["content"] == "exact"

def test_two_libraries_recheck_identity_and_generation(lab):
    from test_assets import seed
    a = lab.owner()
    a.create("b@example.test")
    b = lab.web("b@example.test")
    devices = []
    for web, label in ((a, "ocean"), (b, "mountain")):
        device = desktop(lab, web)
        start(lab, web)
        project, = [p for p in do(device) if p["workspace_id"] == "demo"]
        selected = dict(workspace_id="demo", generation=project["generation"],
                        session_id=project["sessions"][0]["session_id"])
        from tcode_agent.server import workdirs
        with signed(web):
            path = workdirs.verified_site_path(web.tid, web.uid, "demo")
            assert not any(do(device, action="library", **selected).values())
            assert not (path / ".tcode/evidence/evidence.sqlite3").exists()
            seed(lab.root, path, label)
        devices.append((device, selected, label))
    for device, selected, label in devices:
        items = do(device, action="library", **selected)
        assert items == dict(pages=[label], decisions=["same"], subjects=[], evidence=["note"])
        do(device, 409, action="library", **{**selected, "generation": 233})
    d, fields, _ = devices[0]
    a.call("devices/" + d.device, "DELETE")
    do(d, 401, action="library", **fields)
