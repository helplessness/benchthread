import asyncio
import json
import time
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException

from tcode_agent.server import goal_api, goal_mode
from tcode_agent.session.manager import SessionManager


@pytest.mark.parametrize('status', ['running', 'paused', 'waiting_external', 'needs_input', 'budget_exhausted', 'stopped', 'completed'])
def test_edit_keeps_budget_job_and_control_state(tmp_path, monkeypatch, status):
    for key in ('TCODE_WORKDIR', 'TCODE_CONFIG_ROOT'):
        monkeypatch.setenv(key, str(tmp_path))
    monkeypatch.setattr(SessionManager, '_sessions', {})
    monkeypatch.setattr(SessionManager, '_loaded', False)
    monkeypatch.setattr(SessionManager, '_lock', None)
    deadline = time.time() + 120
    receipts = {'approved': {'status':'submitted', 'identifier':'LOCAL-OLD', 'max_submissions':1}}
    async def exercise():
        goal = dict(id='g', status=status, objective='old', criteria='first', deadline=deadline,
                    max_rounds=4, rounds_used=2, steps_per_round=3, updated_at=time.time(), run_ids=['prior'],
                    computation_reviews=receipts, auto_approved_review_ids=['approved'])
        session = await SessionManager.create(workdir=str(tmp_path), metadata={'goal_mode':goal})
        scope = goal_mode.owner(session)
        monkeypatch.setattr(goal_api, 'scoped_session', AsyncMock(return_value=(session, scope)))
        def edit(**updates):
            args = dict(workspace_id=session.workspace_id, goal_id='g', action='edit', revision=1,
                        objective='new', criteria='second')
            return goal_api.goal_action(session.id, goal_api.GoalAction(**(args | updates)), None)
        if status in {'completed', 'stopped'}:
            with pytest.raises(HTTPException) as exc:
                await edit()
            assert exc.value.status_code == 409 and session.metadata['goal_mode'] == goal
            return
        with pytest.raises(HTTPException) as exc:
            await edit(criteria='  ')
        assert exc.value.status_code == 422
        assert 'edit_history' not in (await edit(objective='old', criteria='first'))['goal']
        result = (await edit())['goal']
        # The native turn can queue a full metadata snapshot just before
        # the user saves. Its eventual disk write must not undo the edit.
        await SessionManager.update(session.id, agent_snapshot=True,
                                    metadata={**session.metadata, 'goal_mode':goal})
        assert goal_mode.public_goal(session)['revision'] == 2
        assert all(result[k] == goal[k] for k in ('id','run_ids','deadline','rounds_used','max_rounds',
                   'auto_approved_review_ids','computation_reviews','status'))
        assert result['revision'] == 2 and result['edit_history'][0]['criteria'] == 'first'
        with pytest.raises(HTTPException) as exc:
            await edit(objective='stale')
        assert exc.value.status_code == 409
        result = (await edit(revision=2, objective='new', criteria='third'))['goal']
        assert result['revision'] == 3 and len(result['edit_history']) == 2
        # Still the same accepted job: reconciliation only wakes its owner.
        wake = Mock()
        monkeypatch.setattr(goal_api.goal_service, 'wake', wake)
        goal_api.goal_service.result_delivered(session, 'prior', 'LOCAL-OLD')
        assert wake.call_count == int(status in goal_mode.ACTIVE)
        assert session.metadata['goal_mode']['computation_reviews'] == receipts
        if status == 'waiting_external':
            from tcode_agent.server.goal_computation import resume_approved_computation
            from tcode_agent.runtime.shared_tracker import SharedTracker
            review = dict(id='approved', status='approved', review_data=dict(session_id=session.id,
                origin_request_id='prior', proxy_source='job_protocol_submit', goal_computation={'goal_id':'g','max_submissions':1}))
            monkeypatch.setattr(SharedTracker, 'get_review', lambda **_: review)
            enqueue = AsyncMock()
            monkeypatch.setattr('tcode_agent.server._shared._enqueue_approved_proxy_review', enqueue)
            replay = await resume_approved_computation(review)
            assert not replay['started'] and replay['identifier'] == 'LOCAL-OLD'
            enqueue.assert_not_awaited()
    asyncio.run(exercise())


@pytest.mark.parametrize('case', ['question', 'question_with_review', 'question_then_error', 'error_with_open_tool',
                                  'result_before_settle', 'result_after_settle', 'result_while_paused',
                                  'result_at_budget', 'interrupted_repair'])
