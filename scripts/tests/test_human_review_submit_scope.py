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
    monkeypatch.setattr(api, "_load_aggregated_human_review_queue", lambda: {"reviews":records})
    monkeypatch.setattr(api, "_human_review_visible_for_request", lambda r, request: r["id"] != "501")
    monkeypatch.setattr(api, "_reconcile_resolved_human_review_runtimes", lambda rows: None)
    page = await api.list_human_review_queue(None, status="pending_review", limit=500)
    assert page["count"] == 500 and page["total"] == 501
    notices = await api.list_human_review_queue(None, notices_only=True)
    assert notices["count"] == notices["total"] == 501
    assert {r["id"] for r in notices["reviews"]} == {str(n) for n in range(501)}
    assert all("tool_args" not in r and "private" not in r["review_data"] for r in notices["reviews"])
