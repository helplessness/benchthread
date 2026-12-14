"""Native goal review integration; all execution bodies remain mocked."""
import asyncio
import time
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from test_goal_mode import env, create
from test_tool_execution_safety import executor_for_test
from tcode_agent.server import goal_tool_review as bridge, _shared, goal_mode
from tcode_agent.harness.policy import ToolPolicyDecision
from tcode_agent.runtime.shared_tracker import SharedTracker
from tcode_agent.tools.base import ToolContext
from tcode_agent.tools.registry import ToolRegistry
from tcode_agent.tools.capabilities import get_tool_capability
from tcode_agent.types import ToolCall, ToolResult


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


def invoke(context, call, policy):
    return asyncio.run(bridge.review_tool_call(call, context, policy, native_sandbox_tools={'exec'}))


def test_pending_review_does_not_execute_and_reuses_queue(setup, monkeypatch):
    session, context, call, policy, review = setup
    review['status'] = 'pending_review'
    save(session, review)
    enqueue = AsyncMock(side_effect=AssertionError('must reuse pending review'))
    monkeypatch.setattr('tcode_agent.mcp._review.enqueue_human_review_issue', enqueue)
    for _ in range(2):
        result = invoke(context, call, policy)
        assert isinstance(result, ToolResult) and not result.error
        assert result.metadata['human_review_required'] and result.metadata['should_end_turn']
        assert result.metadata['id'] == review['id']
    assert not session.metadata['goal_mode'].get('tool_review_executions')


def test_new_review_is_goal_and_owner_bound(setup, monkeypatch):
    session, context, call, policy, _ = setup
    enqueue = AsyncMock(return_value={'id': 'new', 'identifier': 'REVIEW-NEW'})
    monkeypatch.setattr('tcode_agent.mcp._review.enqueue_human_review_issue', enqueue)
    result = invoke(context, call, policy)
    kwargs = enqueue.call_args.kwargs
    assert result.metadata['human_review_required']
    assert kwargs['args'] == call.arguments and kwargs['server_name'] == 'tcode-native'
    data = kwargs['review_data_extra']
    assert data['goal_tool_execution'] == {'goal_id': session.metadata['goal_mode']['id'], 'max_executions': 1}
    assert data['origin_request_id'] == 'current'
    assert all(data[key] == value for key, value in goal_mode.owner(session).items())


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


@pytest.mark.parametrize('change', ['arguments', 'bool_alias', 'owner', 'goal', 'request', 'empty_request', 'rejected', 'tool', 'revision'])
def test_changed_or_unapproved_actions_need_new_review(setup, monkeypatch, change):
    session, context, call, policy, review = setup
    if change == 'arguments': review['tool_args']['command'] = 'different command'
    if change == 'bool_alias':
        review['tool_args'] = {'flag': True}; call.arguments = {'flag': 1}
    if change == 'owner': review['review_data']['workspace_id'] = 'other-workspace'
    if change == 'goal': review['review_data']['goal_tool_execution']['goal_id'] = 'old-goal'
    if change == 'request': review['review_data']['origin_request_id'] = 'ordinary-request'
    if change == 'empty_request': review['review_data']['origin_request_id'] = ''
    if change == 'rejected': review['status'] = 'rejected'
    if change == 'tool': review['tool_name'] = 'process'
    if change == 'revision': review['execution_disposition'] = 'revise_before_execute'
    save(session, review)
    monkeypatch.setattr('tcode_agent.mcp._review.enqueue_human_review_issue', AsyncMock(return_value={'id': 'new'}))
    result = invoke(context, call, policy)
    assert isinstance(result, ToolResult) and result.metadata['id'] == 'new'
    assert not session.metadata['goal_mode'].get('tool_review_executions')


@pytest.mark.parametrize('status', ['paused', 'stopped', 'completed', 'budget_exhausted'])
def test_approval_cannot_bypass_inactive_goal(setup, status):
    session, context, call, policy, review = setup
    save(session, review)
    session.metadata['goal_mode']['status'] = status
    result = asyncio.run(_shared._resume_session_after_human_review(review))
    assert result['reason'] == 'goal_not_active'
    assert session.metadata['goal_mode']['status'] == status
    assert invoke(context, call, policy) is policy


def test_resume_restored_approval_preserves_budget_and_only_claims_on_execution(setup):
    session, context, call, policy, review = setup
    save(session, review)
    session.metadata['goal_mode']['status'] = 'needs_input'
    before = deepcopy(session.metadata['goal_mode'])
    session.metadata = deepcopy(session.metadata)  # Restarted/session reloaded.
    asyncio.run(bridge.dispatch_reviews(session))
    goal = session.metadata['goal_mode']
    assert goal['status'] == 'ready' and goal['deadline'] == before['deadline']
    assert goal['rounds_used'] == before['rounds_used'] and goal['max_rounds'] == before['max_rounds']
    assert not goal.get('tool_review_executions')
    assert 'read fixture' in bridge.approval_context(session, goal)
    goal['status'] = 'running'
    assert invoke(context, call, policy).source == 'goal-human-review'


