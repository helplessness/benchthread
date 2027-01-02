from concurrent.futures import ThreadPoolExecutor
import json

import pytest

from tcode_agent.runtime import async_resume
from tcode_agent.session.manager import Session
from tcode_agent.types import Message


def test_registry_keeps_local_worker_traffic_off_system_proxies(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from tcode_agent.plugins import async_targets

    # A desktop can inherit the OS proxy even without an HTTP_PROXY variable.
    seen = []

    class Client:
        def __init__(self, *, timeout, follow_redirects, trust_env):
            assert not follow_redirects
            seen.append(trust_env)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            pass

        async def request(self, method, url, **kwargs):
            assert url.endswith("/api/v1/target-registrations")
            return SimpleNamespace(is_error=False, json=lambda: {"servers": []})

    monkeypatch.setattr(async_targets.httpx, "AsyncClient", Client)
    monkeypatch.setenv("TMCP_TARGET_REGISTRY_TOKEN", "test-registry")
    monkeypatch.delenv("TCODE_DESKTOP_PAUSE_REMOTE_SERVICES", raising=False)
    for host in ("127.0.0.1", "localhost", "[::1]", "127.0.0.1.example.test", "service.example.test"):
        monkeypatch.setenv("TCODE_PLUGIN_JOB_PROTOCOL_URL", f"http://{host}:10121")
        asyncio.run(async_targets.gateway("GET", "/api/v1/target-registrations"))
    assert seen == [False, False, False, True, True]


def test_review_without_a_model_stops_before_dispatch(tmp_path, monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock
    from tcode_agent.providers import factory, subscriptions
    from tcode_agent.server import _shared as shared

    review = {"review_data": {"workdir": str(tmp_path), "session_id": "reviewed"}}
    submit = AsyncMock()
    monkeypatch.setattr(shared, "_enqueue_approved_proxy_review", submit)
    monkeypatch.setattr(shared.SessionManager, "get", AsyncMock(return_value=None))
    monkeypatch.setattr(shared.ServerState, "get_workdir", lambda: str(tmp_path))
    monkeypatch.setattr(shared.ServerState, "get_or_create_session", lambda *a, **kw: {})
    monkeypatch.setattr(factory, "_resolve_provider_selection", lambda **kw: {})
    monkeypatch.setattr(shared.ServerState, "get_or_create_agent", lambda sid: factory.create_provider())

    def resume():
        return asyncio.run(shared._resume_session_after_human_review(review))

    assert resume()["reason"] == "review_model_unavailable"

    def blocked(sid):
        raise subscriptions.SubscriptionBlocked("private account details")

    monkeypatch.setattr(shared.ServerState, "get_or_create_agent", blocked)
    assert resume() == {"started": False, "status": "skipped", "reason": "review_model_unavailable",
                        "session_id": "reviewed"}
    submit.assert_not_awaited()


@pytest.fixture
def completed_session(tmp_path, monkeypatch):
    monkeypatch.setenv("TCODE_WORKDIR", str(tmp_path))
    return Session(id="session", tenant_id="tenant", user_id="user", workspace_id="workspace",
        messages=[Message(id="new-question", role="user", content="unrelated new topic")],
        metadata={"async_completion_events": [{
            "id": "event", "kind": "async_completion", "identifier": "LOCAL-ORIGINAL",
            "status": "completed", "can_continue": True, "job_id": "real-job",
            "target_server": "generic-compute", "target_tool": "compute",
            "task_context": {"message_id": "original-message", "request": "original goal with exact constraints"},
            "result_summary": "original scientific result",
            "result_receipt": {"status": "completed", "validated": True, "rejected_artifact_count": 0},
            "output_path": "outputs/original",
        }]})


def test_sqlite_claim_is_atomic_across_clients_and_connections(completed_session):
    def claim(number):
        try:
            return async_resume.claim_resume(completed_session, "LOCAL-ORIGINAL", f"client-{number}")
        except ValueError as exc:
            return str(exc)
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(claim, range(16)))
    assert sum(isinstance(item, dict) for item in results) == 1
    assert results.count("async_resume_already_claimed") == 15


def test_resume_uses_frozen_origin_and_result_after_hot_history_is_replaced(completed_session):
    from tcode_agent.runtime.async_watcher import _already_delivered

    event = completed_session.metadata["async_completion_events"][0]
    event["delivery_status"] = "delivered"
    event["result_receipt"]["job_id"] = event["job_id"]
    reg = {"job_id": event["job_id"], "session_id": completed_session.id}
    issue = {"state": "Done", "result_summary": event["result_summary"], "workspace": {
        "job_ref": {"job_id": event["job_id"]}, "async_watcher": {"sync_status": "succeeded"},
    }}
    assert _already_delivered(completed_session, event["identifier"], reg, issue)
    assert not _already_delivered(completed_session, event["identifier"], reg, dict(issue, state="Failed"))
    assert not _already_delivered(completed_session, event["identifier"], dict(reg, job_id="other"), issue)
    assert not _already_delivered(completed_session, event["identifier"], reg, dict(issue, result_summary="new"))
    scope = async_resume.claim_resume(completed_session, "LOCAL-ORIGINAL", "restore")
    token = async_resume.active_resume.set(scope)
    try:
        capsule = json.loads(async_resume.resume_context_json())
        assert capsule["task"]["request"] == "original goal with exact constraints"
        assert capsule["result"]["job_id"] == "real-job"
        assert capsule["result"]["output_path"] == "outputs/original"
        assert "unrelated new topic" not in async_resume.resume_context_json()
    finally:
        async_resume.active_resume.reset(token)


def test_same_identifier_in_another_owner_or_session_is_not_blocked(completed_session):
    from copy import deepcopy
    async_resume.claim_resume(completed_session, "LOCAL-ORIGINAL", "first")
    other_owner = deepcopy(completed_session)
    other_owner.user_id = "different-user"
    async_resume.claim_resume(other_owner, "LOCAL-ORIGINAL", "second")
    other_session = deepcopy(completed_session)
    other_session.id = "different-session"
    async_resume.claim_resume(other_session, "LOCAL-ORIGINAL", "third")
