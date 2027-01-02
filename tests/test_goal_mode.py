import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tcode_agent.server import goal_mode, goal_api, native_execution
from tcode_agent.session.manager import SessionManager
from tcode_agent.types import AgentInfo, Message, ToolCall


def test_chat_goal_records_user_request_and_keeps_evidence_validation(env):
    session, _, client = env
    response = client.post('/api/sessions/session/goal', json={'workspace_id': 'workspace', 'objective': '解释蛋白置信度', 'from_chat': True})
    assert response.status_code == 200
    goal = response.json()['goal']
    assert '可核验证据' in goal['criteria']
    assert session.messages[-1].content == '解释蛋白置信度'
    assert session.messages[-1].metadata['goal_id'] == goal['id']


@pytest.fixture
def env(monkeypatch, tmp_path):
    session = SimpleNamespace(id='session', workdir=str(tmp_path), agent_name='build', tenant_id='tenant', user_id='alice', workspace_id='workspace',
                              metadata={}, messages=[])
    async def get(sid, **scope):
        if sid != session.id or any(getattr(session, k, None) != v for k, v in scope.items()): return None
        return session
    async def mutate(sid, callback, **scope):
        value = await get(sid, **scope)
        return callback(value) if value else None
    monkeypatch.setattr(SessionManager, 'get', get)
    monkeypatch.setattr(SessionManager, 'mutate', mutate)
    monkeypatch.setattr(SessionManager, 'list', AsyncMock(return_value=[session]))
    monkeypatch.setattr(SessionManager, 'is_archived_session', lambda s: bool(s.metadata.get('archived')))
    monkeypatch.setattr(goal_mode.TaskRuntimeStore, 'list', lambda **kwargs: [])
    monkeypatch.setattr(goal_api, '_workspace_context_from_request', lambda req, workspace_id: SimpleNamespace(tenant_id='tenant', user_id='alice', workspace_id=workspace_id))
    monkeypatch.setattr(goal_mode.ServerState, 'is_running', lambda sid: False)
    monkeypatch.setattr(goal_mode.ServerState, 'claim_chat_turn', lambda *args: 'accepted')
    monkeypatch.setattr(goal_mode.ServerState, 'finish_chat_turn', lambda *args: True)
    service = goal_mode.GoalModeService()
    monkeypatch.setattr(goal_api, 'goal_service', service)
    monkeypatch.setattr(service, 'start', AsyncMock())
    app = FastAPI(); app.include_router(goal_api.router)
    return session, service, TestClient(app)


def create(client, **extra):
    response = client.post('/api/sessions/session/goal', json={'workspace_id':'workspace', 'objective':'整理蛋白结构分析报告', 'criteria':'结果必须可核对', **extra})
    assert response.status_code == 200, response.text
    return response.json()['goal']


@pytest.fixture
def computation(env, monkeypatch):
    # Import the consumer before temporarily replacing the permission helper.
    # Otherwise a later station test can inherit this fixture's local policy.
    from tcode_agent.mcp import _proxy
    from tcode_agent.runtime.shared_tracker import SharedTracker
    from tcode_agent.server import _shared
    session, service, client = env
    goal = create(client)
    session.metadata['goal_mode'].update(status='needs_input', run_ids=['goal-request'])
    review = SharedTracker.upsert_review(dict(id='review-goal', identifier='REVIEW-GOAL', status='approved',
        tool_server='simple-demo-mcp', tool_name='echo_text', tool_args={'text':'approved text'},
        review_data={'session_id':session.id, 'origin_request_id':'goal-request', 'proxy_source':'job_protocol_submit',
                     'goal_computation':{'goal_id':goal['id'], 'max_submissions':1}}), session.workdir)
    original_enqueue = _shared._enqueue_approved_proxy_review
    async def queue(*args, admission=None, **kwargs):
        if admission is not None:
            async with admission():
                pass
        return {'status':'queued', 'identifier':'LOCAL-TEST'}
    enqueue = AsyncMock(side_effect=queue)
    enqueue.original = original_enqueue
    monkeypatch.setattr(_shared, '_enqueue_approved_proxy_review', enqueue)
    monkeypatch.setattr(goal_mode.ServerState, 'get_or_create_agent', lambda *args, **kwargs: SimpleNamespace(_resolve_permission_action=lambda _: 'allow'))
    monkeypatch.setattr('tcode_agent.mcp.route_permissions.get_agent_allowed_routed_servers', lambda _, target=None: {'simple-demo-mcp'})
    monkeypatch.setattr(_proxy, '_validate_target_args_contract', AsyncMock(return_value=None))
    return session, service, client, review, enqueue


