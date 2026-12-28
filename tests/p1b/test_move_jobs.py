"""A local site handoff must preserve history without dispatching anything."""
from types import SimpleNamespace

import pytest

from test_compute_dispatch import rig, set_target, submit_session_job
from test_station_completion import bind, principal
from test_surface import start
from test_site_workflows import signed
from tcode_agent.config.task_snapshot import TaskConfigSnapshotStore
from tcode_agent.maintenance.guard import Control
from tcode_agent.maintenance.paths import Blocked, digest
from tcode_agent.maintenance.relocate import move
from tcode_agent.maintenance.snapshot import _files
from tcode_agent.runtime.task_runtime import TaskRuntimeStore, task_runtime_id_for_tool_call
from tcode_agent.server import site_policy
from tcode_agent.server.compute import completions
from tcode_agent.server.compute.station import reviewed_result
from tcode_agent.session.manager import SessionManager


def test_verified_handoff_only_opens_finished_results_in_the_verified_interval():
    receipt = {"settled_since": 2, "snapshot": "original"}
    owner = SimpleNamespace(scope={"receipt": receipt, "site_move": "committed"},
                            state={"cycle": 4, "admission": "normal", "snapshot_ref": digest(receipt)})
    row = dict(review_cycle=2, protected=1, execution_state="succeeded", handoff_state="finished",
               check_state="known", queue_state="done", publication_state="published")
    assert reviewed_result(owner, row)
    assert reviewed_result(owner, dict(row, review_cycle=3))
    for changed in (dict(protected=0), dict(review_cycle=1), dict(review_cycle=5),
                    dict(execution_state="failed"), dict(check_state="unknown"),
                    dict(queue_state="dead"), dict(publication_state="pending")):
        assert not reviewed_result(owner, {**row, **changed})
    owner.state.update(cycle=5, snapshot_ref="another recovery")
    assert not reviewed_result(owner, row)


