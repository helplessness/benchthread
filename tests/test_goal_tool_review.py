"""Native goal review integration; all execution bodies remain mocked."""
import asyncio
from copy import deepcopy

import pytest

from test_goal_mode import create, env as env
from tcode_agent.server import goal_tool_review as bridge, goal_mode
from tcode_agent.harness.policy import ToolPolicyDecision
from tcode_agent.runtime.shared_tracker import SharedTracker
from tcode_agent.tools.base import ToolContext
from tcode_agent.tools.capabilities import get_tool_capability
from tcode_agent.types import ToolCall


@pytest.fixture
def setup(env, monkeypatch):
    session, service, client = env
    goal = create(client)
    session.metadata['goal_mode'].update(status='running', run_ids=['origin', 'current'], rounds_used=1)
    context = ToolContext(session.id, 'message', 'build', asyncio.Event(),
                          extra={'workdir': session.workdir, 'control_workdir': session.workdir,
                                 'request_id': 'current', '__goal_checkpoint__': lambda p: None})
    call = ToolCall('exec', 'call', {'command': 'read fixture and write derived file'})
    policy = ToolPolicyDecision(action='deny', source='goal-authorization',
                                capability=get_tool_capability('exec'),
                                metadata={'goal_action_confirmation_required': True})
    review = dict(id='native-review', identifier='REVIEW-NATIVE', status='approved',
                  tool_server='tcode-native', tool_name='exec', tool_args=deepcopy(call.arguments),
                  review_data={'session_id': session.id, **goal_mode.owner(session),
                               'origin_request_id': 'origin', 'proxy_source': 'goal_tool_execution',
                               'goal_tool_execution': {'goal_id': goal['id'], 'max_executions': 1}})
    return session, context, call, policy, review


def save(session, review):
    return SharedTracker.upsert_review(review, session.workdir)


def test_desktop_mandatory_goal_review_is_scoped_even_without_optional_filters(setup, monkeypatch, tmp_path):
    from types import SimpleNamespace

    def invoke(context, call, policy):
        return asyncio.run(bridge.review_tool_call(call, context, policy, native_sandbox_tools={"exec"}))

    from fastapi import HTTPException
    from tcode_agent.server import human_review_api as api
    from tcode_agent.server.schemas import HumanReviewSubmitRequest
    from tcode_agent.mcp import _review

    session, context, call, policy, _ = setup
    session.parent_id = ""
    root = tmp_path / "workdirs" / session.tenant_id / session.user_id / session.workspace_id
    root.mkdir(parents=True)
    session.workdir = str(root)
    context.extra.update(goal_mode.owner(session), workdir=str(root), control_workdir=str(root))
    monkeypatch.setenv("TCODE_WORKDIR", str(tmp_path))
    monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1")
    monkeypatch.setenv("TCODE_TRACKER_API_BASE", "http://127.0.0.1:38924")
    monkeypatch.delenv("TCODE_HUMAN_REVIEW_API_BASE", raising=False)
    monkeypatch.delenv("TCODE_WEB_SELF_BASE", raising=False)
    monkeypatch.setattr(_review.aiohttp, "ClientSession", lambda: pytest.fail("desktop posted a local review"))
    monkeypatch.setattr(api, "_load_human_review_config", lambda: {"enabled": False})
    monkeypatch.setattr(api, "_resolve_workdir_from_name_or_path", lambda **kw: session.workdir)
    monkeypatch.setattr(api, "_find_human_review_store_for_update", lambda **kw: None)
    result = invoke(context, call, policy)
    assert result.metadata["human_review_required"]
    stored, = SharedTracker.load_review_store(str(root), status="pending_review")["reviews"]
    assert stored["review_data"]["session_id"] == session.id and stored["tool_args"] == call.arguments
    assert invoke(context, call, policy).metadata["id"] == stored["id"]
    assert len(SharedTracker.load_review_store(str(root))["reviews"]) == 1
    request = HumanReviewSubmitRequest(tool_server="tcode-native", tool_name="exec",
                                       tool_args=call.arguments, review_data=stored["review_data"])
    owner = SimpleNamespace(**goal_mode.owner(session))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(api._submit_scoped_review(request, owner))
    assert exc.value.status_code == 400
    request.review_data["origin_request_id"] = "unrelated-goal-run"
    with pytest.raises(HTTPException) as exc:
        asyncio.run(api._submit_scoped_review(request, owner, internal_goal=True))
    assert exc.value.status_code == 409
    grant = {"goal_id": session.metadata["goal_mode"]["id"], "max_submissions": 1}
    async def queue():
        return await _review.enqueue_human_review_issue(
            server_name="test-counter", tool_name="sum", args={"numbers": [10, 12]}, context=context,
            review_check={"trigger": "goal_computation_request"},
            review_data_extra={"proxy_source": "job_protocol_submit", "goal_computation": grant})
    issue = asyncio.run(queue())
    queued = SharedTracker.get_review(review_id=issue["id"], workdir=str(root))
    assert queued["status"] == "pending_review" and queued["review_data"]["goal_computation"] == grant
    for limit in (0, 2, True):
        grant["max_submissions"] = limit
        with pytest.raises(HTTPException) as exc:
            asyncio.run(queue())
        assert exc.value.status_code == 409
    assert len(SharedTracker.load_review_store(str(root))["reviews"]) == 2
    with pytest.raises(RuntimeError, match="归属"):
        context.extra["user_id"] = "different-owner"
        asyncio.run(_review.enqueue_human_review_issue(server_name="tcode-native", tool_name="exec",
            args=call.arguments, context=context, review_check={"trigger":"goal_tool_execution"}))


def test_approved_exact_arguments_claim_once_and_keep_sandbox(setup):
    session, context, call, policy, review = setup
    save(session, review)
    from dataclasses import replace
    from types import SimpleNamespace
    sandbox = SimpleNamespace(run_in_sandbox=True)
    policy = replace(policy, sandbox_decision=sandbox)
    result = asyncio.run(bridge.review_tool_call(call, context, policy, native_sandbox_tools=set()))
    assert result.action == 'route_sandbox' and result.sandbox_decision is sandbox
    assert result.source == 'goal-human-review'
    assert session.metadata['goal_mode']['tool_review_executions'][review['id']]['status'] == 'claimed'
    assert bridge.approval_context(session, session.metadata['goal_mode']) == '[]'
    # An ambiguous/crashed tool body cannot consume this approval again.
    assert not bridge.approved_actions(session, session.metadata['goal_mode'])
