"""Exercise the actual goal supervisor, draft storage, harness and verifier.

Only model answers and transport setup are scripted; no online model or MCP required.
"""
import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tcode_agent.agent.agent import Agent
from tcode_agent.providers.base import ChatResponse
from tcode_agent.server import goal_mode, native_execution
from tcode_agent.session.manager import SessionManager
from tcode_agent.types import AgentInfo, Message, ToolCall, ToolState


@pytest.mark.parametrize(('objective', 'targets'), [
    ('帮我打开工作区里的「会议记录.md」，核对记录并在聊天里回复。别改文件。', ()),
    ('请创建文件 report.md，写入验收汇总。', ('report.md',)),
])
def test_goal_plans_deliverables_from_user_intent_not_supervisor_instructions(tmp_path, monkeypatch, objective, targets):
    from tcode_agent.tools.builtin.goal_checkpoint import goal_checkpoint_active

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('TCODE_WORKDIR', str(tmp_path))
    monkeypatch.setenv('TCODE_CONFIG_ROOT', str(tmp_path))
    monkeypatch.setattr(SessionManager, '_sessions', {})
    monkeypatch.setattr(SessionManager, '_lock', None)
    monkeypatch.setattr('tcode_agent.server.auth.session_result_verification_settings', AsyncMock(
        return_value={'enabled': True, 'mode': 'light'}))

    async def run():
        session = await SessionManager.create(workdir=str(tmp_path), agent_name='build', metadata={
            'goal_mode': {'id': 'goal', 'objective': objective, 'criteria': '核对后交付。',
                          'guidance': ['继续按原要求。']}})
        agent = Agent(AgentInfo(name='build'), SimpleNamespace(name='fixture'), session.id, str(tmp_path))
        agent.set_next_user_message_context(metadata={'goal_id': 'goal'})
        token = goal_checkpoint_active.set(True)
        try:
            await agent._engine._prepare_turn('系统模板：创建文件 placeholder.md。\n' + objective, None, None)
        finally:
            goal_checkpoint_active.reset(token)
        assert agent._active_outcome_plan.targets == targets

    asyncio.run(run())


