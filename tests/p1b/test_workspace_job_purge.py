"""Permanent workspace deletion must also retire ordinary built-in broker receipts."""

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
