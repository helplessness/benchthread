"""Named site and native-account endpoints share private sessions and admission."""
import asyncio
from uuid import uuid4

import pytest

from test_devices import Device
from test_workspace_page import signed_in, context, page
from test_site_workflows import signed
from test_surface import start
from tcode_agent.server import site_turns
from tcode_agent.server.workbench import ROOT
from tcode_agent.session.manager import SessionManager


def desktop(site, web):
    d = signed_in(site, web)
    d.headers = context(d, page(d))
    return d


def do(d, expected=200, **args):
    tree = not args or args.get("action") in ("project", "create", "review_project", "change_project", "organize")
    response = d.client.request("POST" if args else "GET", ROOT, json=args or None,
                                headers=d.auth if tree else d.headers)
    assert response.status_code == expected, response.text[:300]
    if expected == 200:
        if tree:
            assert response.json()["device_id"] == d.device
        return response.json()["result"] if args else response.json()["projects"]


def detail(d, sid):
    r = d.client.get("/api/sessions/" + sid, headers=d.headers)
    assert r.status_code == 200, r.text[:120]
    return r.json()


def test_session_list_shows_a_receipt_but_does_not_override_a_failed_check(monkeypatch):
    from types import SimpleNamespace
    from tcode_agent.server import site_history
    from tcode_agent.types import ToolCall, ToolState

    monkeypatch.setattr(site_history, "configured", lambda: True)
    validation = {"validator": "terminal_fallback", "verification_status": "UNVERIFIED"}
    turn = dict(user_message_id="question", assistant_message_id="action",
                extra=dict(outcome_status="blocked", outcome_validation=validation))
    call = ToolCall("mcp_job-protocol-mcp_submit_job", "tool", {}, state=ToolState.COMPLETED,
                    metadata=dict(accepted_async=True, execution_id="exec-" + "f" * 32))
    message = SimpleNamespace(role="assistant", tool_calls=[call], id="action", parent_id="question")
    session = SimpleNamespace(metadata={"last_turn": turn}, messages=[message])
    assert site_history.list_outcome(session) == "submitted"
    assert turn["extra"]["outcome_status"] == "blocked"
    assert site_history.list_outcome(session, "failed") == "failed"
    validation["needs_user_confirmation"] = True
    assert site_history.list_outcome(session) == "blocked"
    turn["extra"]["outcome_validation"] = ["invalid"]
    assert site_history.list_outcome(session) == "blocked"
    turn["extra"]["outcome_validation"] = validation
    validation.clear()
    validation.update(validator="terminal_fallback")
    message.parent_id = "other"
    assert site_history.list_outcome(session) == "blocked"


def test_new_grant_only_and_same_name_account_boundary(lab):
    a = lab.owner()
    old = Device(lab, a).connect()
    do(old, 403)
    one = desktop(lab, a)
    start(lab, a)
    project, = [p for p in do(one) if p["workspace_id"] == "demo"]
    session, = project["sessions"]
    selection = dict(workspace_id="demo", generation=project["generation"], session_id=session["session_id"])
    assert do(one, action="draft", **selection)["revision"] == 0
    for action in ("read", "tools", "send", "submit", "guide", "stop", "library", "receipt"):
        do(one, 422, action=action, **selection)
    assert one.client.post(ROOT, json={"action": "draft", **selection}, headers=one.auth).status_code == 403
    do(one, 409, action="draft", **{**selection, "generation": 99})
    do(one, 422, action="draft", workdir="/tmp", **selection)
    a.create("person@example.test")
    other = lab.web("person@example.test")
    two = desktop(lab, other)
    start(lab, other)
    do(two, 404, action="draft", **selection)
    assert selection["session_id"] not in str(do(two))
    a.call("devices/" + one.device, "DELETE")
    do(one, 401)
    assert do(two)


