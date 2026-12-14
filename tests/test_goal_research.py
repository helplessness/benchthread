"""End-to-end goal controls with scoped, local MCP receipts and experiment fixtures."""
import asyncio
import base64
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from test_goal_mode import computation, create, env, fake_agent
from tcode_agent.server import goal_api, goal_mode, goal_computation, research_api
from tcode_agent.research.experiment_store import ResearchExperimentStore as Experiments
from tcode_agent.research.topic_store import ResearchTopicStore
from tcode_agent.types import Message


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


def test_wait_across_days_has_one_clock_and_never_assumes_data(env, monkeypatch):
    session, service, client = env
    goal = create(client)
    t = [goal['deadline'] - 12]
    clock = SimpleNamespace(time=lambda: t[0])
    for module in [goal_api, goal_mode]:
        monkeypatch.setattr(module, 'time', clock)
    response = act(client, goal, 'wait_data', note='等待第二批读数', data_due_at=t[0]+3600)
    assert response.status_code == 200
    t[0] += 3 * 86400
    session.metadata = deepcopy(session.metadata)
    asyncio.run(service.tick())
    state = session.metadata['goal_mode']
    assert state['status'] == 'waiting_data' and state['rounds_used'] == 0 and not service.tasks
    assert state['deadline'] - goal_mode.goal_budget_clock(state) == 12
    assert act(client, goal, 'guide', note='明天到').json()['goal']['status'] == 'waiting_data'
    assert act(client, goal, 'wait_data', note='有一批尚未到').json()['goal']['data_wait_started_at'] == t[0]-3*86400
    first = act(client, goal, 'add_batch', batch=batch()).json()['goal']
    assert first['status'] == 'waiting_data'
    assert len(act(client, goal, 'add_batch', batch=batch()).json()['goal']['batches']) == 1
    assert act(client, goal, 'add_batch', batch=batch(values=[8])).status_code == 422
    second = batch('B', baseline_id=first['batches'][0]['id'], values=[.11, .12, .13], threshold=.10)
    saved = act(client, goal, 'add_batch', batch=second, continue_after_save=True).json()['goal']
    assert saved['status'] == 'ready' and 'data_wait_started_at' not in saved
    assert saved['deadline'] == t[0]+12 and saved['rounds_used'] == 0
    assert saved['batches'][-1]['meets_threshold'] is False
    assert saved['batches'][-1]['delta'] == -.02
    assert act(client, goal, 'resume').status_code == 409
    assert session.metadata['goal_mode']['deadline'] == saved['deadline']


def test_checkpoint_wait_data_is_durable_until_user_continues(env, monkeypatch):
    session, service, client = env
    goal = create(client)
    _, runner, _ = fake_agent(monkeypatch, session, state='wait_data', next_step='请补充第二批')
    asyncio.run(service._round(session, goal))
    state = session.metadata['goal_mode']
    assert state['status'] == 'waiting_data' and state['data_request'] == '请补充第二批'
    assert state.get('data_wait_started_at')
    asyncio.run(service.tick())
    runner.assert_awaited_once()
    assert not service.tasks
    assert act(client, goal, 'pause').json()['goal']['status'] == 'paused'
    assert 'data_wait_started_at' not in session.metadata['goal_mode']
    assert act(client, goal, 'add_batch', batch=batch()).json()['goal']['status'] == 'paused'
    assert act(client, goal, 'stop').status_code == 200
    assert act(client, goal, 'add_batch', batch=batch('B')).status_code == 409