def test_edit_reconciles_durable_wait(tmp_path, monkeypatch, case):
    from tcode_agent.server.goal_questions import defer_question
    for key in ('TCODE_WORKDIR', 'TCODE_CONFIG_ROOT'):
        monkeypatch.setenv(key, str(tmp_path))
    monkeypatch.setattr(SessionManager, '_sessions', {})
    monkeypatch.setattr(SessionManager, '_loaded', False)
    monkeypatch.setattr(SessionManager, '_lock', None)
    async def exercise():
        goal = dict(id='g', status='running', objective='old', criteria='first', updated_at=time.time(),
                    deadline=time.time()+180, max_rounds=4, rounds_used=2, steps_per_round=3, run_ids=['prior'])
        if case == 'interrupted_repair':
            goal.update(status='recovering', text_repair_run_id='prior')
        session = await SessionManager.create(workdir=str(tmp_path), metadata={'goal_mode':goal})
        scope = goal_mode.owner(session)
        monkeypatch.setattr(goal_api, 'scoped_session', AsyncMock(return_value=(session, scope)))
        monkeypatch.setattr(goal_api.goal_service, 'start', AsyncMock())
        def action(name, **params):
            return goal_api.goal_action(session.id, goal_api.GoalAction(
                action=name, goal_id='g', workspace_id=session.workspace_id, **params), None)
        if case != 'interrupted_repair':
            choice = {'question':'Choose a venue', 'type':'single', 'options':['Hilltop','Lakeside'],
                      'allow_custom':False, 'recommended_option':'Hilltop'}
            if case == 'question_then_error':
                choice['id'] = 'venue'
                batch = {'question':'Plan the event', 'type':'batch', 'questions':[choice]}
                question = await defer_question(session.id, scope, 'g', batch, 'q-call')
                repeated = await defer_question(session.id, scope, 'g', {
                    **batch, 'questions':[{**choice, 'recommended_option':'Lakeside'}]}, 'another-call')
                assert repeated.metadata['goal_question_id'] == question.metadata['goal_question_id']
                assert len(session.metadata['goal_mode']['questions']) == 1
                assert session.metadata['goal_mode']['questions'][0]['payload']['questions'][0]['recommended_option'] == 'Hilltop'
            else:
                question = await defer_question(session.id, scope, 'g', choice, 'q-call')
                assert session.metadata['goal_mode']['questions'][0]['payload']['recommended_option'] == 'Hilltop'
        await action('edit', revision=1, objective='new', criteria='second')
        if case == 'interrupted_repair':
            service = goal_mode.GoalModeService()
            monkeypatch.setattr(service, '_round', AsyncMock())
            SessionManager._sessions = {}
            SessionManager._loaded = False
            session = await SessionManager.get(session.id, **scope)
            await service.tick((session.id, 'g'))
            assert session.metadata['goal_mode']['status'] == 'needs_input'
            assert '修订被中断' in session.metadata['goal_mode']['reason']
            service._round.assert_not_called()
            return
        if case == 'question_with_review':
            monkeypatch.setattr(goal_mode.TaskRuntimeStore, 'list', lambda **_: [dict(status='waiting_review', runtime_kind='agent_tool')])
        if case == 'error_with_open_tool':
            monkeypatch.setattr(goal_mode.TaskRuntimeStore, 'list', lambda **_: [dict(status='running', runtime_kind='tool')])
        failed = case in {'question_then_error', 'error_with_open_tool'}
        with_result = case.startswith('result_')
        if with_result:
            remote = dict(status='waiting_external', runtime_kind='mcp_job')
            monkeypatch.setattr(goal_mode.TaskRuntimeStore, 'list', lambda **_: [remote])
            old_status = goal_mode.waiting_state(session)
            if case == 'result_before_settle':
                remote['status'] = 'completed'
        await goal_mode.change_goal(session.id, scope, 'g', expected_status='running', round_revision=1,
                                    status=old_status if with_result else 'needs_input', waiting_questions=not (failed or with_result),
                                    round_failed=failed, resume_on_guidance=failed)
        control = {'result_while_paused': 'paused', 'result_at_budget': 'budget_exhausted'}.get(case)
        if with_result and case != 'result_before_settle':
            service = goal_mode.GoalModeService()
            monkeypatch.setattr(service, '_round', AsyncMock())
            assert session.metadata['goal_mode']['status'] == 'waiting_external'
            if control == 'paused':
                await action('pause')
            elif control == 'budget_exhausted':
                await goal_mode.change_goal(session.id, scope, 'g', deadline=time.time() - 1)
            remote['status'] = 'completed'
            await service.tick((session.id, 'g'))
            service._round.assert_not_called()
        assert session.metadata['goal_mode']['status'] == (control or 'needs_input')
        answer = json.dumps({'venue':'Lakeside'}) if case == 'question_then_error' else 'Lakeside'
        answered = await action('answer', answers={question.metadata['goal_question_id']:answer})
        expected = 'ready' if with_result or case in {'question', 'question_then_error'} else 'needs_input'
        assert answered['goal']['status'] == (control or expected)
        assert answered['goal']['rounds_used'] == 2 and answered['goal']['questions'][0]['answer'] == answer
    asyncio.run(exercise())