def test_site_board_workspace_reads_use_current_wal_without_opening_writers(tmp_path, monkeypatch):
    from contextlib import closing
    from tcode_agent.server import workdirs

    monkeypatch.setenv("TCODE_SITE_ORIGIN", "https://test.example")
    monkeypatch.delenv("TCODE_DESKTOP_MANAGED", raising=False)
    monkeypatch.delenv("TCODE_WORKSPACE_STATE_DB", raising=False)
    root = str(tmp_path)
    ctx = workdirs.WorkspaceContext("lab", "a", "test")
    assert workdirs.workspace_state(root, ctx) is None
    saved = workdirs.set_workspace_state(root, ctx, "active")
    with closing(workdirs._workspace_state_connection(root)) as writer:
        writer.execute("UPDATE workspace_states SET status='deleted', generation=generation+1")
        writer.commit()
        opened = []
        connect = workdirs.sqlite_connect

        def record(path, **kwargs):
            opened.append((str(path), kwargs.get("uri")))
            return connect(path, **kwargs)

        monkeypatch.setattr(workdirs, "sqlite_connect", record)
        assert workdirs.workspace_is_hidden(root, ctx)
        assert workdirs.workspace_generation(root, ctx) == saved["generation"] + 1
        assert workdirs.list_workspace_states(root, tenant_id="lab", user_id="a", statuses={"active"}) == []
        assert len(opened) == 3 and all(uri and path.endswith("?mode=ro") for path, uri in opened)


@pytest.mark.parametrize("station", [False, True])
def test_folder_v1_migration_preserves_identity_and_drops_preferences_on_generation_change(tmp_path, monkeypatch, station):
    from types import SimpleNamespace
    from contextlib import closing
    from tcode_agent.server import workdirs

    root = str(tmp_path)
    monkeypatch.delenv("TCODE_WORKSPACE_STATE_DB", raising=False)
    monkeypatch.delenv("TCODE_DESKTOP_MANAGED", raising=False)
    monkeypatch.setenv("TCODE_SITE_ORIGIN", "https://test.example" if station else "")
    ctx = workdirs.WorkspaceContext(tenant_id="lab", user_id="a", workspace_id="demo")
    before = workdirs.set_workspace_state(root, ctx, "active", display_name="原项目")
    with closing(workdirs._workspace_state_connection(root)) as db, db:
        for col in ("list_alias", "list_pinned", "list_rank"):
            db.execute("ALTER TABLE workspace_states DROP COLUMN " + col)
        db.execute("UPDATE tcode_schema_versions SET version=1 WHERE component='workspace_lifecycle'")
    assert workdirs.workspace_state(root, ctx) == before
    ref = SimpleNamespace(generation=1, workspace_id="demo")
    for operation in ("rename", "pin", "order"):
        workdirs.organize_folders(root, ctx, [ref], operation, "显示名" if operation == "rename" else None)
    state = workdirs.set_workspace_state(root, ctx, "deleted")
    assert workdirs.folder_view(state) == {"alias": "显示名", "rank": 0, "pinned": True}
    restored = workdirs.set_workspace_state(root, ctx, "active")
    assert workdirs.folder_view(restored) == workdirs.folder_view(state)
    workdirs.set_workspace_state(root, ctx, "purging")
    workdirs.set_workspace_state(root, ctx, "purged")
    current = workdirs.set_workspace_state(root, ctx, "active")
    assert current["generation"] == 2 and workdirs.folder_view(current) == workdirs.folder_view(before)
    with pytest.raises(workdirs.WorkspaceStateConflict):
        workdirs.organize_folders(root, ctx, [SimpleNamespace(generation=2, workspace_id="demo"), ref], "order", None)
    assert workdirs.workspace_state(root, ctx) == current