def test_historical_measurements_are_read_only_and_explicit_without_original_grants(env):
    session, _, client = env
    goal = create(client, from_chat=True, objective='校准历史', auto_approve_reviews=True)
    assert session.title == '校准历史'
    act(client,goal,'wait_data',note='多批读数')
    act(client,goal,'add_batch',batch=batch())
    second = batch('B',baseline_id='batch-request-A',values=[0.10,0.11,0.12])
    act(client,goal,'add_batch',batch=second)
    act(client,goal,'add_batch',batch=batch('C',kind='prediction'))
    act(client,goal,'stop')
    new = create(client,from_chat=True,objective='跟踪读数')
    assert session.title == '校准历史' and not new['auto_approve_reviews']
    assert not new.get('batches') and new['history'][0]['count'] == 3
    address = URL + '/history/' + goal['id']
    assert client.get(address + '-unknown',params=SCOPE).status_code == 404
    previous = client.get(address,params=SCOPE).json()['record']
    assert previous['batches'][1]['delta'] == -.03 and 'auto_approve_reviews' not in previous
    assert act(client,new,'wait_data',note='新数据').status_code == 200
    args = dict(prior_goal_id=goal['id'],prior_batch_id='batch-request-B')
    for _ in range(2):
        response = act(client,new,'reuse_baseline',**args)
        assert response.status_code == 200, response.text
        result = response.json()['goal']
        assert len(result['batches']) == 1 and result['status'] == 'waiting_data' and result['rounds_used'] == 0
        reused = result['batches'][0]
        assert reused['prior_batch_id']=='batch-request-B' and 'delta' not in reused and not reused['baseline_id']
        assert reused['values'] == second['values']
    for invalid in [dict(prior_batch_id='batch-request-C'),dict(prior_goal_id='other'),dict(continue_after_save=True)]:
        assert act(client,new,'reuse_baseline',**(args | invalid)).status_code == 422
    assert client.get(address,params=SCOPE).json()['record'] == previous


def test_expired_goal_can_store_without_extra_budget(env):
    session, service, client = env
    goal = create(client)
    session.metadata['goal_mode'].update(status='needs_input', deadline=1)
    saved = act(client, goal, 'wait_data', note='原始数据').json()['goal']
    assert 'data_wait_started_at' not in saved
    saved = act(client, goal, 'add_batch', batch=batch(), continue_after_save=True).json()['goal']
    assert saved['status'] == 'budget_exhausted' and len(saved['batches']) == 1
    assert saved['deadline'] == 1 and not service.tasks
    assert act(client, goal, 'resume').status_code == 409
    assert act(client, goal, 'resume', extra_minutes=10).json()['goal']['status'] == 'ready'


def test_checked_csv_column_and_source_change_block_execution(env, monkeypatch, tmp_path):
    session, service, client = env
    goal = create(client)
    raw = b'group,drift\nB,0.1\nB,0.2\n'
    data = batch(values=[], csv_base64=base64.b64encode(raw).decode(), metric='drift', min_repeats=2,
                 filename='drift.csv', column='drift', threshold=.15)
    preview = client.post(URL+'/batch-preview', json={**SCOPE, 'goal_id': goal['id'], 'batch': data})
    assert preview.json()['batch']['meets_threshold'] is True
    assert 'batches' not in session.metadata['goal_mode']
    assert not (tmp_path/'upload').exists()
    for wrong in [dict(column='unknown'), dict(csv_base64='invalid'), dict(filename='../x.csv'),
                  dict(csv_base64=base64.b64encode(b'drift\nNaN\n').decode())]:
        assert act(client, goal, 'add_batch', batch=data | wrong).status_code == 422
    saved = act(client, goal, 'add_batch', batch=data).json()['goal']
    recorded = saved['batches'][0]
    assert recorded['values'] == [.1, .2] and 'csv_base64' not in recorded
    path = tmp_path / recorded['relative_path']
    assert path.read_bytes() == raw
    path.write_bytes(b'other content')
    download = URL + '/' + goal['id'] + '/batches/' + recorded['id'] + '/original'
    assert client.get(download, params=SCOPE).content == raw
    assert client.get(download.replace(recorded['id'], 'other'), params=SCOPE).status_code == 404
    _, runner, _ = fake_agent(monkeypatch, session)
    asyncio.run(service._round(session, saved))
    runner.assert_not_awaited()
    assert session.metadata['goal_mode']['status'] == 'needs_input'
    assert session.metadata['goal_mode']['rounds_used'] == 0