@pytest.mark.parametrize('case', [
    'fixed', 'second_rejection', 'attempted_tool', 'pseudo_tool', 'missing_binding', 'foreign_source',
    'missing_data', 'missing_public_source', 'blocked', 'unavailable', 'last_round', 'light', 'pause', 'stop', 'interrupted',
    'deadline', 'disabled', 'guidance', 'strict', 'paraphrased_binding', 'fabricated_quote', 'edit_during_validation',
    'edit_then_error', 'edit_then_error_last_round', 'edit_then_error_open_tool', 'edit_then_error_external_and_open_tool',
])
def test_bounded_chat_revision(monkeypatch, tmp_path, case):
    monkeypatch.chdir(tmp_path)
    for key in ('WORKDIR', 'CONFIG_ROOT'):
        monkeypatch.setenv('TCODE_' + key, str(tmp_path))
    monkeypatch.setattr(SessionManager, '_sessions', {})
    monkeypatch.setattr(SessionManager, '_lock', None)
    monkeypatch.setattr('tcode_agent.server.auth.session_result_verification_settings', AsyncMock(
        return_value={'enabled': True, 'mode': case if case in {'light','strict'} else 'standard'}))
    quote = 'Batch A finished the mixed workload in exactly twelve seconds.'
    hint = {'call_id': 'other' if case == 'foreign_source' else 'owned', 'quote': quote}
    reviews, turns = [], []

    async def judge(*, messages, tools, **_):
        assert tools is None
        reviews.append(messages[-1].content)
        if case == 'edit_during_validation' or case.startswith('edit_then_error'):
            if case == 'edit_during_validation' and len(reviews) == 1:
                await edit_current()
            return ChatResponse(content=json.dumps({'verdict':'pass', 'confidence':0.98}))
        if case == 'unavailable':
            return ChatResponse(content='not a verifier JSON response')
        verdict = ('blocked' if case == 'blocked' else 'repair') if len(reviews) == 1 or case == 'second_rejection' else 'pass'
        if case in ('paraphrased_binding', 'fabricated_quote', 'missing_public_source'):
            verdict = 'pass'  # A semantic pass cannot override the host's private citation check.
        assessments = {}
        if case == 'strict':
            start = reviews[-1].index('{"contract":')
            payload, _end = json.JSONDecoder().raw_decode(reviews[-1][start:])
            assessments = {c['criterion_id']: 'pass' if verdict=='pass' else 'fail'
                           for c in payload['contract']['success_criteria']}
        return ChatResponse(content=json.dumps(dict(verdict=verdict, confidence=0.92, criterion_assessments=assessments,
            missing_deliverables=['new measurement'] if case == 'missing_data' else [],
            repair_instructions=['Include the observed source quote.'] if verdict == 'repair' else [],
            goal_repair_sources=[hint])))

    async def run():
        nonlocal edit_current
        goal = dict(id='g', objective='Explain the observed timing in chat.', criteria='Quote the original result.',
            status='ready', updated_at=time.time(), deadline=time.time()+90, rounds_used=0,
            max_rounds=1 if case in {'last_round', 'edit_then_error_last_round'} else 4, steps_per_round=3)
        session = await SessionManager.create(workdir=str(tmp_path), agent_name='build', metadata={'goal_mode':goal})
        async def edit_current():
            from tcode_agent.server import goal_api
            monkeypatch.setattr(goal_api, 'scoped_session', AsyncMock(return_value=(session, goal_mode.owner(session))))
            updated = await goal_api.goal_action(session.id, goal_api.GoalAction(action='edit', workspace_id=session.workspace_id,
                goal_id='g', revision=1, objective='Explain only the second batch.', criteria='Give one sentence.'), None)
            assert updated['goal']['status'] == 'running'
            assert updated['goal']['rounds_used'] == 1 and updated['goal']['deadline'] == goal['deadline']
        service = goal_mode.GoalModeService()
        agent = Agent(AgentInfo(name='build', steps=3), SimpleNamespace(name='fixture', chat=judge), session.id,str(tmp_path))
        monkeypatch.setattr(native_execution,'open_native_agent',AsyncMock(return_value=(agent,None)))
        engine = agent._engine
        look_up_tools = AsyncMock(side_effect=AssertionError('tool discovery during revision'))
        monkeypatch.setattr(engine, '_safe_get_tool_definitions', look_up_tools)
        async def model(tools, **_):
            assert tools == []
            if case == 'attempted_tool':
                return ('',[{'id':'x','function':{'name':'write','arguments':{'filePath':'unwanted','content':'x'}}}],
                        ChatResponse(content='')),[]
            if case == 'pseudo_tool':
                return ('<|DSML|calls>write</|DSML|calls>',None,ChatResponse(content='')),[]
            text = quote
            if case != 'missing_binding':
                text += '\n<goal_evidence>'+json.dumps([dict(hint, claim=quote)])+'</goal_evidence>'
            return (text,None,ChatResponse(content=text)),[]
        monkeypatch.setattr(engine,'_call_llm_with_guidance_race',model)
        async def turn(*, run_input, discover_workflows, **_):
            turns.append(agent._goal_text_repair)
            if case.startswith('edit_then_error') and len(turns) == 1:
                await edit_current()
                if case.endswith('open_tool'):
                    runtime_rows.append(dict(runtime_kind='tool', status='running'))
                    if case == 'edit_then_error_external_and_open_tool':
                        runtime_rows.append(dict(runtime_kind='mcp_job', status='waiting_external'))
                    monkeypatch.setattr(goal_mode.TaskRuntimeStore, 'list', lambda **_: runtime_rows)
                raise RuntimeError('old provider call interrupted')
            if (case == 'edit_during_validation' or case == 'edit_then_error') and len(turns) == 2:
                assert '目标：Explain only the second batch.' in run_input.latest_user_text()
                assert '完成条件：Give one sentence.' in run_input.latest_user_text()
                assert agent._next_user_message_metadata['goal_revision'] == 2
            if turns[-1]:
                assert not discover_workflows
                assert quote in run_input.latest_user_text()
                await engine.run(run_input.latest_user_text())
                return
            draft = Message(id='draft' if len(turns) == 1 else 'revised-draft',role='assistant',content='Batch A finished the test.')
            if case == 'missing_public_source':
                draft.metadata['public_web_source_missing'] = True
            if case in ('paraphrased_binding','fabricated_quote'):
                draft.metadata['goal_evidence'] = [dict(hint,claim='A paraphrase absent from the draft',
                    quote=quote if case=='paraphrased_binding' else 'No source returned this invented timing data.')]
            draft._goal_chat_candidate = True
            def source(ref):
                return Message(id=ref,role='tool',content=quote,tool_calls=[ToolCall(tool_name='read',
                    arguments={'filePath':'timing.txt'},call_id=ref,state=ToolState.COMPLETED)])
            agent.messages.extend([Message(id='prev',role='user',content='different goal'),source('other'),
                Message(id='anchor',role='user',content=run_input.latest_user_text(),metadata=agent._next_user_message_metadata),
                source('owned'),draft])
            await SessionManager.mutate(session.id, lambda s: setattr(s,'messages',list(agent.messages)))
        monkeypatch.setattr(native_execution,'run_native_turn',turn)
        async def current():
            return goal_mode.public_goal(await SessionManager.get(session.id))
        runtime_rows = []
        await service._round(session,goal)
        first = await current()
        if case.startswith('edit_then_error'):
            if case == 'edit_then_error_external_and_open_tool':
                runtime_rows[1]['status'] = 'completed'
                service.result_delivered(session, first['run_ids'][-1], 'mock-receipt')
            if not case.endswith('open_tool'):
                assert first['status'] == ('budget_exhausted' if case.endswith('last_round') else 'recovering')
            await service.tick((session.id, 'g'))
            if case == 'edit_then_error':
                await service.tasks[session.id]
                assert (await current())['status'] == 'completed' and len(turns) == 2
            else:
                assert (await current())['status'] == ('needs_input' if case.endswith('open_tool') else 'budget_exhausted')
                assert len(turns) == 1 and session.id not in service.tasks
            return
        if case == 'edit_during_validation':
            assert first['status'] == 'ready' and first.get('validation') is None
            assert first['edit_history'][0]['objective'] == goal['objective']
            await service._round(session, first)
            last = await current()
            assert len(reviews) == 2 and 'Give one sentence.' in reviews[-1]
            assert last['status'] == 'completed' and last['rounds_used'] == 2 and len(last['run_ids']) == 2
            return
        if case in ('foreign_source','fabricated_quote','missing_data','blocked','unavailable','last_round','light'):
            assert first['status']=='needs_input' and not first.get('pending_text_repair'), first
            assert turns==[False] and len(reviews)==1
            return
        if case == 'missing_public_source':
            assert first['status'] == 'blocked' and not first.get('pending_text_repair'), first
            assert not first.get('waiting_questions')
            assert turns == [False] and len(reviews) == 1
            return
        assert first['status']=='ready' and first['pending_text_repair']['sources']==[hint], first
        from tcode_agent.server.goal_api import goal_response
        assert 'pending_text_repair' not in goal_response(session, first)['goal']
        if case=='guidance':
            await SessionManager.mutate(session.id, lambda s: goal_mode.record_goal_guidance(s,s.metadata['goal_mode'],'New constraint'))
            assert not (await current()).get('pending_text_repair')
            return
        if case in ('deadline','disabled'):
            if case=='deadline':
                await goal_mode.change_goal(session.id,goal_mode.owner(session),'g',deadline=time.time()-1)
            else:
                monkeypatch.setattr('tcode_agent.server.auth.session_result_verification_settings', AsyncMock(
                    return_value={'enabled':False,'mode':'standard'}))
            await service._round(session,first)
            assert (await current())['status']==('budget_exhausted' if case=='deadline' else 'needs_input')
            assert turns==[False]
            return
        if case in ('pause','stop'):
            state = 'paused' if case == 'pause' else 'stopped'
            await goal_mode.change_goal(session.id,goal_mode.owner(session),'g',status=state)
            await service._round(session,first)
            assert (await current())['status']==state and turns==[False]
            return
        if case=='interrupted':
            await goal_mode.change_goal(session.id,goal_mode.owner(session),'g', status='recovering',
                text_repair_run_id='repair-run', pending_text_repair=None,run_ids=['repair-run'])
            await service.tick((session.id,'g'))
            assert (await current())['status']=='needs_input' and turns==[False]
            return
        await service._round(session,first)
        last = await current()
        assert turns==[False,True] and last['rounds_used']==2
        assert last['text_repair_run_id'] and not last.get('pending_text_repair')
        assert last['status']==('completed' if case in {'fixed','strict','paraphrased_binding'} else 'needs_input'), last
        assert len(reviews)==(1 if case in ('attempted_tool','pseudo_tool') else 2)
        hidden = next(m for m in agent.messages if m.role=='user' and m.metadata.get('goal_round_id')==last['text_repair_run_id'])
        assert hidden.presentation=='async_hidden_prompt'
        assert not (tmp_path/'unwanted').exists() and not agent._goal_text_repair
        look_up_tools.assert_not_called()
        if case=='fixed':
            final = next(m for m in (await SessionManager.get(session.id)).messages if m.id==last['validation_message_id'])
            assert final.content==quote and final.id!='draft'
    edit_current = None
    asyncio.run(run())