def test_folder_preferences_follow_user_and_generation_on_web_and_desktop(lab):
    web = lab.owner()
    web.create("member@example.test")
    other = lab.web("member@example.test")
    d = desktop(lab, web)
    root, first = start(lab, web)
    start(lab, other)
    first_ref = dict(workspace_id="demo", generation=1)
    second = dict(**do(d, action="project", name="later"), generation=1)
    change = dict(action="organize", projects=[first_ref])
    old = do(d, action="review_project", operation="clear", **first_ref)
    etag = '"' + web.get("workdirs/demo/session-deletion")["confirmation_token"] + '"'
    assert do(d, **change, operation="rename", label="文件夹 A") == {"status": "saved"}
    do(d, 409, action="change_project", operation="clear", confirmation_token=old["confirmation_token"], **first_ref)
    assert web.client.delete("/api/workdirs/demo", headers={**web.headers, "If-Match": etag}).status_code == 409
    assert first in str(do(d)) and root.is_dir()
    before = web.get("workdirs")["workdirs"]
    assert next(w for w in before if w["name"] == "demo")["folder"]["alias"] == "文件夹 A"
    assert "文件夹 A" not in str(other.get("workdirs"))
    web.call("v1/workbench", **change, operation="pin")
    do(d, action="organize", operation="order", projects=[second, first_ref])
    state = {x["workspace_id"]: x["folder"] for x in do(d)}
    assert state["demo"] == {"alias": "文件夹 A", "pinned": True, "rank": 1}
    assert state["later"]["rank"] == 0
    for invalid in (dict(operation="pin", label=""), dict(operation="rename", label="bad\nname"),
                    dict(operation="order", projects=[first_ref, first_ref]), dict(operation="delete"),
                    dict(operation="pin", path="other"), dict(operation="unpin", projects=[first_ref, second])):
        do(d, 422, **{**change, **invalid})
    do(d, 409, operation="order", action="organize", projects=[first_ref, {**second, "generation": 2}])
    assert state == {x["workspace_id"]: x["folder"] for x in do(d)}
    do(Device(lab, web).connect(), 403, **change, operation="unpin")
    do(d, **change, operation="unpin")
    assert not next(w for w in web.get("workdirs")["workdirs"] if w["name"] == "demo")["folder"]["pinned"]


def test_tree_clear_trash_and_restore_are_distinct_scoped_operations(lab):
    owner = lab.owner()
    owner.create("member@example.test")
    other = lab.web("member@example.test")
    d, second = desktop(lab, owner), desktop(lab, other)
    root, first = start(lab, owner)
    _, foreign = start(lab, other)
    note = root / "notes.txt"
    note.write_text("unchanged")
    project = dict(workspace_id="demo", generation=1)

    def review(operation, count):
        result = do(d, **project, action="review_project", operation=operation)
        assert (result["total"], result["nested"], result["archived"]) == (count, 0, 0)
        return dict(**project, action="change_project", operation=operation,
                    confirmation_token=result["confirmation_token"])

    def deleted(device):
        return device.client.get(ROOT, headers=device.auth).json()["deleted"]

    clear = review("clear", 1)
    do(d, 409, **{**clear, "operation": "trash"})
    do(second, 409, **clear)
    do(d, 409, **{**clear, "generation": 2})
    do(d, 422, **{**clear, "operation": "purge"})
    do(Device(lab, owner).connect(), 403, **clear)
    assert first in str(do(d)) and foreign in str(do(second))
    new = do(d, action="create", **project, operation_id=uuid4().hex)["session_id"]
    do(d, 409, **clear)
    assert do(d, **review("clear", 2)) == {"deleted_count": 2, "failed_count": 0}
    for sid in (new, first):
        owner.get("sessions/" + sid, 404)
    assert any(p["name"] == "demo" and not p["sessions"] for p in do(d))
    assert note.read_text() == "unchanged" and not deleted(d)
    last = do(d, action="create", **project, operation_id=uuid4().hex)["session_id"]
    trash = review("trash", 1)
    assert do(d, **trash) == {"status": "deleted"}
    assert last not in str(do(d)) and not deleted(second)
    item, = deleted(d)
    assert item.pop("name") == "demo" and item["workspace_id"] == "demo"
    assert item.pop("folder") == {"alias": "", "pinned": False, "rank": -1}
    restore = dict(action="change_project", operation="restore", **item)
    do(second, 409, **restore)
    assert do(d, **restore) == {"status": "restored"}
    assert last in str(do(d)) and not deleted(d)
    do(d, 409, **trash)
    assert do(d, **review("trash", 1))["status"] == "deleted"
    do(d, 409, **restore)
    owner.call("workdirs/demo/restore")
    assert last in str(do(d)) and note.read_text() == "unchanged" and foreign in str(do(second))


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
    first = detail(d, sid)
    assert not first["messages"]
    assert web.get("sessions/" + sid)["metadata"]["chat_version"] == first["metadata"]["chat_version"]
    first["draft"] = do(d, **sel, action="draft")
    draft = dict(action="save", draft_id=first["draft"]["draft_id"], **sel, revision=0,
                 text="never forwarded", operation_id=uuid4().hex)
    saved = do(d, **draft)
    assert saved["revision"] == 1 and do(d, **draft) == saved
    do(d, 409, **{**draft, "text": "other"})
    do(d, 409, **{**draft, "operation_id": uuid4().hex})
    assert do(d, action="decision", operation_id=draft["operation_id"], **sel)["status"] == "saved"
    assert web.call("v1/workbench", action="draft", **sel)["result"]["text"] == draft["text"]
    web.call("v1/workbench", **{**draft, "action": "clear", "revision": 1, "text": "",
                                 "operation_id": uuid4().hex})
    assert not do(d, **sel, action="draft")["text"]
    assert not web.get("sessions/" + sid)["messages"]


