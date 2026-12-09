import asyncio
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlsplit

import pytest

from scripts import shared_tracker_symphony_sidecar as symphony
from tcode_agent.runtime import bridge_worker as bridge, tracker_worker


@pytest.mark.parametrize("worker, handler, label", [
    (symphony, "_run_claimed_task", "symphony-sidecar"),
    (bridge, "_run_task", "bridge-worker"),
])
@pytest.mark.parametrize("cancel_during", ["claim", "processing"])
def test_worker_entries_share_retry_pacing_and_close_on_cancellation(
    monkeypatch, capsys, worker, handler, label, cancel_during,
):
    calls = []
    sessions = []
    outcomes = iter([
        None, RuntimeError("claim fixture"),
        {"task_id": "success"}, {"task_id": "failure"},
        asyncio.CancelledError() if cancel_during == "claim" else {"task_id": "interrupted"},
    ])

    async def claim(session):
        calls.append("claim")
        sessions.append(session)
        outcome = next(outcomes)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    async def process(session, task):
        assert session is sessions[0]
        calls.append(task["task_id"])
        if task["task_id"] == "failure":
            raise RuntimeError("process fixture")
        if task["task_id"] == "interrupted":
            raise asyncio.CancelledError

    def interval():
        calls.append("sleep")
        return 0

    monkeypatch.setattr(worker, "_claim_next", claim)
    monkeypatch.setattr(worker, handler, process)
    monkeypatch.setattr(worker, "_poll_interval", interval)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(worker.main())

    expected = ["claim", "sleep", "claim", "sleep", "claim", "success", "claim", "failure", "sleep", "claim"]
    assert calls == expected + (["interrupted"] if cancel_during == "processing" else [])
    assert all(session is sessions[0] and session.closed for session in sessions)
    assert capsys.readouterr().err.splitlines() == [
        f"[{label}] loop error: claim fixture",
        f"[{label}] task error: process fixture",
    ]


def test_worker_configuration_keeps_independent_variables_and_bounds(monkeypatch):
    monkeypatch.setenv("TCODE_SYMPHONY_SIDECAR_POLL_SECONDS", "0.25")
    monkeypatch.setenv("TCODE_BRIDGE_POLL_SECONDS", "2.5")
    monkeypatch.setenv("TCODE_SYMPHONY_SIDECAR_LEASE_SECONDS", "5")
    monkeypatch.setenv("TCODE_BRIDGE_LEASE_SECONDS", "not-an-int")

    assert symphony._poll_interval() == 1.0
    assert bridge._poll_interval() == 2.5
    assert symphony._lease_seconds() == 15
    assert bridge._lease_seconds() == 30


@pytest.mark.parametrize('rejected_at', ['read', 'heartbeat'])
def test_symphony_shares_claim_identity_and_projects_rejected_lease(monkeypatch, rejected_at):
    scope = {'tenant_id': 'tenant', 'user_id': 'user', 'workspace_id': 'workspace'}
    monkeypatch.delenv('TCODE_SYMPHONY_SIDECAR_ID', raising=False)
    monkeypatch.setattr(tracker_worker, '_tracker_scopes', lambda: [scope])
    monkeypatch.setattr(tracker_worker, '_tracker_scope_poll_suspended', lambda _: False)
    monkeypatch.setattr(tracker_worker, '_tracker_headers', lambda selected: {'Scope': selected['workspace_id']})
    materialize = Mock()
    monkeypatch.setattr(symphony, '_materialize_issue', materialize)
    monkeypatch.setattr(symphony, '_trigger_refresh', AsyncMock())
    task = {'task_id': 'test-task', 'claim_token': 'test-lease', 'status': 'running'}
    calls = []

    class Response:
        def __init__(self, status, data):
            self.status, self.data = status, data

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            pass

        async def json(self, **kwargs):
            return self.data

    def request(method, url, *, headers, json=None, **kwargs):
        assert headers == {'Scope': 'workspace'}
        endpoint = urlsplit(url).path
        calls.append((method, endpoint, json))
        if endpoint.endswith('/claim-next') or (method == 'GET' and rejected_at == 'heartbeat'):
            return Response(200, {'task': task})
        return Response(409, {'detail': 'lease revoked'})

    async def run():
        session = Mock(request=request)
        claimed = await symphony._claim_next(session)
        assert claimed == {**task, '_tracker_scope': scope}
        await symphony._run_claimed_task(session, claimed)

    asyncio.run(run())
    assert calls[0][2]['channel'] == 'symphony'
    if rejected_at == 'heartbeat':
        assert calls[0][2]['worker_id'] == calls[2][2]['worker_id'] == symphony._worker_id()
        assert calls[2][2]['claim_token'] == 'test-lease'
    else:
        assert len(calls) == 2
    projected = materialize.call_args.args[0]
    assert projected['status'] == 'cancelled'
    assert projected['error_summary'].endswith('lease revoked')