def test_correction_preserves_original_and_marks_transitive_comparisons_for_review(env):
    session, _, client = env
    goal = create(client)
    act(client,goal,'wait_data',note='现场记录')
    a = batch('A',threshold=.1)
    b = batch('B',baseline_id='batch-request-A',values=[.08,.09,.10],threshold=.1)
    c = batch('C',baseline_id='batch-request-B')
    for item in [a,b,c]:
        assert act(client,goal,'add_batch',batch=item).status_code == 200
    saved = deepcopy(session.metadata['goal_mode']['batches'])
    d = batch('D',supersedes_id='batch-request-A',correction_reason='录入错误',values=[.1,.1,.1])
    for wrong in [dict(kind='prediction'),dict(correction_reason=''),dict(baseline_id=d['supersedes_id']),
                  dict(baseline_id='batch-request-B'),dict(baseline_id='batch-request-C')]:
        assert act(client,goal,'add_batch',batch=d|wrong).status_code == 422
    for _ in range(2):
        state = act(client,goal,'add_batch',batch=d).json()['goal']
        assert len(state['batches']) == 4 and state['status']=='waiting_data'
        old, middle, last, new = state['batches']
        assert '更正' in old['review_note'] and old['meets_threshold'] is False
        assert '需复核' in middle['review_note'] and '需复核' in last['review_note']
        assert middle['meets_threshold'] and new['correction_reason']=='录入错误'
    assert session.metadata['goal_mode']['batches'][:3] == saved
    assert act(client,goal,'add_batch',batch=d|dict(request_id='request-again')).status_code == 422
    assert act(client,goal,'add_batch',batch=batch('E',baseline_id=old['id']),continue_after_save=True).status_code == 422


@pytest.mark.parametrize('change,reason', [
    ({'conditions': '30 °C'}, '条件不同'), ({'unit':'m'},'单位不同'),
    ({'method':'其他仪器'},'方法不同'), ({'values':[1]},'重复次数不足'),
    ({'kind':'prediction'},'仅作参考'), ({'kind':'literature','reference':'paper'},'仅作参考'),
])
def test_comparison_requires_compatible_measurements(env, change, reason):
    session, _, client = env
    goal = create(client)
    act(client, goal, 'wait_data', note='等待测量结果')
    first = act(client, goal, 'add_batch', batch=batch()).json()['goal']['batches'][0]
    other = batch('B', baseline_id=first['id'], threshold=.2, **change)
    assert act(client, goal, 'add_batch', batch=other, continue_after_save=True).status_code == 422
    data = act(client, goal, 'add_batch', batch=other).json()['goal']
    assert data['status'] == 'waiting_data'
    record = data['batches'][-1]
    assert reason in ''.join(record['issues'])
    assert 'delta' not in record and 'meets_threshold' not in record


def test_mcp_snapshot_uses_only_own_accepted_jobs_and_validated_receipts(env, monkeypatch):
    session, service, client = env
    goal = create(client)
    session.metadata['goal_mode'].update(run_ids=['mine'], computation_reviews={'x':dict(identifier='a',status='queued')})
    def row(k, origin):
        return dict(runtime_kind='mcp_job', session_id=session.id, external_id=k, status='running',
                    metadata=dict(origin_request_id=origin, target_tool='echo', arguments={'secret':True}))
    rows = [row('a',''), row('b','mine'), row('c','someone'), row('d','mine')]
    rows[-1]['metadata']['owner'] = {'workspace_id':'unrelated'}
    session.metadata['async_completion_events'] = [event('a'),event('hidden','other'),event('invalid',error_summary='failed')]
    monkeypatch.setattr(goal_mode.TaskRuntimeStore,'list',lambda **kw:rows)
    response = client.get(URL,params=SCOPE)
    jobs = response.json()['goal']['external_runtime']
    assert jobs['active'] == 1
    assert {r['identifier'] for r in jobs['jobs']} == {'a','b','invalid'}
    assert 'secret' not in response.text and 'hidden' not in response.text
    for candidate in [batch(job_id='a'),batch(kind='prediction',job_id='hidden'),batch(kind='prediction',job_id='invalid')]:
        assert act(client, goal, 'add_batch', batch=candidate).status_code == 422
    assert act(client, goal, 'add_batch', batch=batch(kind='prediction',job_id='a')).status_code == 200