def test_only_matching_committed_user_row_clears_text(lab):
    web = lab.owner()
    _, sid = start(lab, web)
    d = desktop(lab, web)
    sel = dict(workspace_id="demo", generation=1, session_id=sid)
    view = detail(d, sid)["metadata"]
    view["draft"] = do(d, action="draft", **sel)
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
    receipt = d.client.get(f"/api/sessions/{sid}/chat-receipts/one", headers=d.headers).json()
    assert receipt["status"] == "accepted" and receipt["user_message_id"] == "user-1"
    refreshed = do(d, action="draft", **sel)
    assert refreshed["revision"] == 2 and not refreshed["text"]
    assert detail(d, sid)["messages"][0]["content"] == "exact"
    assert web.get("sessions/" + sid)["messages"][0]["content"] == "exact"

def test_two_libraries_recheck_identity_and_generation(lab, monkeypatch):
    from test_assets import seed, context
    from tcode_agent.research.knowledge_search import KnowledgeSearch
    experience_refs = []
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
            assert device.client.get("/api/evidence/evidence-one?workdir_name=demo", headers=device.headers).status_code == 404
            assert not (path / ".tcode/evidence/evidence.sqlite3").exists()
            xid, refs = seed(lab.root, path, label)
            search = KnowledgeSearch(**context(path), personal_notes=True)
            data = search._source("experience", xid)
            experience_refs.append(search._reference("experience", xid, "", data["content_hash"], pin=data))
        query = dict(workspace_id="demo", session_id=selected["session_id"])
        note = dict(query, kind="knowledge", id=experience_refs[-1])
        result = web.call("evidence/resolve", **note)
        assert result["state"] == "available" and label in result["content"]
        native = device.client.post("/api/evidence/resolve", headers=device.headers, json=note)
        assert native.status_code == 200 and native.json() == result
        if len(experience_refs) > 1:
            assert web.call("evidence/resolve", **(note | {"id":experience_refs[0]})) == {"state":"forbidden"}
        wiki = dict(query, kind="knowledge", id=refs[0])
        with monkeypatch.context() as patch:
            patch.setenv("TCODE_SITE_WIKI", "1")
            assert web.call("evidence/resolve", **wiki)["state"] == "available"
            patch.delenv("TCODE_SITE_WIKI")
            assert web.call("evidence/resolve", **wiki) == {"state":"missing"}
        for kind, key in (("evidence", "evidence-one"), ("knowledge", refs[1])):
            body = dict(query, kind=kind, id=key)
            browser = web.call("evidence/resolve", **body)
            native = device.client.post("/api/evidence/resolve", headers=device.headers, json=body)
            assert native.status_code == 200 and label in native.text
            assert browser["state"] == native.json()["state"] == "available"
            assert browser["content"] == native.json()["content"]
            assert browser["content"].startswith(label + " excerpt")
            assert str(lab.root) not in native.text
        web.call("evidence/maintenance", status=403, workspace_id="demo")
        web.get("evidence/evidence-one", 403)
        devices.append((device, selected, label))
    for device, selected, label in devices:
        res = device.client.get("/api/evidence/evidence-one?workdir_name=demo", headers=device.headers)
        assert res.status_code == 200 and label in res.text
        assert all(other_label not in res.text for _, _, other_label in devices if label != other_label)
        other = next(fields for _, fields, name in devices if name != label)
        body = dict(kind="evidence", id="evidence-one", workspace_id="demo", session_id=other["session_id"])
        response = device.client.post("/api/evidence/resolve", headers=device.headers, json=body)
        assert response.status_code == 404 and label not in response.text
        do(device, 409, action="draft", **{**selected, "generation": 233})
    d, fields, _ = devices[0]
    a.call("devices/" + d.device, "DELETE")
    assert d.client.get("/api/evidence/evidence-one?workdir_name=demo", headers=d.headers).status_code == 401
    do(d, 401, action="draft", **fields)