@pytest.mark.parametrize('action', ['approve', 'pause', 'stop'])
def test_review_wait_survives_next_day_without_spending_time(setup, monkeypatch, action):
    session, context, call, policy, review = setup
    goal = session.metadata['goal_mode']
    t = [goal['deadline'] - 20]
    monkeypatch.setattr(goal_mode, 'time', SimpleNamespace(time=lambda: t[0]))
    save(session, {**review, 'status': 'pending_review'})
    scope = goal_mode.owner(session)
    def transition(status):
        return asyncio.run(goal_mode.change_goal(session.id, scope, goal['id'], status=status))
    assert transition('needs_input')['review_wait_started_at'] == t[0]
    session.metadata = deepcopy(session.metadata)  # Reloaded after a restart.
    t[0] += 86400
    assert transition('needs_input')['review_wait_started_at'] == t[0] - 86400
    if action != 'approve':
        transition('paused' if action == 'pause' else 'stopped')
    save(session, review)
    result = asyncio.run(bridge.resume_review(review))
    new = session.metadata['goal_mode']
    assert new['deadline'] == t[0] + 20 and 'review_wait_started_at' not in new
    assert new['rounds_used'] == goal['rounds_used']
    assert result['status'] == ('queued' if action == 'approve' else 'skipped')
    assert new['status'] == {'approve':'ready', 'pause':'paused', 'stop':'stopped'}[action]
    assert not SharedTracker.get_review(review_id=review['id'], workdir=session.workdir)['resume_result']


def test_question_or_other_goal_review_does_not_stop_clock(setup):
    session, *_, review = setup
    review['review_data']['goal_tool_execution']['goal_id'] = 'different-goal'
    save(session, {**review, 'status': 'pending_review'})
    goal = session.metadata['goal_mode']
    updated = asyncio.run(goal_mode.change_goal(session.id, goal_mode.owner(session), goal['id'], status='needs_input'))
    assert 'review_wait_started_at' not in updated and updated['deadline'] == goal['deadline']


@pytest.mark.parametrize('limit', ['time', 'rounds'])
def test_approval_never_extends_budget(setup, limit):
    session, context, call, policy, review = setup
    save(session, review)
    goal = session.metadata['goal_mode']
    if limit == 'time': goal['deadline'] = time.time() - 1
    else: goal['rounds_used'] = goal['max_rounds']
    response = asyncio.run(bridge.resume_review(review))
    assert response['reason'] == 'goal_budget_exhausted' and goal['status'] == 'budget_exhausted'
    assert invoke(context, call, policy) is policy


def test_feedback_revises_without_execution_grant(setup):
    session, context, call, policy, review = setup
    review.update(execution_disposition='revise_before_execute', resume_instruction='只读，不写文件')
    save(session, review)
    session.metadata['goal_mode']['status'] = 'needs_input'
    asyncio.run(bridge.dispatch_reviews(session))
    goal = session.metadata['goal_mode']
    assert goal['status'] == 'ready' and goal['guidance'] == ['只读，不写文件']
    assert bridge.approval_context(session, goal) == '[]'


@pytest.mark.parametrize('source', ['permission', 'biosafety-policy', 'sandbox-policy', 'execution-profile', 'user-request-constraint'])
def test_hard_denials_never_create_or_consume_approval(setup, source):
    session, context, call, _, review = setup
    save(session, review)
    policy = ToolPolicyDecision(action='deny', source=source)
    assert invoke(context, call, policy) is policy
    assert not session.metadata['goal_mode'].get('tool_review_executions')


def test_normal_mode_ignores_goal_grants_and_keeps_permission_policy(setup):
    session, context, call, _, review = setup
    save(session, review)
    context.extra.pop('__goal_checkpoint__')
    policy = ToolPolicyDecision(action='ask', source='permission')
    assert invoke(context, call, policy) is policy
    assert not session.metadata['goal_mode'].get('tool_review_executions')


@pytest.mark.parametrize('name', ['task', 'workflow_run', 'assign_task', 'skill_install', 'computer', 'browser'])
def test_review_does_not_expand_execution_to_orchestration_or_other_high_risk_tools(setup, name):
    session, context, call, _, review = setup
    call.tool_name = name
    review['tool_name'] = name
    save(session, review)
    policy = ToolPolicyDecision(action='deny', source='goal-authorization', capability=get_tool_capability(name))
    assert invoke(context, call, policy) is policy
    assert not session.metadata['goal_mode'].get('tool_review_executions')