def test_durable_receipt_cannot_be_inferred_from_missing_row_or_failed_sync(computation, monkeypatch):
    session, service, client, review, enqueue = computation
    key = 'LOCAL-durable'
    enqueue.side_effect = None
    enqueue.return_value = {'status':'queued','tracker':'sqlite','identifier_kind':'local_acceptance_id','identifier':key}
    rows = []
    monkeypatch.setattr(goal_mode.TaskRuntimeStore, 'list', lambda **_: rows)
    monkeypatch.setattr(goal_mode.TaskRuntimeStore, 'get', lambda *a, **kw: None)
    assert asyncio.run(goal_computation.resume_approved_computation(review))['started']
    _, runner, _ = fake_agent(monkeypatch, session, state='blocked')
    async def tick():
        await service.tick()
        await asyncio.gather(*service.tasks.values())
    for phase in ('missing', 'sync_failed', 'injected'):
        if phase != 'missing':
            rows[:] = [dict(session_id=session.id, runtime_kind='mcp_job', external_id=key,
                           phase=phase, status='failed' if phase=='sync_failed' else 'completed')]
        asyncio.run(tick())
        state = client.get(URL,params=SCOPE).json()['goal']
        assert state['status']=='waiting_external' and state['mcp_wait_started_at']
        job = state['external_runtime']['jobs'][0]
        assert job['pending_receipt'] and bool(job.get('sync_error')) == (phase == 'sync_failed')
        runner.assert_not_awaited()
    session.metadata['async_completion_events'] = [event(key,'goal-request')]
    asyncio.run(tick())
    runner.assert_awaited_once()
    enqueue.assert_awaited_once()


@pytest.mark.parametrize('remaining,expected', [(1,0),(2,1),(5,1)])
def test_partial_mcp_arrival_once_never_spends_last_round(env, monkeypatch, remaining, expected):
    session, service, client = env
    goal = create(client, max_rounds=remaining+1)
    session.metadata['goal_mode'].update(run_ids=['mine'], status='waiting_external', rounds_used=1)
    session.metadata['async_completion_events'] = [event('a'),event('a')]
    job = dict(runtime_kind='mcp_job',session_id=session.id,external_id='b', status='running',
               metadata={'origin_request_id':'mine'})
    monkeypatch.setattr(goal_mode.TaskRuntimeStore,'list',lambda **kw:[job])
    agent, runner, _ = fake_agent(monkeypatch, session)
    stages = []
    async def execute(**kw):
        stages.append((agent._goal_queue_preparation,kw['run_input'].latest_user_text()))
        agent.messages.append(Message(role='assistant',content='阶段进度',id='msg-'+str(len(stages))))
        if not agent._goal_queue_preparation:
            agent._goal_checkpoint_callback({'state':'blocked','progress':'等待复核'})
    runner.side_effect = execute
    async def tick():
        await service.tick()
        await asyncio.gather(*service.tasks.values())
    for _ in range(3):
        asyncio.run(tick())
    assert len(stages)==expected and all(prep and '已回传并核对' in text for prep,text in stages)
    if expected:
        assert session.metadata['goal_mode']['stage_message_ids']==['msg-1']
    assert session.metadata['goal_mode']['mcp_wait_started_at']
    session.metadata['async_completion_events'].append(event('b'))
    job['status']='completed'
    asyncio.run(tick())
    assert len(stages)==expected+1 and not stages[-1][0] and 'MCP 回执' in stages[-1][1]
    assert 'mcp_wait_started_at' not in session.metadata['goal_mode']


def test_goal_selected_context_and_ten_batches_survive_guidance_window(env, monkeypatch, tmp_path):
    from tcode_agent.research import chat_context
    from tcode_agent.server import wiki_service
    session, service, client = env
    monkeypatch.setattr(chat_context, 'normalize_research_chat_context', lambda raw, **owner:{'assets':[{'asset_id':'valid-pack'}]})
    monkeypatch.setattr(chat_context.ResearchPackIndexScheduler, 'schedule', Mock())
    monkeypatch.setattr(wiki_service, '_normalize_paper_wiki_chat_context', lambda raw, **scope:{'page':{'page_id':'valid-wiki','revision':5}})
    (tmp_path / 'upload').mkdir()
    (tmp_path / 'upload' / 'control.csv').write_text('control\n0.1')
    goal = create(client, research_context={'assets':[{'asset_id':'pack'}]}, wiki_context={'page':{'page_id':'wiki'}},
                  file_refs=[{'path':'/workspace/upload/control.csv'}])
    assert goal['files'][0]['sha256'] and session.metadata['wiki_context']['page']['revision'] == 5
    for idx in range(10):
        assert act(client,goal,'add_batch',batch=batch('batch-%d'%idx)).status_code == 200
    from tcode_agent.server.goal_research import resource_context
    linked = resource_context(session, session.metadata['goal_mode'])['uploaded_files']
    assert len(linked)==1 and linked[0]['available_in_sandbox'] and 'control.csv' in linked[0]['path']
    agent, runner, _ = fake_agent(monkeypatch,session)
    asyncio.run(service._round(session, goal))
    prompt = runner.await_args.kwargs['run_input'].latest_user_text()
    for token in ('valid-wiki','valid-pack','control.csv','batch-0','batch-9'):
        assert token in prompt
    assert len(session.metadata['goal_mode']['guidance']) == 8
    assert len(session.metadata['goal_mode']['batches']) == 10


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


