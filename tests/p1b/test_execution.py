from dataclasses import replace
from types import SimpleNamespace
import time

import pytest

from tcode_agent.maintenance import runtime
from tcode_agent.maintenance.paths import Blocked
from tcode_agent.runtime.sandbox.base import load_sandbox_config
from tcode_agent.runtime.sandbox.execution_scope import register_workspace
from tcode_agent.runtime.sandbox.runner_policy import SandboxRunnerPolicy
from tcode_agent.scheduled_tasks import get_scheduled_task_store
from tcode_agent.scheduled_tasks.service import ScheduledTaskService
from tcode_agent.server import site_policy


def test_lab_degraded_public_requires_isolation(sites):
    with sites(TCODE_SITE_SCHEDULES="1") as lab:
        user = lab.owner()
        assert not runtime.background_allowed()
        for path in ("scheduled-tasks", "admin/scheduled-tasks", "sandbox/runtimes", "mcp/config/reload",
                     "workflow/runs", "workflow/drafts/none/confirm", "apps", "research/import", "plugins"):
            user.call(path, status=403)
        assert not (lab.root / ".tcode/scheduled_tasks.sqlite").exists()
        user.call("workdirs", name="project")
        session = user.call("sessions/bootstrap", workdir_name="project", agent_name="build")
        user.call("workflow/drafts", session_id=session["session_id"], workdir_name="project",
                  goal="offline plan", status=403)
    with pytest.raises(Blocked, match="site_requires_strict_isolation"):
        with sites("public", TCODE_SITE_MODE="public"):
            pytest.fail("must fail closed")


def test_authenticated_runner_scope_and_limits(sites, runner):
    with sites(TCODE_SITE_MODE="public") as lab:
        assert site_policy.isolated()
        admin = lab.owner()
        admin.create("b@lab.test")
        b = lab.web("b@lab.test")
        control = lab.root / "workdirs" / admin.tid
        for user in [admin, b]:
            user.call("workdirs", name="project")
            assert (control / user.uid / "project/tmp").stat().st_mode & 0o777 == 0o700
        cfg = load_sandbox_config()
        assert site_policy.validate_runner(cfg)
        for fields in (dict(docker_runtime=""), dict(require_runner=False), dict(runner_token=""),
                       dict(user="0:0"), dict(user="00:00"), dict(tmpfs="/tmp:rw"), dict(memory="0"), dict(cpus="0"), dict(network="egress"),
                       dict(container_workspace="/"), dict(timeout_seconds=0), dict(workspace_snapshots=False),
                       dict(pids_limit=0), dict(extra_env={"SITE_SECRET": "marker"}), dict(read_only=False)):
            assert not site_policy.validate_runner(replace(cfg, **fields))
        a = control / admin.uid / "project"
        run = a / "tmp/execution"
        run.mkdir()
        register_workspace(SimpleNamespace(isolated=True, control_workdir=a, execution_workdir=run,
                                           task_id="e1", session_id="s1", status="active"))
        policy = SandboxRunnerPolicy.from_env(cfg)
        payload = dict(tool_name="read", command="true", host_workspace=str(run), metadata=dict(
            tenant_id=admin.tid, user_id=admin.uid, workspace_id="project", session_id="s1", execution_id="e1"))
        bound = policy.validate(payload, cfg)
        assert bound.pathmap.host_workspace == run and not bound.env
        from fastapi import HTTPException
        from tcode_agent.runtime.sandbox.http_runner import sandbox_spec_payload
        from tcode_agent.runtime.sandbox.workspace_snapshot import WorkspaceSnapshotManager
        from test_site_workflows import signed
        launch = sandbox_spec_payload(bound)
        with signed(admin):
            site_policy.authorize_dispatch(cfg, launch)
            for change in (dict(env={"TCODE_BOOTSTRAP_PASSWORD": "never"}), dict(network="egress"),
                           dict(host_workspace=str(a)), dict(host_workspace=str(control / b.uid / "project")),
                           dict(tmpfs="/tmp:rw"), dict(read_only=False)):
                with pytest.raises(HTTPException):
                    site_policy.authorize_dispatch(cfg, launch | change)
        with signed(b), pytest.raises(HTTPException):
            site_policy.authorize_dispatch(cfg, launch)
        # No daemon or container. Exercise actual sandbox input isolation and
        # the discard path with distinguishable same-name synthetic files.
        (a / "private.txt").write_text("owner")
        (control / b.uid / "project/private.txt").write_text("member")
        (run / "private.txt").write_text("allowed")
        manager = WorkspaceSnapshotManager(str(lab.home / "snap"), str(lab.home / "conflict"))
        staged, snapshot = manager.create(bound)
        work = staged.pathmap.host_workspace
        assert [f.name for f in work.iterdir()] == ["private.txt"]
        assert (work / "private.txt").read_text() == "allowed"
        (work / "private.txt").write_text("discarded")
        assert manager.finalize(snapshot, commit=False)["status"] == "discarded"
        assert (run / "private.txt").read_text() == "allowed" and not work.exists()
        for change in (dict(network="egress"), dict(memory="100g"), dict(cpus="512"), dict(pids_limit=700), dict(tmpfs="/tmp:rw"),
                       dict(timeout_seconds=9999), dict(read_only=False), dict(host_workspace=str(control / b.uid / "project")),
                       dict(metadata=payload["metadata"] | {"user_id": b.uid})):
            with pytest.raises(ValueError):
                policy.validate(payload | change, cfg)
    with sites(TCODE_SANDBOX_RUNNER_TOKEN="wrong") as other:
        assert not site_policy.isolated()
        other.owner().get("scheduled-tasks", 403)