def test_site_evidence_center_limits_actions_to_own_project(sites):
    from test_assets import seed
    from tcode_agent.server import workdirs

    with sites(TCODE_SITE_WIKI="1") as site:
        owner = site.owner()
        owner.create("friend@example.test")
        peer = site.web("friend@example.test")
        for who, text in ((owner, "orchard"), (peer, "forest")):
            start(site, who)
            with signed(who):
                seed(site.root, workdirs.verified_site_path(who.tid, who.uid, "demo"), text)
        base = "paper-wiki/evidence-center/"
        item = dict(workspace_id="demo", evidence_id="evidence-one")
        lookup = dict(workspace_id="demo", ids=["evidence-one"])
        assert not owner.call(base + "saved", **lookup)
        owner.call(base + "bookmark", source_id="foreign", saved=True, status=403, **item)
        assert owner.call(base + "bookmark", saved=True, **item)["saved"]
        assert owner.call(base + "saved", **lookup) == ["evidence-one"]
        assert not peer.call(base + "saved", **lookup)
        assert owner.call(base + "list", workspace_id="demo", saved_only=True)["total"] == 1
        assert peer.call(base + "list", workspace_id="demo", saved_only=True)["total"] == 0
        assert "orchard" in str(owner.call(base + "detail", **item))
        assert "orchard" not in str(peer.call(base + "detail", **item))
        for action in ("repair", "status", "sync", "capture"):
            owner.call(base + action, status=403, **item)
        assert not owner.call(base + "bookmark", saved=False, **item)["saved"]