def test_branch_inheritance_frozen_download_and_exact_input_differences(lab):
    from tcode_agent.research.workspace_service import ResearchWorkspaceService
    old = lab.f.read_bytes()
    captured = lab.frozen.output_artifacts[0]
    assert captured['archived'] and captured['sha256']
    child = lab.api.post(lab.url,json=lab.body).json()['experiment']
    assert child['input_artifacts'] == [captured]
    empty = lab.api.post(lab.url,json={**lab.body,'input_artifacts':[]}).json()['experiment']
    assert empty['input_artifacts']==[]
    lab.f.write_text('sample,drift_nm\nB,0.10\n')
    assert lab.api.post(lab.url,json=lab.body).status_code == 400
    assert lab.api.post(lab.url,json={**lab.body,'input_artifacts':[captured]}).status_code == 400
    assert lab.api.get(f'/api/research/experiments/{lab.frozen.experiment_id}/outputs/0').content == old
    other = lab.api.post(lab.url,json={**lab.body,'input_artifacts':[{'relative_path':lab.f.name}]}).json()['experiment']
    assert len(other['input_artifacts'])==1 and other['input_artifacts'][0]['sha256'] != captured['sha256']
    left, right = child['experiment_id'], other['experiment_id']
    preview = lab.api.get(f'/api/research/experiments/{left}/compare/{right}').json()
    tool = ResearchWorkspaceService(**lab.opts).compare_branches(left,right)
    assert preview['differences'] == tool['differences'] and 'input_artifacts' in preview['differences']
    assert lab.api.patch(f'/api/research/experiments/{left}',json={'status':'running','metrics':{'value':7}}).status_code == 422


def test_experiment_preview_is_read_only_and_revalidated_at_create_and_use(lab):
    from tcode_agent.server.goal_research import check_goal_sources
    preview = lab.url.removesuffix('/experiments') + '/experiment-inputs/preview'
    original = lab.api.post(preview, json={'parent_experiment_id':lab.frozen.experiment_id}).json()['inputs']
    assert original == lab.frozen.output_artifacts
    explicit = lab.api.post(preview, json={'paths':[lab.f.name]}).json()['inputs']
    assert explicit[0]['sha256'] == original[0]['sha256']
    assert len(lab.api.get(lab.url).json()['experiments']) == 1
    child = lab.api.post(lab.url,json=lab.body).json()['experiment']
    goal = create(lab.client, experiment_id=child['experiment_id'])
    check_goal_sources(lab.session, goal)
    lab.f.write_text('calibration changed')
    assert lab.api.post(preview, json={'parent_experiment_id':lab.frozen.experiment_id}).status_code == 400
    assert lab.api.post(lab.url, json={**lab.body,'input_artifacts':explicit}).status_code == 400
    with pytest.raises(ValueError, match='内容已变化'):
        check_goal_sources(lab.session, goal)
    hidden = lab.f.parent/'internal'/'config.json'
    hidden.parent.mkdir(exist_ok=True)
    hidden.write_text('{}')
    for name in ('internal/config.json', '../drift.csv', str(lab.f), '.store/secret'):
        assert lab.api.post(preview, json={'paths':[name]}).status_code == 400


def test_stage_does_not_acquire_lease_with_replaced_inputs(lab):
    from tcode_agent.workflow.manager import WorkflowRunManager
    from tcode_agent.workflow.models import WorkflowStageTemplate, WorkflowTemplate
    stage = WorkflowStageTemplate('measure', 'Read instrument', 'build', 'agent')
    template = WorkflowTemplate('test-version-check', 'Input check','test', stages=[stage])
    root = lab.f.parent
    run = WorkflowRunManager.create_run_from_template(template=template, session_id=lab.session.id, workdir=root,
                                                     metadata={k:v for k,v in lab.opts.items() if k != 'workdir'})
    Experiments.create_experiment(**lab.opts, research_id=lab.frozen.research_id,
                                  **{**lab.body, 'workflow_run_id':run.run_id})
    old = lab.f.read_bytes()
    lab.f.write_text('wrong revision')
    with pytest.raises(ValueError, match='内容已变化'):
        WorkflowRunManager.mark_stage_running(run.run_id,stage.stage_id,workdir=root)
    assert WorkflowRunManager.get(run.run_id,workdir=root).stage_states[0].status == 'pending'
    lab.f.write_bytes(old)
    assert WorkflowRunManager.mark_stage_running(run.run_id,stage.stage_id,workdir=root).status == 'running'