def test_old_round_cannot_consume_approval_in_new_round(setup):
    session, context, call, policy, review = setup
    save(session, review)
    context.extra['request_id'] = 'origin'
    assert invoke(context, call, policy) is policy
    assert not session.metadata['goal_mode'].get('tool_review_executions')


def test_rejection_does_not_resume_or_grant_execution(setup):
    session, context, call, policy, review = setup
    review['status'] = 'rejected'
    save(session, review)
    session.metadata['goal_mode']['status'] = 'needs_input'
    result = asyncio.run(_shared._resume_session_after_human_review(review, decision='rejected'))
    assert result['reason'] == 'not_approved'
    assert session.metadata['goal_mode']['status'] == 'needs_input'
    assert not bridge.approved_actions(session, session.metadata['goal_mode'])


def test_approval_during_live_round_is_deferred_without_handler_changes(setup, monkeypatch):
    session, _, _, _, review = setup
    save(session, review)
    monkeypatch.setattr(goal_mode.ServerState, 'is_running', lambda sid: True)
    result = asyncio.run(bridge.resume_review(review))
    assert result['reason'] == 'waiting_for_goal_round'
    assert session.metadata['goal_mode']['status'] == 'running'


def test_parallel_replays_only_consume_one_execution(setup, monkeypatch):
    session, context, call, policy, review = setup
    save(session, review)
    monkeypatch.setattr('tcode_agent.mcp._review.enqueue_human_review_issue', AsyncMock(return_value={'id': 'new'}))
    async def run():
        return await asyncio.gather(*(bridge.review_tool_call(call, context, policy, native_sandbox_tools={'exec'}) for _ in range(2)))
    results = asyncio.run(run())
    assert sum(isinstance(result, ToolPolicyDecision) and result.action == 'allow' for result in results) == 1
    assert sum(isinstance(result, ToolResult) and result.metadata['human_review_required'] for result in results) == 1


@pytest.mark.parametrize('state', ['completed', 'failed', 'cancelled'])
def test_execution_truth_is_recorded_without_releasing_approval(setup, state):
    session, context, call, policy, review = setup
    save(session, review)
    granted = invoke(context, call, policy)
    call.metadata = {'policy': {'goal_review_id': granted.metadata['goal_review_id']}}
    # Completion after Pause records facts but must not resume the goal.
    session.metadata['goal_mode']['status'] = 'paused'
    result = ToolResult(title='local operation', output='', error='sandbox unavailable' if state == 'failed' else None,
                        metadata={'status': state})
    asyncio.run(bridge.finish_review(call, result, context))
    row = SharedTracker.get_review(review_id=review['id'], workdir=session.workdir)
    assert row['resume_result']['native_tool_status'] == state
    goal = session.metadata['goal_mode']
    assert goal['status'] == 'paused' and goal['tool_review_executions'][review['id']]['status'] == state
    assert not bridge.approved_actions(session, goal)


@pytest.mark.anyio
@pytest.mark.parametrize('approved', [False, True])
async def test_real_executor_distinguishes_pending_review_from_actual_tool_entry(setup, monkeypatch, tmp_path, approved):
    session, _, call, _, review = setup
    executor, context = executor_for_test(monkeypatch, tmp_path)
    context.session_id = session.id
    context.extra.update(__goal_checkpoint__=lambda p: None, request_id='current')
    from tcode_agent.tools.builtin.exec import ExecTool
    tool = ExecTool()
    def row():
        return SharedTracker.get_review(review_id=review['id'], workdir=session.workdir)
    if approved:
        save(session, {**review, 'resume_status': 'queued'})
        assert row()['resume_status'] == 'queued' and not row()['resume_result']
    async def read_fixture(*_):
        assert approved and row()['resume_status'] == 'running'
        assert row()['resume_result'] == {'native_tool_status': 'running', 'started': True}
        return ToolResult(title='fixture read', output='verified')
    body = AsyncMock(side_effect=read_fixture)
    monkeypatch.setattr(tool, 'execute', body)
    monkeypatch.setattr(ToolRegistry, 'get', classmethod(lambda cls, name: tool if name == 'exec' else None))
    monkeypatch.setattr('tcode_agent.mcp._review.enqueue_human_review_issue', AsyncMock(return_value={'id': 'new'}))
    result = await executor.execute(call)
    assert not result.error
    if approved:
        body.assert_awaited_once()
        assert result.output == 'verified'
    else:
        body.assert_not_awaited()
        assert result.metadata['human_review_required']
