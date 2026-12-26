"""Permanent workspace deletion must also retire ordinary built-in broker receipts."""

import asyncio
import json
import os

import pytest

from tcode_agent.server import job_protocol as jobs
from tcode_agent.server import workdirs


OWNER = workdirs.WorkspaceContext("lab", "member", "project")


@pytest.fixture
def broker(tmp_path, monkeypatch):
    monkeypatch.delenv("TCODE_WORKSPACE_STATE_DB", raising=False)
    root = tmp_path / ".tcode/job-protocol"
    root.mkdir(parents=True)
    workdirs.set_workspace_state(tmp_path, OWNER, "active")
    return jobs.JobProtocol(root)


def request(run="run", generation=1):
    return dict(
        tenant_id=OWNER.tenant_id, user_id=OWNER.user_id, workspace_id=OWNER.workspace_id,
        workspace=dict(job_protocol_backend="tcode-local", workspace_generation=generation),
        run_id=run, arguments={"a": 1, "b": 2},
    )


def receipt(broker, status="completed", **scope):
    data = {**request(status), **scope}
    key = broker.submission_id(data)
    return dict(job_id=key, process_id=key, submitted_at="now", status=status, scope=broker.scope(data),
                job_token="private", result={"sum": 3}, arguments=data["arguments"], target={"server": "sum"})


def contents(broker):
    with broker.db() as db:
        return dict(db.execute("SELECT id, data FROM jobs"))


def test_purge_retires_only_this_owners_ordinary_jobs_and_prevents_replay(tmp_path, broker):
    owned = [receipt(broker, state) for state in sorted(jobs.TERMINAL)]
    peers = [receipt(broker, **{k: "other"}) for k in ("tenant_id", "user_id", "workspace_id")]
    with broker.db() as db:
        for item in owned + peers:
            broker.save(db, item)
        db.execute("INSERT INTO jobs VALUES (?,?)", ("station", json.dumps(dict(owned[0], managed=True))))
    old = contents(broker)
    workdirs.set_workspace_state(tmp_path, OWNER, "purging")
    assert jobs.retire_workspace_jobs(tmp_path, OWNER) == len(owned)
    assert jobs.retire_workspace_jobs(tmp_path, OWNER) == 0
    now = contents(broker)
    assert set(old) == set(now)
    for key in ("station", *(p["job_id"] for p in peers)):
        assert now[key] == old[key]
    for item in owned:
        assert json.loads(now[item["job_id"]]) == {"purged": True}
        with pytest.raises(ValueError):
            broker.authorized_job(item)
        with pytest.raises(ValueError):
            broker.lookup_submission(request(item["status"]))
        with broker.db() as db, pytest.raises(ValueError):
            broker.save(db, item)
    workdirs.set_workspace_state(tmp_path, OWNER, "purged")
    workdirs.set_workspace_state(tmp_path, OWNER, "active")
    assert asyncio.run(jobs.submit_authorized(broker, request("completed", 2)))["submission_state"] == "not_sent"
    assert contents(broker) == now


@pytest.mark.parametrize("state", ["queued", "running", "unknown"])
def test_unresolved_receipt_blocks_the_whole_purge_until_reconciled(tmp_path, broker, state):
    pending = receipt(broker, state)
    with broker.db() as db:
        broker.save(db, receipt(broker))
        broker.save(db, pending)
    before = contents(broker)
    workdirs.set_workspace_state(tmp_path, OWNER, "purging")
    with pytest.raises(RuntimeError):
        jobs.retire_workspace_jobs(tmp_path, OWNER)
    assert contents(broker) == before
    with broker.db() as db:
        broker.save(db, dict(pending, status="cancelled"))
    assert jobs.retire_workspace_jobs(tmp_path, OWNER) == 2


def test_reversible_delete_and_restore_keep_receipts(tmp_path, broker):
    item = receipt(broker)
    with broker.db() as db:
        broker.save(db, item)
    before = contents(broker)
    for stage in ("active", "deleted", "active"):
        workdirs.set_workspace_state(tmp_path, OWNER, stage)
        with pytest.raises(RuntimeError):
            jobs.retire_workspace_jobs(tmp_path, OWNER)
        assert contents(broker) == before
    assert broker.authorized_job(item) == item


def test_missing_broker_is_not_created(tmp_path):
    assert jobs.retire_workspace_jobs(tmp_path, OWNER) == 0
    assert not (tmp_path / ".tcode").exists()


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "directory", "journal"])
def test_purge_does_not_follow_an_unexpected_database_or_side_file(tmp_path, broker, kind):
    with broker.db() as db:
        broker.save(db, receipt(broker))
    original = broker.path.read_bytes()
    peer = tmp_path / "peer"
    if kind == "journal":
        peer.write_bytes(b"unrelated")
        broker.path.with_suffix(".sqlite3-wal").symlink_to(peer)
    elif kind == "directory":
        broker.path.parent.rename(peer)
        broker.path.parent.symlink_to(peer, target_is_directory=True)
    else:
        broker.path.rename(peer)
        if kind == "symlink":
            broker.path.symlink_to(peer)
        else:
            os.link(peer, broker.path)
    with pytest.raises(RuntimeError):
        jobs.retire_workspace_jobs(tmp_path, OWNER)
    assert broker.path.read_bytes() == original


