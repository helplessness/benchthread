import pytest
from fastapi import HTTPException
from starlette.requests import Request

from tcode_agent.server import human_review_api as api
from tcode_agent.server.auth import CurrentUserContext
from tcode_agent.server.schemas import HumanReviewSubmitRequest
from tcode_agent.server.state import ServerState
from tcode_agent.session.manager import Session, SessionManager


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_submit_is_discoverable_only_in_the_owning_session_workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("TCODE_ENTERPRISE_MODE", "1")
    monkeypatch.setenv("TCODE_USER_WORKDIRS_ROOT", str(tmp_path / "workdirs"))
    monkeypatch.setattr(ServerState, "get_workdir", lambda: str(tmp_path))
    monkeypatch.setattr(ServerState, "sessions", {})
    monkeypatch.setattr(api, "_load_human_review_config", lambda: {"enabled": True})
    monkeypatch.setattr(SessionManager, "_loaded", True)
    sessions = {}
    monkeypatch.setattr(SessionManager, "_sessions", sessions)
    for user in ("alice", "bob"):
        path = tmp_path / "workdirs" / "tenant" / user / "lab"
        path.mkdir(parents=True)
        sessions[user] = Session(id=user, tenant_id="tenant", user_id=user, workspace_id="lab", workdir=str(path))

    def caller(user):
        req = Request({"type": "http", "headers": [], "query_string": b""})
        req.state.current_user = CurrentUserContext(user, "tenant", "")
        return req

    def payload(**data):
        return HumanReviewSubmitRequest(tool_server="demo", tool_name="echo_file", tool_args={}, review_data=data)

    alice, bob = caller("alice"), caller("bob")
    for data, status in [
        ({}, 422), ({"session_id": "unknown"}, 404), ({"session_id": "bob"}, 404),
        ({"session_id": "alice", "store_workdir": sessions["bob"].workdir}, 409),
        ({"session_id": "alice", "workspace": {"session_id": "bob"}}, 409),
        ({"session_id": "alice", "workdir_name": "other"}, 409),
        ({"session_id": "alice", "workspace": {"context_file": str(tmp_path / "outside.json")}}, 409),
        ({"session_id": "alice", "parent_session_id": "bob"}, 409),
    ]:
        with pytest.raises(HTTPException) as exc:
            await api.submit_human_review(payload(**data), alice)
        assert exc.value.status_code == status
    assert (await api.list_human_review_queue(alice))["count"] == 0
    receipt = await api.submit_human_review(payload(session_id="alice"), alice)
    review, = (await api.list_human_review_queue(alice))["reviews"]
    assert review["id"] == receipt["id"]
    assert review["review_data"]["store_workdir"] == sessions["alice"].workdir
    assert review["review_data"]["workspace"]["session_id"] == "alice"
    assert (await api.list_human_review_queue(bob))["count"] == 0


@pytest.mark.anyio
async def test_all_pending_notices_are_compact_scoped_and_not_limited_to_500(monkeypatch):
    records = [dict(id=str(n), tool_args={"private":"value"}, status="pending_review",
                    review_data={"session_id":str(n), "private":"value"}) for n in range(502)]
    records.append(dict(id="done",status="approved"))
    records[0]["reason"] = "  核对章节数  \n不需要在列表展示的附注"
    records[1]["reason"] = "文" * 240
    records[2]["reason"] = {"private": "do not serialize"}
    monkeypatch.setattr(api, "_load_aggregated_human_review_queue", lambda: {"reviews":records})
    monkeypatch.setattr(api, "_human_review_visible_for_request", lambda r, request: r["id"] != "501")
    monkeypatch.setattr(api, "_reconcile_resolved_human_review_runtimes", lambda rows: None)
    page = await api.list_human_review_queue(None, status="pending_review", limit=500)
    assert page["count"] == 500 and page["total"] == 501
    notices = await api.list_human_review_queue(None, notices_only=True)
    assert notices["count"] == notices["total"] == 501
    reasons = {r["id"]: r["reason"] for r in notices["reviews"]}
    assert reasons["0"] == "核对章节数"
    assert reasons["1"] == "文" * 96
    assert reasons["2"] == ""
    assert {r["id"] for r in notices["reviews"]} == {str(n) for n in range(501)}
    assert all("tool_args" not in r and "private" not in r["review_data"] for r in notices["reviews"])