def test_continuation_does_not_allocate_a_run_for_a_changed_output(lab, monkeypatch):
    from tcode_agent.research.continuation_store import ResearchContinuationStore as Controller, WorkflowRunManager
    project = lab.frozen.research_id
    Controller.start(project, max_runs=3, max_minutes=30, **lab.opts)
    allocate = Mock(side_effect=AssertionError('allocated before version check'))
    monkeypatch.setattr(WorkflowRunManager, 'create_run', allocate)
    lab.f.write_text('not the pinned input')
    assert Controller.advance(project, **lab.opts) is None
    assert Controller.get(project, **lab.opts).stop_reason == 'input_version_changed'
    allocate.assert_not_called()


def test_goal_export_scoped_to_active_experiment_and_idempotent(lab):
    child = lab.api.post(lab.url,json=lab.body).json()['experiment']
    experiment_id = child['experiment_id']
    goal = create(lab.client, experiment_id=experiment_id)
    lab.session.metadata['goal_mode'].update(run_ids=['mine'], status='waiting_external')
    lab.session.metadata['async_completion_events']=[event('mine'),event('foreign','other')]
    assert act(lab.client,goal,'add_batch',batch=batch()).status_code==200
    for _ in range(2):
        assert act(lab.client,goal,'save_experiment',note='保留本次观察').status_code==200
    get = lambda: Experiments.get_experiment(experiment_id, **lab.opts)
    records = get().goal_records
    assert len(records) == 1 and records[0]['jobs'][0]['identifier']=='mine'
    assert len(records[0]['jobs']) == 1 and records[0]['batches'][0]['values']==[.13,.14,.15]
    assert not get().frozen_at and not get().workflow_run_id
    assert act(lab.client,goal,'bind_experiment',experiment_id='missing').status_code==409
    lab.session.metadata['research_id']='other'
    assert act(lab.client,goal,'save_experiment').status_code==409
    lab.session.metadata['research_id']=child['research_id']
    Experiments.update_experiment(experiment_id,**lab.opts,status='completed',decision='retained')
    assert act(lab.client,goal,'save_experiment',note='覆盖').status_code==409
    assert get().goal_records == records


def test_approved_compute_not_dispatched_during_data_hold_or_after_source_changed(computation, tmp_path):
    session, service, client, review, enqueue = computation
    goal = session.metadata['goal_mode']
    data = batch(values=[], csv_base64=base64.b64encode(b'drift\n0.1\n').decode(), filename='A.csv',column='drift')
    assert act(client, goal, 'wait_data',note='实测数据').status_code == 200
    state = act(client,goal,'add_batch', batch=data).json()['goal']
    assert not asyncio.run(goal_computation.resume_approved_computation(review))['started']
    enqueue.assert_not_awaited()
    (tmp_path / state['batches'][0]['relative_path']).write_bytes(b'changed')
    assert act(client,goal,'resume').status_code == 200
    assert not asyncio.run(goal_computation.resume_approved_computation(review))['started']
    assert '复核' in session.metadata['goal_mode']['reason']
    enqueue.assert_not_awaited()


def test_changed_source_during_contract_lookup_never_claims_or_submits(computation, tmp_path):
    session, _, client, review, enqueue = computation
    goal = session.metadata['goal_mode']
    path = tmp_path / 'upload' / 'input.csv'
    path.parent.mkdir(exist_ok=True)
    path.write_text("A")
    assert act(client, goal, 'guide', note='版本 A', file_refs=[{'path': '/workspace/upload/input.csv'}]).is_success
    committed = []

    async def queue(*args, admission, **kwargs):
        path.write_text("B")
        try:
            async with admission():
                committed.append(True)
        except RuntimeError as exc:
            return {'status': 'failed', 'error': str(exc)}
        return {'status': 'queued', 'identifier': 'LOCAL-invalid'}

    enqueue.side_effect = queue
    result = asyncio.run(goal_computation.resume_approved_computation(review))
    assert not result['started'] and not committed
    current = session.metadata['goal_mode']
    assert current['status'] == 'needs_input' and '复核' in current['reason']
    assert current['computation_reviews'][review['id']]['status'] == 'failed'
    assert not asyncio.run(goal_computation.resume_approved_computation(review))['started']
    enqueue.assert_awaited_once()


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