def test_generation_changes_during_discovery_block_late_delivery_but_allow_a_new_run(tmp_path, broker, monkeypatch):
    scheduled = []
    calls = []

    async def discover(data, *, submitting):
        calls.append(data["run_id"])
        if len(calls) == 1:
            workdirs.set_workspace_state(tmp_path, OWNER, "purging")
            workdirs.set_workspace_state(tmp_path, OWNER, "purged")
            workdirs.set_workspace_state(tmp_path, OWNER, "active")
        return {"server": "sum", "execution": {"mode": "blocking"}}, {"name": "sum", "inputSchema": {}}

    monkeypatch.setattr(broker, "tool", discover)
    monkeypatch.setattr(broker, "target_client", lambda *args: None)
    monkeypatch.setattr(broker, "schedule", scheduled.append)
    assert asyncio.run(jobs.submit_authorized(broker, request()))["submission_state"] == "not_sent"
    assert asyncio.run(jobs.submit_authorized(broker, request("delayed")))["submission_state"] == "not_sent"
    assert not contents(broker) and not scheduled
    fresh = request("fresh", 2)
    reply = asyncio.run(broker.submit(fresh))
    assert calls == ["run", "fresh"]
    assert reply == broker.lookup_submission(fresh)
    assert len(scheduled) == len(contents(broker)) == 1


@pytest.mark.parametrize("state", ["queued", "running", "unknown", "publishing"])
def test_idle_review_never_cancels_or_changes_an_unverified_job(tmp_path, broker, state):
    with broker.db() as db:
        broker.save(db, receipt(broker, state))
    before = contents(broker)
    workdirs.set_workspace_state(tmp_path, OWNER, "deleted")
    assert not jobs.workspace_jobs_idle(tmp_path, OWNER)
    peer = workdirs.WorkspaceContext("lab", "peer", "project")
    assert jobs.workspace_jobs_idle(tmp_path, peer)
    assert contents(broker) == before
    assert workdirs.workspace_state(tmp_path, OWNER)["status"] == "deleted"


def test_purge_guard_rechecks_publication_by_original_project_not_only_session():
    from sqlite3 import connect
    from tcode_agent.server.compute.sessions import has_unfinished_workspace_job

    with connect(":memory:") as db:
        db.executescript("""
        CREATE TABLE station_request(execution_id, tenant_id, user_id, instance_id, approved_spec_ref, handoff_state DEFAULT 'finished');
        CREATE TABLE dispatch_attempt(execution_id, queue_state, check_state, execution_state, publication_state);
        INSERT INTO station_request(execution_id,tenant_id,user_id,instance_id,approved_spec_ref) VALUES(1,'lab','member','site','{"session":{"workspace_id":"project"}}');
        """)
        def blocked(user="member", project="project"):
            return has_unfinished_workspace_job(db, "site", "lab", user, project)
        assert blocked()  # missing downstream row is not a terminal proof
        assert not blocked("peer") and not blocked(project="other")
        db.execute("INSERT INTO dispatch_attempt VALUES(1,'done','known','succeeded','pending')")
        assert blocked()
        db.execute("UPDATE dispatch_attempt SET publication_state='published', check_state='unknown'")
        assert blocked()
        db.execute("UPDATE dispatch_attempt SET check_state='known', execution_state='running'")
        assert blocked()
        db.execute("UPDATE dispatch_attempt SET execution_state='succeeded'")
        assert not blocked()
        db.execute("UPDATE station_request SET handoff_state='accepted'")
        assert blocked()


def test_purge_waits_for_tracker_and_scheduler_and_respects_the_actual_owner(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from tcode_agent.server import workspaces_api as api

    scheduled, tracked = [], []
    owner = dict(tenant_id=OWNER.tenant_id, user_id=OWNER.user_id, workspace_id=OWNER.workspace_id)
    def running(*args):
        assert args == tuple(owner.values())
        return bool(scheduled)
    scheduler = SimpleNamespace(store=SimpleNamespace(has_running_workspace_task=running))
    monkeypatch.setattr(api, "get_scheduled_task_service", lambda: scheduler)
    folder = tmp_path / "workspace"
    folder.mkdir()
    sources = {}
    def tasks(workdir, **kwargs):
        assert kwargs["include_deleted"] and kwargs["kind"] == "symphony_local_issue"
        return sources.get(workdir, tracked)
    monkeypatch.setattr(api.SharedTracker, "list_tasks", tasks)

    def idle():
        return api._jobs_idle(tmp_path, OWNER, folder, tmp_path / "quarantine")

    assert idle()
    scheduled.append("run")
    assert not idle()
    scheduled.clear()
    tracked.append(dict(workspace=dict(owner, user_id="another"), status="running"))
    assert idle()
    tracked.append(dict(workspace=owner, status="running"))
    assert not idle()
    for where in (folder, tmp_path):
        sources[str(where)] = []
        assert not idle()
        sources.clear()
    tracked[-1].update(status="failed", metadata={"workspace_purge": {"remote_terminated": False}})
    assert not idle()
    tracked[-1]["metadata"]["workspace_purge"]["remote_terminated"] = True
    assert idle()


def test_quarantine_does_not_follow_links_or_rewrite_shared_file_modes(tmp_path):
    from tcode_agent.server import workspaces_api as api

    parent = workdirs.workspace_purge_path(str(tmp_path), OWNER).parent
    parent.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (parent / OWNER.workspace_id).symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError):
        workdirs.workspace_purge_path(str(tmp_path), OWNER)
    original = outside / "shared"
    original.write_text("retained")
    original.chmod(0o444)
    hidden = tmp_path / "hidden"
    hidden.mkdir()
    (hidden / "ref").hardlink_to(original)
    (hidden / "resource").symlink_to(original)
    before = original.stat().st_mode
    api._make_purge_tree_owner_writable(hidden)
    assert original.stat().st_mode == before