@pytest.mark.parametrize("revoked", ["permission", "route", "current_config", "target_tool"])
@pytest.mark.parametrize("phase", ["contract", "queue_preparation", "claim_write"])
def test_goal_review_respects_permission_revoked_before_queue_write(tmp_path, monkeypatch, revoked, phase):
    from types import SimpleNamespace
    from tcode_agent.config.manager import ConfigManager
    from tcode_agent.runtime.shared_tracker import SharedTracker
    from tcode_agent.server import _shared, goal_computation

    for key in ("TCODE_WORKDIR", "TCODE_CONFIG_ROOT"):
        monkeypatch.setenv(key, str(tmp_path))
    monkeypatch.setenv("TCODE_SHARED_TRACKER_DB_PATH", str(tmp_path / "fixture-tracker.sqlite"))
    monkeypatch.setattr(SessionManager, "_sessions", {})
    monkeypatch.setattr(SessionManager, "_loaded", False)
    monkeypatch.setattr(SessionManager, "_lock", None)
    allowed = True
    submit = "mcp_job-protocol-mcp_submit_job"
    target = "simple-demo-mcp"
    target_tool = f"mcp_{target}_echo_text"
    initial = {"agent": {"build": {"permission": {submit: "allow"}}}}
    config_path = tmp_path / "tcode.json"
    config_path.write_text(json.dumps(initial))

    def revoke():
        nonlocal allowed
        allowed = False
        if revoked in {"current_config", "target_tool"}:
            rules = {submit: "deny"} if revoked == "current_config" else {submit: "allow", target_tool: "deny"}
            config_path.write_text(json.dumps({"agent": {"build": {"permission": rules}}}))

    agent = SimpleNamespace(_resolve_permission_action=lambda _: "deny" if revoked == "permission" and not allowed else "allow")
    monkeypatch.setattr(goal_mode.ServerState, "get_or_create_agent", lambda *a, **kw: agent)
    monkeypatch.setattr(goal_mode.ServerState, "is_running", lambda _: False)
    monkeypatch.setattr("tcode_agent.mcp.route_permissions.get_agent_allowed_routed_servers",
                        lambda _: set() if revoked == "route" and not allowed else {target})

    async def validate(**_):
        if phase == "contract":
            revoke()

    original_change = goal_computation.change_goal

    async def change(*args, **kwargs):
        result = await original_change(*args, **kwargs)
        if phase == "claim_write" and any(v["status"] == "claimed" for v in kwargs.get("computation_reviews", {}).values()):
            revoke()
        return result

    writes = Mock()

    async def queue(*args, admission, **kwargs):
        if phase == "queue_preparation":
            revoke()
        try:
            async with admission():
                writes()
        except PermissionError as exc:
            return {"status": "failed", "error": str(exc)}
        return {"status": "queued", "identifier": "LOCAL-fixture"}

    enqueue = AsyncMock(side_effect=queue)
    monkeypatch.setattr("tcode_agent.mcp._proxy._validate_target_args_contract", validate)
    monkeypatch.setattr(goal_computation, "change_goal", change)
    monkeypatch.setattr(_shared, "_enqueue_approved_proxy_review", enqueue)

    async def exercise():
        goal = dict(id="g", status="needs_input", objective="回显合成文本", criteria="收到真实回显", deadline=time.time()+90,
                    max_rounds=4, rounds_used=1, steps_per_round=3, updated_at=time.time(), run_ids=["prior"])
        session = await SessionManager.create(workdir=str(tmp_path), agent_name="build", metadata={"goal_mode": goal})
        review = SharedTracker.upsert_review(dict(id="echo-review", status="approved", tool_server=target,
            tool_name="echo_text", tool_args={"text": "fixture"}, review_data=dict(
                session_id=session.id, origin_request_id="prior", proxy_source="job_protocol_submit",
                goal_computation={"goal_id": "g", "max_submissions": 1})), session.workdir)
        with ConfigManager.bind_snapshot("fixture", initial, workdir=str(tmp_path)):
            result = await goal_computation.resume_approved_computation(review)
            assert ConfigManager.get_agent("build")["permission"][submit] == "allow"
        assert result["status"] == "failed" and not result["started"], result
        writes.assert_not_called()
        assert enqueue.await_count == int(phase != "contract")
        assert goal_mode.public_goal(session)["computation_reviews"][review["id"]]["status"] == "failed"
        assert not (await goal_computation.resume_approved_computation(review))["started"]
        writes.assert_not_called()

    asyncio.run(exercise())