def test_reselecting_a_previous_version_and_wiki_drift(env, tmp_path, monkeypatch):
    from tcode_agent.server import wiki_service, goal_research
    session, service, client = env
    wiki = {'page': {'page_id': 'a', 'revision': 4}}
    monkeypatch.setattr(wiki_service, '_normalize_paper_wiki_chat_context', lambda value, **kw: deepcopy(wiki))
    path = tmp_path / 'upload' / 'input.csv'
    path.parent.mkdir(exist_ok=True)
    path.write_text("A")
    refs = [{'path': '/workspace/upload/input.csv'}]
    goal = create(client, file_refs=refs, wiki_context=wiki)
    for version in ('A', 'B', 'A'):
        path.write_text(version)
        goal = act(client, goal, 'guide', note='使用版本 ' + version, file_refs=refs).json()['goal']
    assert len(goal['files']) == 3
    assert goal['files'][0]['sha256'] == goal['files'][-1]['sha256']
    assert goal['files'][1]['sha256'] == goal['files'][-1]['replaces_sha256']
    goal_research.check_goal_sources(session, goal)
    assert goal['files'][1]['sha256'] not in goal_research.research_prompt(goal)
    wiki['page']['revision'] += 1
    _, runner, _ = fake_agent(monkeypatch, session)
    asyncio.run(service._round(session, goal))
    runner.assert_not_awaited()
    assert 'Wiki' in session.metadata['goal_mode']['reason']
    assert session.metadata['goal_mode']['rounds_used'] == 0


def test_manual_readings_are_available_in_full_even_after_retry_and_finish(env, tmp_path):
    from tcode_agent.server.goal_research import research_prompt
    session, _, client = env
    goal = create(client)
    data = batch(values=list(range(1000)))
    response = client.post(URL + '/batch-preview', json={**SCOPE, 'goal_id': goal['id'], 'batch': data})
    assert response.json()['batch']['generated_table'] and not (tmp_path / 'upload').exists()
    saved = act(client,goal,'add_batch',batch=data).json()['goal']
    item = saved['batches'][0]
    assert item['relative_path'] in research_prompt(saved)
    path = tmp_path / item['relative_path']
    assert path.read_text().splitlines() == ['value'] + [str(float(i)) for i in range(1000)]
    assert act(client,goal,'stop').is_success
    assert len(act(client,goal,'add_batch',batch=data).json()['goal']['batches']) == 1
    assert act(client,goal,'add_batch',batch=batch('B')).status_code == 409
    assert session.metadata['goal_mode']['status'] == 'stopped'


@pytest.mark.parametrize('invalid', [dict(batch=batch()), dict(data_due_at=1000), dict(continue_after_save=True),
                                    dict(prior_batch_id='bad'), dict(experiment_id='wrong'), dict(wiki_context={})])
def test_misdirected_research_update_cannot_advance_a_goal(env, invalid):
    session, _, client = env
    goal = create(client)
    assert act(client, goal, 'pause').is_success
    assert act(client, goal, 'resume', **invalid).status_code == 422
    assert session.metadata['goal_mode']['status'] == 'paused'


def test_heartbeat_reuses_only_unchanged_batches_and_refreshes_on_correction(env):
    _, _, client = env
    goal = create(client)
    saved = act(client, goal, 'add_batch', batch=batch(values=list(range(1000)))).json()['goal']
    params = {**SCOPE, 'known_batches': saved['batch_revision']}
    before = client.get(URL,params=SCOPE)
    poll = client.get(URL,params=params)
    assert len(before.content) - len(poll.content) > 5000
    assert 'batches' not in poll.json()['goal'] and poll.json()['goal']['batches_unchanged']
    assert len(client.get(URL,params=SCOPE).json()['goal']['batches'][0]['values']) == 1000
    correction = batch('revised', supersedes_id=saved['batches'][0]['id'], correction_reason='重新校准')
    assert act(client,goal,'add_batch',batch=correction).is_success
    updated = client.get(URL,params=params).json()['goal']
    assert updated['batch_revision'] != saved['batch_revision']
    assert len(updated['batches']) == 2 and updated['batches'][0]['review_note']


