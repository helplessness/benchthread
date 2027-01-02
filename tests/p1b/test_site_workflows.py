"""C15: authenticated Web requests. Only replace the external workflow executor."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
from uuid import uuid4

import pytest

from tcode_agent.server import site_identity, workflow_api
from tcode_agent.session.store_sqlite import SessionSQLiteStore
from tcode_agent.workflow import desktop_actions as actions, manager
from tcode_agent.workflow.drafts import WorkflowDraftStore

WF = "workflow/"
SCOPE = dict(session_id="one", workdir_name="demo")
TEMPLATE = dict(template_key="example", display_name="Proof", domain="test",
                stages=[dict(stage_id="check", depends_on=[], label="Review", owner="build",
                             call_type="agent", prompt="workspace only", allowed_tools=[])])


def tree(path):
    return {str(f.relative_to(path)): (f.stat().st_mtime_ns, hashlib.sha256(f.read_bytes()).hexdigest())
            if f.is_file() else None for f in path.rglob("*") if not f.name.endswith(("-wal", "-shm"))}


def prepare(lab, user, sid="one"):
    path = lab.root / "workdirs" / user.tid / user.uid / "demo"
    if not path.is_dir():
        user.call("workdirs", name="demo")
        SessionSQLiteStore.upsert(dict(id=sid, workspace_id="demo", workdir=str(path), tenant_id=user.tid,
            user_id=user.uid, metadata={"workspace_generation": 1, "private_site": user.user["instance_id"]}), str(lab.root))
    return path


@contextmanager
def signed(web):
    p = site_identity.identify(web.client.cookies[site_identity.COOKIE])
    assert p and p.valid()
    mark = site_identity.principal.set(p)
    try:
        yield
    finally:
        site_identity.principal.reset(mark)


@pytest.fixture
def seen(monkeypatch):
    log = {"dispatch": [], "snapshot": []}
    def count(run, *, workdir):
        if not actions.claim_dispatch(run, workdir):
            return False
        log["dispatch"].append(run.run_id)
        return True

    def observe(run, workdir):
        log["snapshot"].append(run.run_id)

    monkeypatch.setattr(workflow_api, "_schedule_workflow_auto_continue_for_run", count)
    monkeypatch.setattr(manager, "_append_research_workflow_snapshot", observe)
    return log


def create(web):
    draft = web.call(WF + "drafts", goal="verify", template=TEMPLATE, **SCOPE)["draft"]
    return WF + "drafts/" + draft["draft_id"]


def operation(revision=1, **kw):
    return dict(**SCOPE, operation_id=uuid4().hex, expected_revision=revision, **kw)


def test_same_key_cross_user_cas_and_pending_revoke(runner, lab, seen, monkeypatch):
    root = lab.owner()
    uid = root.create("other@lab.test")["user_id"]
    other = lab.web("other@lab.test")
    prepare(lab, root, "two")
    directory = prepare(lab, other)
    def body(sid, label, expected=0):
        return dict(session_id=sid, workdir_name="demo", operation_id=uuid4().hex,
                    expected_template_version=expected, overwrite=bool(expected),
                    template=TEMPLATE | {"display_name": label})
    path = WF + "templates"
    for a, sid in ((root, "two"), (other, "one")):
        assert a.call(path, **body(sid, sid))["decision"]["version"] == 1
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: other.client.post("/api/"+path, headers=other.headers,
                                       json=body("one", "changed", 1)).status_code, range(2)))
    assert sorted(results) == [200, 409]
    for a, sid, label in ((root, "two", "two"), (other, "one", "changed")):
        template = a.get(path + "/example?session_id=" + sid + "&workdir_name=demo")["template"]
        assert template["display_name"] == label
    draft = create(other)
    data = operation()
    with monkeypatch.context() as m:
        original = WorkflowDraftStore._write
        def interrupted(row, path):
            original(row, path)
            raise OSError("reservation saved")
        m.setattr(WorkflowDraftStore, "_write", interrupted)
        other.call(draft + "/confirm", status=503, **data)
    before = tree(directory)
    root.call(f"tenants/{root.tid}/members/{uid}", "PATCH", role="admin")
    other.call(draft + "/confirm", status=401, **data)
    again = lab.web("other@lab.test")
    again.call(draft + "/confirm", status=409, **data)
    assert tree(directory) == before and not any(seen.values())
