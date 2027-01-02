"""End-to-end goal controls with scoped, local MCP receipts and experiment fixtures."""
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from test_goal_mode import computation as computation, env as env
from tcode_agent.server import goal_api, goal_mode, goal_computation, research_api
from tcode_agent.research.experiment_store import ResearchExperimentStore as Experiments
from tcode_agent.research.topic_store import ResearchTopicStore


URL = '/api/sessions/session/goal'
SCOPE = {'workspace_id': 'workspace'}


def act(client, goal, action, **extra):
    return client.post(URL + '/action', json={**SCOPE, 'goal_id': goal['id'], 'action': action, **extra})


def batch(label='A', **overrides):
    return dict({'request_id': 'request-' + label, 'label': label, 'kind': 'measurement',
                 'metric': '漂移量', 'unit': 'nm', 'conditions': '25 °C', 'method': '仪器 03',
                 'values': [0.13, 0.14, 0.15], 'min_repeats': 3}, **overrides)


def event(key, origin='mine', **extra):
    return dict(identifier=key, session_id='session', origin_request_id=origin, target_server='demo',
                target_tool='echo', status='completed',
                result_receipt=dict(validated=True, status='completed', rejected_artifact_count=0), **extra)


@pytest.mark.parametrize('legacy', [False, True])
def test_disk_restart_recovers_original_job_after_notification_eviction(tmp_path, monkeypatch, legacy):
    """Use the real queue and SQLite session journal, then discard all in-memory session state."""
    from tcode_agent.runtime import async_completion
    from tcode_agent.runtime.shared_tracker import SharedTracker
    from tcode_agent.runtime.task_runtime import TaskRuntimeStore, task_runtime_id_for_external_job
    from tcode_agent.session.manager import SessionManager
    from tcode_agent.server import _shared
    monkeypatch.setenv('TCODE_WORKDIR', str(tmp_path))
    monkeypatch.delenv('TCODE_SHARED_TRACKER_DB_PATH', raising=False)
    monkeypatch.setattr(SessionManager, '_sessions', {})
    monkeypatch.setattr(SessionManager, '_loaded', False)
    monkeypatch.setattr(SessionManager, '_lock', None)
    monkeypatch.setattr(async_completion, 'ASYNC_COMPLETION_EVENT_LIMIT', 1)
    enqueue = AsyncMock()
    monkeypatch.setattr(_shared, '_enqueue_approved_proxy_review', enqueue)
    scope = dict(tenant_id='tenant', user_id='alice', workspace_id='workspace')
    key, task_id, origin = 'LOCAL-restart', 'local-123', 'original-round'
    workdir = str(tmp_path/'workspace')
    claim = dict(status='claimed', max_submissions=1)
    review = dict(id='approval', identifier='REVIEW-original', status='approved',
                  tool_server='demo', tool_name='echo', review_data=dict(
                      **scope, session_id='original', origin_request_id=origin, proxy_source='job_protocol_submit',
                      goal_computation=dict(goal_id='goal', max_submissions=1)))
    if legacy:
        review['resume_result'] = dict(approved_action=dict(identifier=key, id=task_id, status='queued'))
    else:
        claim['reservation'] = dict(identifier=key, task_id=task_id, origin=origin, claimed_at=time.time())
    goal = dict(id='goal', status='needs_input', objective='Check the result', criteria='Show the result',
                updated_at=time.time(), deadline=time.time()+600, steps_per_round=4, run_ids=[origin],
                rounds_used=1, max_rounds=2, computation_reviews={'approval':claim})

    async def run():
        session = await SessionManager.create(session_id='original', workdir=workdir, agent_name='build',
                                              metadata={'goal_mode':goal}, **scope)
        SharedTracker.upsert_review(review, workdir)
        SharedTracker.upsert_issue(dict(id=task_id, identifier=key, state='Done', workspace=scope,
            tool_server='demo', tool_name='echo', resume_data=dict(session_id=session.id, origin_request_id=origin)), workdir)
        # Recovery must not wait forever on an older local runtime projection.
        TaskRuntimeStore.record_event(runtime_id=task_runtime_id_for_external_job(key), runtime_kind='mcp_job',
            external_id=key, status='waiting_external', phase='poll', session_id=session.id, workdir=workdir,
            metadata=dict(owner=scope, origin_request_id=origin))
        for job, request in [(key, origin), ('LOCAL-unrelated', 'another-round')]:
            await async_completion.record_completion_event(session_id=session.id, owner=scope, identifier=job,
                origin_request_id=request, continuation=event(job, delivery_status='delivered'))
        SessionManager.clear_projection_cache()
        restored = await SessionManager.get(session.id, **scope)
        assert restored is not session
        assert [e['identifier'] for e in restored.metadata['async_completion_events']] == ['LOCAL-unrelated']
        service = goal_mode.GoalModeService()
        async def consume(current, state):
            assert current.id == session.id
            assert goal_mode.waiting_state(current) == ''
            assert state['computation_reviews']['approval']['identifier'] == key
            assert state['computation_reviews']['approval']['recovered']
            await goal_mode.change_goal(current.id, scope, state['id'], status='needs_input', rounds_used=2)
        service._round = AsyncMock(side_effect=consume)
        await service.tick()
        await asyncio.gather(*service.tasks.values())
        await service.tick((session.id, 'goal'))
        service._round.assert_awaited_once()
        enqueue.assert_not_awaited()
        SessionManager.clear_projection_cache()
        final = await SessionManager.get(session.id, **scope)
        view = goal_api.goal_response(final, goal_mode.public_goal(final))['goal']
        assert view['rounds_used'] == 2 and view['external_runtime']['unconfirmed'] == 0
        job, = view['external_runtime']['jobs']
        assert job['identifier'] == key and job['validated'] and job['recovered']
        assert 'reservation' not in str(view) and 'job_receipts' not in view
    asyncio.run(run())