@pytest.mark.parametrize('status', ['completed','stopped'])
def test_old_stages_and_late_receipts_stay_with_their_original_goal(env, status):
    from tcode_agent.server import goal_jobs
    session, _, client = env
    goal = create(client)
    session.metadata['goal_mode'].update(run_ids=['old-round'], computation_reviews={
        'approval': {'status':'queued','identifier':'LOCAL-OLD','await_receipt':True}})
    asyncio.run(goal_mode.change_goal(session.id,goal_mode.owner(session),goal['id'],status='needs_input',
                                      validation_message_id='unverified', validation={'verdict':'partial'}))
    assert session.metadata['goal_mode']['stage_message_ids'] == ['unverified']
    session.metadata['goal_mode']['status'] = status
    late = {'resume_data':{'origin_request_id':'old-round'}}
    assert goal_mode.owns_async_result(session,late)
    assert goal_mode.owns_async_result(session,{'identifier':'LOCAL-OLD'})
    next_goal = create(client)
    assert next_goal['id'] != goal['id']
    assert 'computation_reviews' not in next_goal
    assert goal_mode.owns_async_result(session,late)
    assert not goal_mode.owns_async_result(session,{'resume_data':{'origin_request_id':'ordinary'}})
    runs,jobs,stages = goal_jobs.past_goal_ids(session)
    assert stages == {'unverified'} and jobs == {'LOCAL-OLD'}
    session.metadata['async_completion_events'] = [
        event('LOCAL-OLD',origin='old-round'),
        event('LOCAL-OTHER',origin='old-round',user_id='not-this-user'),
        event('LOCAL-OTHER',origin='old-round',owner={'workspace_id':'foreign'}),
    ]
    assert [e['identifier'] for e in goal_jobs.matching_events(session,runs,jobs)] == ['LOCAL-OLD']
    assert list(goal_jobs.received_goal_results(session,next_goal)) == []


def test_long_history_includes_requested_early_data_and_linked_baseline_without_invented_usage():
    from tcode_agent.research.batches import BatchInput, make_observation
    from tcode_agent.server.goal_research import research_prompt, batch_usage
    records = []
    for i in range(1, 42):
        baseline = records[0]['id'] if i == 41 else ''
        item, _ = make_observation(BatchInput(**batch('id-%03d' % i, baseline_id=baseline)),records,received=set())
        records.append(item)
    goal = dict(batches=records, guidance=['请核对【批次2】'], rounds_used=4)
    prompt = research_prompt(goal)
    for label in ('【批次1】','【批次2】','【批次41】'):
        assert label in prompt
    assert '【批次3】' not in prompt
    result = batch_usage(goal, [Message(role='user',content='【批次2】'),
                               Message(role='assistant',content='【批次3】',presentation='async_completion'),
                               Message(role='assistant',content='比较【批次1】和【批次41】。')], {})
    assert result['provided'] == [1,2,*range(12,42)]
    assert result['cited'] == [1,41] and result['round'] == 5 and not result['missing']


def test_hallucinated_batch_in_answer_cannot_pass(env,monkeypatch):
    session,service,client = env
    goal = create(client)
    saved = act(client,goal,'add_batch',batch=batch()).json()['goal']
    fake_agent(monkeypatch,session,state='complete',progress='我核对了【批次90】')
    asyncio.run(service._round(session, saved))
    stored = session.metadata['goal_mode']
    assert stored['status'] == 'needs_input' and '未提供的批次' in stored['reason']
    assert stored['batch_usage'] == [dict(round=1,revision=1,provided=[1],cited=[],missing=[90])]


def test_stricter_current_repeat_requirement_also_applies_to_the_original_control(env):
    _, _, client = env
    goal = create(client)
    weak = batch(values=[.02],min_repeats=1)
    assert act(client,goal,'add_batch',batch=weak).is_success
    data = batch('B',baseline_id='batch-request-A',threshold=1)
    item = client.post(URL+'/batch-preview',json={**SCOPE,'goal_id':goal['id'],'batch':data}).json()['batch']
    assert item['issues'] == ['基线重复次数不足']
    assert 'delta' not in item and 'meets_threshold' not in item