def test_goal_approval_exact_once_even_concurrent_and_replayed(computation):
    from tcode_agent.server.goal_computation import resume_approved_computation
    session, _, _, review, enqueue = computation
    async def run():
        return await asyncio.gather(*(resume_approved_computation(review) for _ in range(3)))
    results = asyncio.run(run())
    assert sum(bool(r['started']) for r in results) == 1
    enqueue.assert_awaited_once()
    assert enqueue.call_args.args[0]['tool_args'] == {'text':'approved text'}
    assert session.metadata['goal_mode']['status'] == 'waiting_external'
    assert session.metadata['goal_mode']['computation_reviews']['review-goal']['max_submissions'] == 1


@pytest.mark.parametrize('change', [
    pytest.param({'status': 'paused'}, id='paused'),
    pytest.param({'status': 'budget_exhausted'}, id='budget_exhausted'),
    pytest.param({'id': 'new-goal'}, id='different-goal'),
    pytest.param({'run_ids': ['new-request']}, id='different-request'),
])
def test_goal_approval_requires_active_goal_budget_and_original_request(computation, change):
    from tcode_agent.server.goal_computation import resume_approved_computation
    session, _, _, review, enqueue = computation
    session.metadata['goal_mode'].update(change)
    assert not asyncio.run(resume_approved_computation(review))['started']
    enqueue.assert_not_awaited()


def test_goal_auto_approval_is_opt_in_bounded_and_does_not_unpause(computation):
    from tcode_agent.server.goal_computation import auto_approve_computation
    from tcode_agent.runtime.shared_tracker import SharedTracker
    session, _, client, review, enqueue = computation
    review.update(status='pending_review'); SharedTracker.upsert_review(review, session.workdir)
    assert not asyncio.run(auto_approve_computation(review, session))
    goal = session.metadata['goal_mode']
    response = client.post('/api/sessions/session/goal/action', json={'workspace_id':'workspace','goal_id':goal['id'],
        'action':'review_policy','auto_approve_reviews':True,'max_auto_computations':1})
    assert response.status_code == 200 and goal['status'] == 'needs_input'
    assert asyncio.run(auto_approve_computation(review, session))
    other = {**review, 'id':'second', 'identifier':'SECOND'}
    SharedTracker.upsert_review(other, session.workdir)
    assert not asyncio.run(auto_approve_computation(other, session))
    assert len(goal['auto_approved_review_ids']) == 1
    goal['status'] = 'paused'; goal['max_auto_computations'] = 3
    assert not asyncio.run(auto_approve_computation(other, session))
    enqueue.assert_not_awaited()


def fake_agent(monkeypatch, session, state='continue', progress='已完成输入检查', next_step='整理结果'):
    info = AgentInfo(name='build', permission={'exec':'ask'})
    agent = SimpleNamespace(agent_info=info, messages=[Message(role='assistant',content='可核对的报告')], provider=object(),
                            _permission_handler=None, _question_handler=None, _agent_event_emitter=None)
    agent.set_permission_handler = lambda v: setattr(agent, '_permission_handler', v)
    agent.set_question_handler = lambda v: setattr(agent, '_question_handler', v)
    agent.set_agent_event_emitter = lambda v: setattr(agent, '_agent_event_emitter', v)
    agent.set_next_user_message_context = lambda **kwargs: setattr(agent, '_next_user_message_metadata', kwargs.get('metadata'))
    monkeypatch.setattr(native_execution, 'open_native_agent', AsyncMock(return_value=(agent, None)))
    async def run(**kwargs):
        agent._goal_checkpoint_callback({'state':state,'progress':progress,'next_step':next_step})
        session.messages = list(agent.messages)
    runner = AsyncMock(side_effect=run)
    monkeypatch.setattr(native_execution, 'run_native_turn', runner)
    return agent, runner, info