@pytest.fixture
def lab(env, tmp_path, monkeypatch):
    from tcode_agent.workflow import WorkflowRunManager, WorkflowStageTemplate, WorkflowTemplate
    from tcode_agent.workflow.executor import validate_and_commit_stage
    session, service, client = env
    owner = dict(tenant_id=session.tenant_id, user_id=session.user_id, workspace_id=session.workspace_id)
    opts = dict(**owner, workdir=str(tmp_path))
    monkeypatch.setenv('TCODE_RESEARCH_ENABLED', '1')
    monkeypatch.setenv('TCODE_RESEARCH_STORE_ROOT', str(tmp_path/'.store'))
    monkeypatch.setenv('TCODE_WORKDIR', str(tmp_path))
    monkeypatch.setattr(research_api, '_workspace_context', lambda r: SimpleNamespace(**owner))
    monkeypatch.setattr(research_api, '_workspace_path', lambda r:str(tmp_path))
    app=FastAPI()
    app.include_router(research_api.router)
    api = TestClient(app)
    project, _ = ResearchTopicStore.ensure_project(title='Instrument repeatability', **opts)
    session.metadata['research_id'] = project.research_id
    hypothesis = Experiments.create_hypothesis(**opts, research_id=project.research_id, statement='校准后漂移量降低')
    hid = hypothesis.hypothesis_id
    Experiments.set_hypothesis_status(hid, 'approved', **opts)
    parent = Experiments.create_experiment(**opts, research_id=project.research_id, hypothesis_id=hid, title='A')
    f = tmp_path/'drift.csv'
    f.write_text('sample,drift_nm\nA,0.13\n')
    stage = WorkflowStageTemplate('optics','Optics','build','agent',validators=[{'type':'files_exist','names':['raw']}])
    template = WorkflowTemplate('instrument-drift-fixture','Calibration','test',stages=[stage])
    run = WorkflowRunManager.create_run_from_template(template=template,session_id=session.id,workdir=tmp_path,metadata=owner)
    WorkflowRunManager.mark_stage_running(run.run_id,stage.stage_id,workdir=tmp_path)
    validate_and_commit_stage(run_id=run.run_id,stage=stage,response='measurements',result_summary='File present',
                              artifact_refs={'raw':f.name},workdir=str(tmp_path),validation_workdir=str(tmp_path))
    frozen = Experiments.update_experiment(parent.experiment_id,**opts,status='completed',decision='retained',workflow_run_id=run.run_id)
    url = f'/api/research/projects/{project.research_id}/experiments'
    body = dict(hypothesis_id=hid, title='repeat', parent_experiment_id=frozen.experiment_id, reason='repeat',
                workflow_run_id='', execution_mode='shared_workspace')
    return SimpleNamespace(api=api, url=url, body=body, f=f, frozen=frozen, opts=opts, session=session, client=client)


def test_approval_pins_round_inputs_even_if_a_new_file_is_selected(computation):
    from tcode_agent.runtime.shared_tracker import SharedTracker
    from tcode_agent.server.goal_research import input_revision
    session, _, client, review, enqueue = computation
    goal = session.metadata['goal_mode']
    review['review_data']['goal_computation']['input_revision'] = input_revision(goal)
    SharedTracker.upsert_review(review, session.workdir)
    assert act(client,goal,'add_batch',batch=batch()).is_success
    assert not asyncio.run(goal_computation.resume_approved_computation(review))['started']
    assert '新版本' in session.metadata['goal_mode']['reason']
    enqueue.assert_not_awaited()
