"""A desktop account has no second task submission or cancellation path."""

import asyncio

import pytest
from fastapi import Response
from pydantic import ValidationError

from tcode_agent.server import desktop_compute as api


@pytest.mark.parametrize("action", [
    "submit", "targets", "request", "reconcile", "detail", "events", "artifacts",
    "cancel", "jobs", "decision", "origin",
])
def test_local_session_cannot_use_site_job_actions(action):
    with pytest.raises(ValidationError):
        api.Operation(action=action)
    assert not hasattr(api, "_submit")


def test_link_lookup_has_no_forwarding_or_task_body():
    for field in ("instruction", "task", "decision", "operation", "follow_up", "after"):
        with pytest.raises(ValidationError):
            api.Operation(action="sites", **{field: "x"})


def test_compute_links_only_use_the_existing_user_binding(monkeypatch):
    window = object()
    monkeypatch.setattr(api.desktop_drafts, "trusted_window", lambda w: w is window)
    monkeypatch.setattr(api, "require_current_user", lambda w: object())
    monkeypatch.setattr(api.site, "available", lambda: False)
    monkeypatch.setattr(api.site, "call", lambda *args, **kw: pytest.fail("unexpected site request"))
    result = asyncio.run(api.desktop_compute(api.Operation(action="sites"), window, Response()))
    assert result == {"sites": []}
    assert next(r.endpoint for r in api.router.routes if r.path == "/compute") is api.desktop_compute