def test_relocated_site_replays_each_owner_without_authorizing_a_user(sites, monkeypatch):
    from tcode_agent import desktop_scope
    from tcode_agent.maintenance.guard import Control
    from tcode_agent.maintenance.relocate import move

    records = []
    with sites() as lab:
        destination = lab.home / "new site"
        owner = lab.owner()
        owner.create("second@example.test")
        for who, text in ((owner, "first"), (lab.web("second@example.test"), "second")):
            path, sid = start(lab, who)
            selected = dict(workspace_id="demo", generation=1, session_id=sid)
            device = desktop(lab, who)
            original = do(device, action="draft", **selected)
            do(device, action="save", draft_id=original["draft_id"], revision=0,
               text=text, operation_id=uuid4().hex, **selected)
            records.append((path, selected, text))

    monkeypatch.setenv("TCODE_SITE_ORIGIN", lab.origin)
    with Control(lab.root).hold() as control:
        move(control, destination, "workbench", web=True)
    with sites(root=destination) as live:
        first, second = live.owner(), live.web("second@example.test")
        for index, who in enumerate((first, second)):
            path, selected, text = records[index]
            new_path = destination / path.relative_to(lab.root)
            device = desktop(live, who)
            result = do(device, action="draft", **selected)
            assert result["text"] == text
            do(device, 404, action="draft", **records[1-index][1])

            # Startup can validate a snapshot without a browser. The operation
            # never authorizes a later request, even for the same workspace name.
            meta = dict(private_site=who.user["instance_id"], workspace_generation=1)
            snapshot = dict(workdir=str(path), metadata=meta, workspace_id="demo",
                            tenant_id=who.tid, user_id=who.uid)
            assert desktop_scope.rebase_session(snapshot)["workdir"] == str(new_path)
            with pytest.raises(desktop_scope.Unavailable):
                desktop_scope.scope(new_path)
            with signed(second if not index else first), pytest.raises(desktop_scope.Unavailable):
                desktop_scope.scope(new_path)
            for change in (dict(workdir=str(records[1-index][0])), dict(workspace_id="other"),
                           dict(metadata=dict(meta, workspace_generation=2)),
                           dict(metadata=dict(meta, private_site="other"))):
                with pytest.raises(desktop_scope.Unavailable):
                    desktop_scope.rebase_session(snapshot | change)


def test_workspace_purge_is_scoped_to_reviewed_deleted_version_and_exact_name(lab, monkeypatch):
    import time
    from tcode_agent.server import job_protocol, workdirs

    web = lab.owner()
    web.create("peer@example.test")
    peer = lab.web("peer@example.test")
    d, second = desktop(lab, web), desktop(lab, peer)
    root, sid = start(lab, web)
    other, _ = start(lab, peer)
    (root / "note.txt").write_text("fixture")
    ref = dict(workspace_id="demo", generation=1)
    review = dict(action="review_project", operation="purge", **ref)
    ctx = workdirs.WorkspaceContext(web.tid, web.uid, "demo")

    def state():
        return workdirs.workspace_state(str(lab.root), ctx)

    def trash():
        preview = do(d, action="review_project", operation="trash", **ref)
        do(d, action="change_project", operation="trash", **ref,
           confirmation_token=preview["confirmation_token"])
        return d.client.get(ROOT, headers=d.auth).json()["deleted"][0]["confirmation_token"]

    do(d, 409, **review)
    restore = trash()
    original = state()
    preview = do(d, **review)
    body = dict(action="change_project", operation="purge", confirmed_name="demo", **ref, **preview)
    do(d, 409, **dict(body, confirmed_name="other"))
    do(d, 409, **dict(body, confirmation_token=restore))
    do(second, 409, **body)
    do(Device(lab, web).connect(), 403, **body)
    assert state() == original and (root / "note.txt").is_file()
    web.call("workdirs/demo/restore")
    trash()
    do(d, 409, **body)
    body.update(do(d, **review))
    with monkeypatch.context() as m:
        m.setattr(job_protocol, "workspace_jobs_idle", lambda *_: False)
        do(d, 423, **review)
        do(d, 423, **body)
    assert state()["status"] == "deleted" and (root / "note.txt").read_text() == "fixture"
    # A busy journal in another project must not block this idle, fenced one.
    from tcode_agent.file_lock import StateLockBusy
    from tcode_agent.session.events import SessionEventStore as Events
    project = Events.project
    def reject_global_scan(*args, **kwargs):
        raise StateLockBusy()
    def project_without_blocking(session_id, *args, **kwargs):
        if session_id == sid:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                pass
            else:
                raise StateLockBusy()
        return project(session_id, *args, **kwargs)
    with monkeypatch.context() as m:
        m.setattr(SessionManager, "get_all_sync", reject_global_scan)
        m.setattr(Events, "project", project_without_blocking)
        assert do(d, **body)["status"] == "purging"
        for _ in range(150):
            if state()["status"] != "purging":
                break
            time.sleep(.04)
        assert state()["status"] == "purged", state()
    assert not root.exists() and other.is_dir()
    assert not d.client.get(ROOT, headers=d.auth).json()["deleted"]
    do(d, 409, **body)
    _, fresh = start(lab, web)
    assert fresh != sid and root.exists() and not (root / "note.txt").exists()
    assert state()["generation"] > 1 and other.is_dir()
    do(d, 409, **body)
    assert root.is_dir()