@pytest.mark.parametrize("legacy_identifier", [True, False])
def test_move_closed_job_and_submission_projection(rig, monkeypatch, legacy_identifier):
    rig.remote = "completed"
    with rig.server() as site:
        owner = site.owner()
        previous_epoch = site_policy.authority(owner.tid, owner.uid)
        assert owner.client.get("/api/auth/me", headers=owner.headers).status_code == 200
        cookies = dict(owner.client.cookies)
        owner.create("peer@example.test")
        job, sid = bind(site, owner, rig)
        workspace = site.root / "workdirs" / owner.tid / owner.uid / "demo"
        with signed(owner):
            cfg = TaskConfigSnapshotStore.capture(str(workspace), task_id=sid, force=True)
        location = TaskConfigSnapshotStore._path(cfg.snapshot_id, str(workspace))
        config_bytes = location.read_bytes()
        tool = task_runtime_id_for_tool_call(sid, "call-1")
        result = {"execution_id": job, "accepted_async": True}
        if legacy_identifier:
            result["identifier"] = job
        else:
            result["identifier_kind"] = "site_execution_id"
        TaskRuntimeStore.record_event(
            runtime_id=tool, runtime_kind="agent_tool", status="waiting_external", source="mcp",
            session_id=sid, workdir=str(workspace), external_id="call-1",
            metadata={"result_metadata": result},
        )
        site.client().portal.call(completions.deliver, rig.svc, job)
        original = TaskRuntimeStore.get(tool, workdir=str(workspace))
        refs = TaskRuntimeStore.find_by_reference(job, workdir=str(workspace))
        assert len(refs) == (2 if legacy_identifier else 1)
    delivered = len(rig.events)
    before = _files(site.root)
    dest = site.home / "moved"
    monkeypatch.setenv("TCODE_SITE_ORIGIN", site.origin)
    with Control(site.root).hold() as source:
        move(source, dest, "review", web=True)
    assert before == _files(site.root)
    # A pre-handoff binary compares the guard to a bare hash, before taking
    # admission or leaving a dirty shutdown marker.
    def verify_floor():
        import hashlib
        with Control(dest).hold() as guard:
            old = hashlib.sha256(guard.db.read_bytes()).hexdigest()
            assert guard.claim["version"] == {"format": "moved-site-v2", "sha256": old}
            assert not guard.scope["dirty"]

    verify_floor()
    relocated = dest / workspace.relative_to(site.root)
    migrated = _files(dest)
    for _ in range(2):
        assert TaskRuntimeStore.get(tool, workdir=str(relocated)) == original
        assert TaskRuntimeStore.find_by_reference(job, workdir=str(relocated)) == refs
    assert migrated == _files(dest)
    with rig.server(root=dest) as live:
        old_client = live.client()
        old_client.cookies.update(cookies)
        assert old_client.get("/api/auth/me", headers=owner.headers).status_code == 401
        owner = live.owner()
        epoch = site_policy.authority(owner.tid, owner.uid)
        assert previous_epoch and epoch and epoch != previous_epoch
        peer = live.web("peer@example.test")
        query = f"runtime/jobs/{job}?workspace_id=demo&session_id={sid}&tracker_identifier={job}"
        recovered = owner.get(query)["job"]
        assert (recovered["external_id"], recovered["status"]) == (job, "completed")
        with signed(owner):
            session = live.client().portal.call(SessionManager.get, sid)
            found, _, _, _ = completions.completed_job(session, principal(owner), job)
            assert found["execution_id"] == job
            if legacy_identifier:
                TaskConfigSnapshotStore._runtime.pop(cfg.snapshot_id, None)
            fresh = TaskConfigSnapshotStore.get(cfg.snapshot_id, str(relocated))
            assert fresh.workdir == str(relocated)
            assert fresh.config_fingerprint == cfg.config_fingerprint
            assert fresh.runtime_config["__task_snapshot_plugins__"]["config_root"] == str(relocated)
            assert (dest / location.relative_to(site.root)).read_bytes() == config_bytes
            with pytest.raises(ValueError, match="another workspace"):
                TaskConfigSnapshotStore.get(cfg.snapshot_id, str(relocated.parent / "unrelated"))
            assert TaskConfigSnapshotStore.get(cfg.snapshot_id, str(relocated)) is fresh
        assert completions._delivery_context(rig.svc, job) is None
        assert peer.client.get("/api/" + query, headers=peer.headers).status_code == 404
        set_target(rig.home, members={})
        assert owner.client.get("/api/" + query, headers=owner.headers).status_code == 404
    assert len(rig.events) == delivered
    verify_floor()


@pytest.mark.parametrize("case", ["waiting", "orphan", "wrong_session", "local", "running"])
def test_no_handoff_if_job_or_runtime_unresolved(rig, monkeypatch, case):
    with rig.server() as site:
        owner = site.owner()
        path, sid = start(site, owner, "alternate" if case == "wrong_session" else "demo")
        if case != "waiting":
            reference = "exec-" + "a" * 32
            if case == "wrong_session":
                rig.remote = "completed"
                reference, other = bind(site, owner, rig)
                assert other != sid
            TaskRuntimeStore.record_event(
                runtime_id=task_runtime_id_for_tool_call(sid, "old"), runtime_kind="agent_tool",
                status="running" if case == "running" else "waiting_external",
                source="mcp", external_id="old",
                session_id=sid, workdir=str(path),
                metadata={} if case in ("local", "running") else {
                    "result_metadata": {"execution_id": reference, "accepted_async": True}},
            )
        else:
            submit_session_job(owner, "chat-" + "b" * 64, sid)
    monkeypatch.setenv("TCODE_SITE_ORIGIN", site.origin)
    before = _files(site.root)
    with Control(site.root).hold() as source, pytest.raises(Blocked, match="move_task_review_required"):
        move(source, site.home / "new location", "review", web=True)
    assert before == _files(site.root)
