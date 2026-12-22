"""C15: authenticated Web requests. Only replace the external workflow executor."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
from uuid import uuid4

import pytest

from tcode_agent.runtime.task_runtime import TaskRuntimeStore
from tcode_agent.server import site_identity, workflow_api
from tcode_agent.session.store_sqlite import SessionSQLiteStore
from tcode_agent.swarm.observability import SwarmTraceStore
from tcode_agent.workflow import desktop_actions as actions, manager, private_templates
from tcode_agent.workflow.drafts import WorkflowDraftStore
from tcode_agent.workflow.manager import WorkflowRunManager as Runs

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


def query(web, path="drafts", status=200):
    return web.get(WF + path + "?session_id=one&workdir_name=demo", status)


def completed(path, web, url, rid):
    with signed(web):
        Runs.update_status(rid, status="completed", workdir=path)
    return next(d for d in query(web)["drafts"] if d["draft_id"] == url.split("/")[-1])


def template_action(row, publish=False):
    data = dict(template_key="stable", display_name="Private", source_run_id=row["source_run_id"],
                expected_run_version=row["source_run_version"])
    if publish:
        data.update(overwrite=False, saved_template_digest=row["saved_template_digest"], expected_template_version=0)
    else:
        data.update(description="proof")
    return operation(row["revision"], **data)


def test_observation_and_binding_across_accounts(runner, lab, seen):
    a = lab.owner()
    a.create("other@example.test")
    b = lab.web("other@example.test")
    path = prepare(lab, a)
    prepare(lab, b, "two")
    job = "runtime/jobs/mock?session_id=one&workspace_id=demo"
    before = tree(path)
    for _ in range(2):
        assert query(a)["count"] == 0
        assert not query(a, "runs")["runs"]
        assert not a.get("swarm/sessions/one/runs")["runs"]
        a.get(job, 404)
    assert before == tree(path)
    draft = create(a)
    rid = a.call(draft+"/confirm", **operation())["run"]["run_id"]
    with signed(a):
        SwarmTraceStore.start(run_id="swarm", session_id="one", workdir=str(path), topology="test",
                              bus_backend="local", agent_names=["m"], max_rounds=1)
        TaskRuntimeStore.record_event(runtime_id="mock", session_id="one", runtime_kind="fixture",
                status="running", workdir=str(path), metadata={"tenant_id": a.tid, "user_id": a.uid,
                                                               "workspace_id": "demo"})
    baseline = tree(path)
    for _ in range(2):
        assert query(a)["drafts"][0]["status"] == "running"
        assert query(a, "runs")["runs"][0]["run_id"] == rid
        assert query(a, "runs/"+rid)["run"]["run_id"] == rid
        for flag in ("sync", "auto_continue"):
            for route in ("runs", "runs/"+rid):
                a.get(WF + route + "?session_id=one&workdir_name=demo&" + flag + "=true", 400)
        assert a.get("swarm/sessions/one/runs/swarm")["session_id"] == "one"
        assert a.get(job)["job"]["job_id"] == "mock"
        a.get(job.replace("mock?", "mock/events?"))
        b.get("swarm/sessions/one/runs", 404)
        b.get(job, 404)
        query(b, "runs/"+rid, 404)
        query(b, status=404)
    assert tree(path) == baseline
    assert seen == dict(dispatch=[rid], snapshot=[rid])


@pytest.mark.parametrize("stage", ["confirm", "restart"])
@pytest.mark.parametrize("point", ["reserve", "file", "link", "dispatch", "ack"])
def test_restart_two_tabs_one_decision(sites, runner, seen, stage, point, monkeypatch):
    with sites() as lab:
        a = lab.owner()
        path = prepare(lab, a)
        draft = create(a)
        body = operation()
        if stage == "restart":
            rid = a.call(draft+"/confirm", **body)["run"]["run_id"]
            row = completed(path, a, draft, rid)
            body = operation(row["revision"], previous_run_id=rid)
            for values in seen.values():
                values.clear()
        route = draft + "/" + stage
        with monkeypatch.context() as m:
            if point != "ack":
                target, attr = {"file": (Runs, "create_run_from_template"),
                    "dispatch": (workflow_api, "_schedule_workflow_auto_continue_for_run")}.get(
                    point, (WorkflowDraftStore, "_write"))
                original = getattr(target, attr)
                def interrupt(*args, **kwargs):
                    result = original(*args, **kwargs)
                    if point in {"file", "dispatch"} or (point == "reserve") == ("reservation" in args[0]):
                        raise OSError("interrupted")
                    return result
                m.setattr(target, attr, interrupt)
            a.call(route, status=200 if point == "ack" else 503, **body)
        if point in {"reserve", "file"}:
            assert not any(seen.values())
            assert query(a, draft[9:] + "/operations/" + body["operation_id"], 202)["code"] == "outcome_unknown"
    with sites() as lab:
        devices = [lab.owner(), lab.owner()]
        with ThreadPoolExecutor(2) as pool:
            replies = list(pool.map(lambda c: c.call(route, **body), devices))
        rid = replies[0]["run"]["run_id"]
        assert replies[1]["run"]["run_id"] == rid
        assert len(query(devices[0], "runs")["runs"]) == 1 + (stage == "restart")
        assert seen == dict(dispatch=[rid], snapshot=[rid])
        devices[1].call(route, status=409, **(body | {"operation_id": uuid4().hex}))


@pytest.mark.parametrize("point", ["before-save", "after-save", "before-template", "after-template", "after-link"])
def test_template_interruption_and_cas(sites, runner, seen, monkeypatch, point):
    with sites() as lab:
        web = lab.owner()
        path = prepare(lab, web)
        draft = create(web)
        rid = web.call(draft+"/confirm", **operation())["run"]["run_id"]
        row = completed(path, web, draft, rid)
        save = template_action(row)
        def fault(patch, target, key, before):
            original = getattr(target, key)
            def fail(*a, **kw):
                if point == "after-link" and a[0]["status"] != "published":
                    return original(*a, **kw)
                if not before:
                    original(*a, **kw)
                raise OSError("interrupted")
            patch.setattr(target, key, fail)
        if point.endswith("save"):
            with monkeypatch.context() as m:
                fault(m, WorkflowDraftStore, "_write", point == "before-save")
                web.call(draft+"/save-template-draft", status=503, **save)
        saved = web.call(draft+"/save-template-draft", **save)["draft"]
        publish = template_action(saved, True)
        if not point.endswith("save"):
            with monkeypatch.context() as m:
                if point.endswith("template"):
                    fault(m, private_templates, "write_json", point == "before-template")
                else:
                    fault(m, WorkflowDraftStore, "_write", False)
                web.call(draft+"/publish", status=503, **publish)
    with sites() as lab:
        web = lab.owner()
        web.call(draft+"/publish", **publish)
        before = tree(path)
        web.call(draft+"/publish", **publish)
        assert before == tree(path)
        assert seen["dispatch"] == [rid]
        templates = {row["template_key"]: row for row in query(web, "templates")["templates"]}
        assert templates["stable"]["version"] == 1
        web.create("other@lab.test")
        other = lab.web("other@lab.test")
        prepare(lab, other, "two")
        assert "stable" not in [r["template_key"] for r in other.get("workflow/templates?session_id=two&workdir_name=demo")["templates"]]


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
