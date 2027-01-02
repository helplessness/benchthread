"""A desktop account has no second task submission or cancellation path."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException


def test_local_job_viewer_is_read_only_and_owner_bound(home, monkeypatch):
    from tcode_agent.server import mcp_apps_api as apps, managed_job_protocol as gateway
    from tcode_agent.runtime.shared_tracker import SharedTracker

    owner = dict(tenant_id="local", user_id="owner", workspace_id="ws")
    session = SimpleNamespace(id="sid", workdir=home, metadata={"workspace_generation": 2}, **owner)
    task = dict(status="completed", session_id="sid", execution_channel="bridge",
                workspace=dict(workspace_generation=2, **owner),
                job_ref={"job_id": "job", "broker": "tcode-local", "job_token": "fixture"})
    monkeypatch.setattr(apps, "_owned_session", AsyncMock(return_value=session))
    monkeypatch.setattr(SharedTracker, "get_task", lambda **kwargs: task)
    monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1")
    monkeypatch.setenv("TCODE_DESKTOP_SINGLE_USER", "1")
    request = SimpleNamespace(headers={})
    body = apps.JobAppBody(session_id=session.id, identifier="LOCAL-result", resource_uri="ui://fixture/view")
    def blocked():
        with pytest.raises(HTTPException) as error:
            asyncio.run(apps.access_job_app(body, request))
        assert error.value.status_code == 404

    blocked()  # No built-in gateway.
    monkeypatch.setenv(gateway.LOCAL_URL, "http://127.0.0.1:1/mcp")
    with pytest.raises(HTTPException):  # No general MCP App access.
        apps._enabled()
    assert asyncio.run(apps.access_job_app(body.model_copy(update={"probe": True}), request)) == {"block": None}
    for field, value in (("status", "running"), ("session_id", "other"), ("execution_channel", "direct"),
                         ("workspace", dict(owner, workspace_generation=1)), ("workspace", dict(owner, user_id="other")),
                         ("job_ref", {})):
        with monkeypatch.context() as context:
            context.setitem(task, field, value)
            blocked()
    with monkeypatch.context() as context:
        context.setitem(task, "workspace", owner)
        context.setattr(session, "metadata", {})
        blocked()
    monkeypatch.setenv("TCODE_MCP_APPS_ENABLED", "0")
    blocked()