def test_purge_retry_keeps_the_original_generation_and_rejects_replaced_directories(lab, monkeypatch):
    import time
    from tcode_agent.server import workdirs, workspaces_api as service

    web = lab.owner()
    d = desktop(lab, web)
    root, _ = start(lab, web)
    ctx = workdirs.WorkspaceContext(web.tid, web.uid, "demo")
    quarantine = workdirs.workspace_purge_path(str(lab.root), ctx)
    ref = dict(workspace_id="demo", generation=1)
    review = do(d, action="review_project", operation="trash", **ref)
    do(d, action="change_project", operation="trash", confirmation_token=review["confirmation_token"], **ref)
    (root / "original").write_text("original")

    def wait_for(status):
        for _ in range(180):
            state = workdirs.workspace_state(str(lab.root), ctx)
            if state["status"] == status:
                return state
            time.sleep(.04)
        raise AssertionError(state)

    def submit():
        token = do(d, action="review_project", operation="purge", **ref)
        return do(d, action="change_project", operation="purge", confirmed_name="demo", **ref, **token)

    with monkeypatch.context() as m:
        def interrupt(*_):
            raise OSError("injected cleanup interruption")
        m.setattr(service, "_make_purge_tree_owner_writable", interrupt)
        assert submit()["status"] == "purging"
        failed = wait_for("purge_failed")
        assert failed["generation"] == 2
    assert not root.exists() and (quarantine / "original").is_file()
    listing = d.client.get(ROOT, headers=d.auth).json()["deleted"][0]
    assert listing["status"] == "purge_failed"
    ref["generation"] = listing["generation"]
    root.mkdir()
    (root / "new").write_text("preserve")
    do(d, 409, action="review_project", operation="purge", **ref)
    assert wait_for("purge_failed") == failed and (root / "new").read_text() == "preserve"
    root.rename(root.with_name("other"))
    marker = quarantine / ".tcode/site-workspace.json"
    owner = marker.read_bytes()
    marker.write_text("{}")
    do(d, 409, action="review_project", operation="purge", **ref)
    marker.write_bytes(owner)
    assert submit()["status"] == "purging"
    assert wait_for("purged")["generation"] == failed["generation"]
    assert not quarantine.exists() and (root.with_name("other") / "new").read_text() == "preserve"