@pytest.mark.anyio
async def test_desktop_async_checks_review_before_any_upload_or_queue(tmp_path, monkeypatch):
    import json
    from unittest.mock import AsyncMock, Mock

    from tcode_agent.mcp import _proxy, _review, _utils, artifact_boundary
    from tcode_agent.tools.base import ToolContext

    workdir = tmp_path / "workdirs" / "tenant" / "alice" / "lab"
    workdir.mkdir(parents=True)
    config = tmp_path / "review.json"
    config.write_text(json.dumps({
        "enabled": True,
        "required_review_tools": {"fixture": {"tools": ["compute"],
            "auto_review_conditions": {"count": {"operator": "gt", "value": 10}}}},
        "auto_review_rules": {"user_request_keywords": {"enabled": True, "keywords": ["审核"]}},
    }))
    monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1")
    monkeypatch.setenv("TCODE_TRACKER_API_BASE", "http://127.0.0.1:12345")
    monkeypatch.setenv("TCODE_HUMAN_REVIEW_API_BASE", "http://127.0.0.1:12345")
    monkeypatch.setenv("TCODE_USER_WORKDIRS_ROOT", str(tmp_path / "workdirs"))
    monkeypatch.setenv("HUMAN_REVIEW_ENABLED", "true")
    monkeypatch.setenv("HUMAN_REVIEW_CONFIG_PATH", str(config))
    monkeypatch.setattr(ServerState, "get_workdir", lambda: str(tmp_path))
    approvals = Mock(return_value={"identifier":"old-approved"})
    monkeypatch.setattr(api, "_has_approved_review_for_call", approvals)
    http = Mock(side_effect=AssertionError("desktop uses scoped evaluation, not loopback HTTP"))
    monkeypatch.setattr(_utils.aiohttp, "ClientSession", http)
    review = AsyncMock(return_value={"identifier": "REVIEW-test", "status": "pending_review"})
    upload = AsyncMock(side_effect=AssertionError("must not upload before review"))
    monkeypatch.setattr(_review, "enqueue_human_review_issue", review)
    monkeypatch.setattr(artifact_boundary, "prepare_mcp_artifact_arguments", upload)
    ctx = ToolContext(session_id="test", message_id="test", agent="build", abort=None,
                      extra={"workdir": str(workdir), "tenant_id": "tenant", "user_id": "alice", "workspace_id": "lab"})

    async def submit():
        return await _proxy._submit_authorized_job(None, ctx, "fixture", "compute", "fixture",
                                                  {"input_config": {"count": 9}}, "", "notify")

    from types import SimpleNamespace
    ctx.messages = [SimpleNamespace(role="user", content="请先审核"),
                    SimpleNamespace(role="user", content="内部回传", metadata={"internal": True})]
    result = await submit()
    assert result.metadata["human_review_required"] is True
    assert review.call_args.kwargs["review_check"]["trigger"] == "user_keyword_match"
    approvals.assert_not_called()
    upload.assert_not_awaited()
    http.assert_not_called()
    ctx.messages.append(SimpleNamespace(role="user", content="普通请求"))
    normal = await _utils._check_human_review_required("fixture", "compute", {"input_config":{"count": 9}},
                                                     context=ctx, async_admission=True)
    assert normal == {"requires_review": False, "reason": "no_review_required"}
    threshold = await _utils._check_human_review_required("fixture", "compute", {"input_config":{"count": 11}},
                                                        context=ctx, async_admission=True)
    assert threshold["requires_review"] is True
    config.write_text("malformed")
    blocked = await submit()
    assert blocked.metadata["submission_state"] == "submission_not_sent"
    assert review.await_count == 1
    upload.assert_not_awaited()

    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    @asynccontextmanager
    async def forbidden(*args, **kwargs):
        assert kwargs["allow_redirects"] is False
        yield SimpleNamespace(status=403)

    @asynccontextmanager
    async def external():
        yield SimpleNamespace(post=forbidden)

    monkeypatch.setenv("TCODE_HUMAN_REVIEW_API_BASE", "http://127.0.0.1:12346")
    monkeypatch.setattr(_utils.aiohttp, "ClientSession", external)
    assert (await submit()).metadata["submission_state"] == "submission_not_sent"
    assert review.await_count == 1
    upload.assert_not_awaited()