def test_pause_pending_restart_restore_reauthorize_only_future(sites, runner, monkeypatch):
    enabled = dict(TCODE_SITE_SCHEDULES="1", TCODE_SCHEDULE_POLL_SECONDS="3600")
    with sites(**enabled) as lab:
        owner = lab.owner()
        other = lab.owner()
        owner.call("workdirs", name="project")
        store = get_scheduled_task_store()
        key = dict(tenant_id=owner.tid, user_id=owner.uid)
        name = "scheduled-tasks"
        spec = dict(instruction="提醒用户：核对记录", schedule_type="daily", schedule={"time": "11:37"},
                    workspace_id="project")
        owner.call(name, status=403, workdir=str(lab.home), **spec)
        p = owner.call(name, **spec)
        task = owner.call(name, confirmation_token=p["confirmation_token"])["task"]
        tid = task["id"]
        with pytest.raises(KeyError):
            store.confirm_draft(p["confirmation_token"], **key)
        draft = owner.call(name, **spec)
        deadline = time.time() + 0.4
        once = store.create_task(dict(instruction="test", next_run_at=deadline, schedule_type="at",
                                      schedule={"run_at": deadline}), workspace_id="project", **key)
        claim = store.claim_now(tid, **key)
        with monkeypatch.context() as m:
            async def fail(*a):
                raise OSError("interruption")
            m.setattr(site_policy, "_stop", fail)
            paused = owner.call("tenants/" + owner.tid + "/disable")
            assert paused["cleanup"] == "pending"
        other.get("sessions", 401)
        assert not store.authorized_claim(claim["run_id"], claim["task"])
        assert not store.claim_due(now_ts=time.time()+10)
        with pytest.raises(RuntimeError):
            store.finish_run(claim["run_id"], run_status="succeeded", output="late")
        lab.owner().call("tenants/" + owner.tid + "/restore", status=409)
    with sites(**enabled) as lab:
        time.sleep(max(0.0, deadline - time.time() + 0.01))
        restricted = lab.owner()
        assert restricted.tid == ""
        assert restricted.call("tenants/" + owner.tid + "/restore")["resumed_scheduled_tasks"] == 0
        restricted.get("auth/me", 401)
        owner = lab.owner()
        store = get_scheduled_task_store()
        assert not store.claim_due(now_ts=time.time()+86400*30)
        assert store.get_task(tid, **key)["status"] == "tenant_suspended"
        owner.call(name, confirmation_token=draft["confirmation_token"], status=404)
        assert not store.set_tenant_suspended(tenant_id=owner.tid, suspended=False)
        with pytest.raises(RuntimeError):
            store.claim_now(tid, **key)
        assert time.time() >= deadline
        assert owner.client.post("/api/scheduled-tasks/" + once["id"] + "/resume",
                                 headers=owner.headers).status_code in (400, 409)
        path = name + "/" + tid + "/resume"
        future = owner.call(path)["task"]["next_run_at"]
        owner.call(path, status=409)
        assert future > time.time()
        assert not store.claim_due(now_ts=future-1)
        ready, = store.claim_due(now_ts=future+1)
        assert not store.claim_due(now_ts=future+2)
        count = []
        async def execute(task):
            count.append(task["id"])
            return "OK"
        service = ScheduledTaskService(store)
        service.set_executor(execute)
        owner.client.portal.call(service.execute_claim_and_wait, ready)
        with pytest.raises(RuntimeError):
            owner.client.portal.call(service.execute_claim_and_wait, ready)
        assert count == [tid]
    with sites(TCODE_SITE_SCHEDULES="0") as lab:
        assert not get_scheduled_task_store().claim_due(now_ts=time.time()+86400*30)
        lab.owner().get("scheduled-tasks", 403)
    with sites(**enabled) as lab:
        assert not get_scheduled_task_store().claim_due(now_ts=time.time()+86400*30)