@pytest.mark.parametrize('verdict,status,expected',[('pass','SATISFIED','completed'),('partial','WAITING','needs_input')])
def test_completion_requires_existing_validator(env, monkeypatch, verdict, status, expected):
    session, service, client = env
    goal = create(client)
    agent, _, _ = fake_agent(monkeypatch, session, state='complete')
    agent.messages = [
        Message(role='assistant', content='旧目标结果'),
        Message(role='tool', content='旧目标失败', tool_calls=[ToolCall(tool_name='old', arguments={}, call_id='old')]),
        Message(role='user', content='第一轮', metadata={'goal_id': goal['id']}),
        Message(role='tool', content='本目标提交回执', tool_calls=[ToolCall(tool_name='submit_job', arguments={}, call_id='current')]),
        Message(role='assistant', content='PAE实际说明'),
        Message(role='user', content='普通问题'),
        Message(role='tool', content='普通结果', tool_calls=[ToolCall(tool_name='ordinary', arguments={}, call_id='ordinary')]),
        Message(role='assistant', content='普通模式结果'),
        Message(role='user', content='第二轮', metadata={'goal_id': goal['id']}),
        Message(role='assistant', content='pLDDT实际说明'),
    ]
    result = SimpleNamespace(verdict=verdict, goal_status=status, to_dict=lambda:{'verdict':verdict,'goal_status':status})
    validation = AsyncMock(return_value=result)
    monkeypatch.setattr('tcode_agent.guard.outcome_guard.validate_outcome', validation)
    asyncio.run(service._round(session, goal))
    validation.assert_awaited_once()
    assert validation.call_args.args[1].acceptance_criteria == ['结果必须可核对\n' + goal_mode.RESEARCH_EVIDENCE_RULE]
    assert validation.call_args.args[1].compatibility_mode == 'native_v2'
    assert validation.call_args.args[1].semantic_validation == 'always'
    assert validation.call_args.args[0] == 'PAE实际说明\n\npLDDT实际说明'
    assert [entry.call_id for entry in validation.call_args.args[2].entries] == ['current']
    assert session.metadata['goal_mode']['status'] == expected


def test_recovery_does_not_repeat_ambiguous_tool(env, monkeypatch):
    session, service, client = env
    create(client)
    session.metadata['goal_mode']['status'] = 'recovering'
    monkeypatch.setattr(goal_mode.TaskRuntimeStore, 'list', lambda **kwargs: [{'runtime_kind':'tool','status':'running'}])
    asyncio.run(service.tick())
    assert session.metadata['goal_mode']['status'] == 'needs_input'
    assert not service.tasks


def test_restart_preserves_progress_and_checks_checkpoint_before_execution(env, monkeypatch):
    session, service, client = env
    create(client)
    session.metadata['goal_mode'].update(status='running', rounds_used=2, progress='已有报告草稿')
    session.metadata['active_turn'] = {'state':'executing_tools'}
    async def no_poll(): await asyncio.Event().wait()
    monkeypatch.setattr(service, '_poll', no_poll)
    async def scenario():
        await goal_mode.GoalModeService.start(service)
        assert session.metadata['goal_mode']['status'] == 'recovering'
        await service.tick()
        assert session.metadata['goal_mode']['status'] == 'needs_input'
        assert session.metadata['goal_mode']['progress'] == '已有报告草稿'
        assert session.metadata['goal_mode']['rounds_used'] == 2
        await service.stop()
    asyncio.run(scenario())