@pytest.mark.parametrize("already_removed,interrupted", [
    (False, None), (True, None), (False, "archive"), (False, "projection"),
])
def test_purge_erases_hidden_history_drafts_archives_and_revision_index(lab, monkeypatch, already_removed, interrupted):
    import sqlite3
    import time
    from contextlib import closing
    from tcode_agent.server import workdirs
    from tcode_agent.session.events import SessionEventStore as Events
    from tcode_agent.session.revision_archive import RevisionArchiveStore

    web = lab.owner()
    d = desktop(lab, web)
    directory, sid = start(lab, web)
    _, keep = start(lab, web, name="keep")
    ref = dict(workspace_id="demo", generation=1)
    sel = dict(session_id=sid, **ref)
    draft_id = do(d, action="draft", **sel)["draft_id"]
    do(d, action="save", draft_id=draft_id, **sel, revision=0, text="synthetic draft", operation_id=uuid4().hex)
    base = lab.root / ".tcode"
    owner = dict(tenant_id=web.tid, user_id=web.uid, workspace_id="demo")
    ctx = workdirs.WorkspaceContext(**owner)
    before = Events.project(sid)["session"]
    assert before["id"] == sid
    RevisionArchiveStore.archive(session=before, revision=1, messages=[{"role": "user", "content": "discard me"}])
    Events.compact(sid, snapshot=before, owner=owner)
    assert list((base / "session_events/archive" / sid).glob("*.gz"))
    assert list((base / "session_revisions/archive" / sid).glob("*.gz"))
    def count(path, table, column, key=sid):
        with closing(sqlite3.connect(base / path)) as db:
            return db.execute(f"SELECT count(1) FROM {table} WHERE {column}=?", (key,)).fetchone()[0]
    assert count("sessions.sqlite", "site_text_draft", "sid") == 1
    if already_removed:
        review = do(d, action="review_project", operation="clear", **ref)
        do(d, action="change_project", operation="clear", confirmation_token=review["confirmation_token"], **ref)
        assert Events.project(sid)["deleted"]
    review = do(d, action="review_project", operation="trash", **ref)
    do(d, action="change_project", operation="trash", confirmation_token=review["confirmation_token"], **ref)
    if not already_removed:
        assert count("sessions.sqlite", "sessions", "id") == 1
    def submit(expected):
        state = workdirs.workspace_state(str(lab.root), ctx)
        params = dict(ref, generation=state["generation"])
        token = do(d, action="review_project", operation="purge", **params)
        do(d, action="change_project", operation="purge", confirmed_name="demo", **params, **token)
        for _ in range(200):
            state = workdirs.workspace_state(str(lab.root), ctx)
            if state["status"] != "purging":
                break
            time.sleep(.03)
        assert state["status"] == expected, state

    if interrupted:
        from tcode_agent.session import preflight, retirement
        from tcode_agent.session.store_sqlite import SessionSQLiteStore
        def stop(*args, **kwargs):
            raise OSError("injected interruption after deletion marker")
        with monkeypatch.context() as m:
            if interrupted == "projection":
                m.setattr(SessionSQLiteStore, "delete", stop)
            else:
                m.setattr(retirement, "_archives", stop)
            submit("purge_failed")
        assert count("sessions.sqlite", "sessions", "id") == int(interrupted == "projection")
        assert (base / "session_events/archive" / sid).exists()
        if interrupted == "archive":
            SessionManager.clear_projection_cache()
            preflight._retired.pop(Events.path_for(sid), None)
            preflight._checked.pop(Events.path_for(sid), None)
            assert sid not in preflight.scan(str(lab.root))
        assert Events.project(sid)["deleted"]
    submit("purged")
    assert not directory.exists()
    assert count("sessions.sqlite", "sessions", "id") == 0
    assert count("sessions.sqlite", "site_text_draft", "sid") == 0
    assert count("sessions.sqlite", "sessions", "id", keep) == 1
    assert count("session_events/archive_index.sqlite3", "events", "session_id") == 0
    assert count("session_revisions/index.sqlite3", "revisions", "session_id") == 0
    assert not (base / "session_events/archive" / sid).exists()
    assert not (base / "session_revisions/archive" / sid).exists()
    events = Events.list(sid)
    assert len(events) == 1 and events[0]["event_type"] == "session.deleted"
    assert not Events.project(keep)["deleted"]
    SessionManager.clear_projection_cache()
    assert not asyncio.run(SessionManager.get(sid))
    assert count("sessions.sqlite", "sessions", "id") == 0
    assert count("sessions.sqlite", "sessions", "id", keep) == 1
