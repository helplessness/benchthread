"""One approved goal computation uses the existing durable async queue once."""
from __future__ import annotations

import asyncio
import time
from contextlib import AsyncExitStack, asynccontextmanager

from ..runtime.shared_tracker import SharedTracker
from ..runtime.workspace_registry import registry_workspace
from ..session.manager import SessionManager
from ..tools.base import ToolContext
from .goal_mode import public_goal, owner, change_goal, goal_budget_clock, sync_goal_mcp_clock
from .state import ServerState


async def auto_approve_computation(review, session):
    """Explicit per-goal opt-in; reserve its budget before recording approval."""
    from datetime import datetime, timezone
    from ._shared import _delegated_session_lock
    from ..runtime.task_runtime import TaskRuntimeStore
    async with _delegated_session_lock(f'goal-control:{session.id}'):
        session = await SessionManager.get(session.id, **owner(session))
        goal = public_goal(session)
        data = review.get('review_data') or {}
        if (not goal or not goal.get('auto_approve_reviews')
                or data.get('session_id') != session.id
                or goal['status'] not in {'ready', 'running', 'needs_input', 'waiting_external'}
                or goal_budget_clock(goal) >= goal['deadline'] or goal['rounds_used'] > goal['max_rounds']
                or (data.get('goal_computation') or {}).get('goal_id') != goal['id']
                or data.get('origin_request_id') not in goal.get('run_ids', [])):
            return False
        ids = list(goal.get('auto_approved_review_ids') or [])
        if review['id'] in ids or len(ids) >= goal.get('max_auto_computations', 3):
            return False
        current = SharedTracker.get_review(review_id=review['id'], workdir=session.workdir)
        if not current or current.get('status') != 'pending_review':
            return False
        await change_goal(session.id, owner(session), goal['id'], auto_approved_review_ids=[*ids, review['id']])
        current.update(status='approved', reviewer='goal-auto-policy', reviewed_at=datetime.now(timezone.utc).isoformat(), execution_disposition='execute_original')
        SharedTracker.upsert_review(current, session.workdir)
        TaskRuntimeStore.transition_linked_open([current['id'], current['identifier']], status='completed', phase='auto_approved', source='human_review', session_id=session.id, workdir=session.workdir)
        return True


def _resume_interrupted(review):
    # Prior versions already persisted this outcome on cancelled callbacks.
    return (review.get('resume_status') == 'skipped'
            and (review.get('resume_result') or {}).get('reason') == 'review_resume_outcome_unknown')


async def resume_approved_computation(review, *, decision='approved'):
    from ._shared import _approved_proxy_access_denial, _delegated_session_lock, _enqueue_approved_proxy_review

    data = review.get('review_data') or {}
    session_id = str(data.get('session_id') or '')
    # Serialize approval replays without blocking Pause/Stop during remote I/O.
    async with _delegated_session_lock(f'goal-computation:{session_id}'), AsyncExitStack() as scope:
        session = await SessionManager.get(session_id)
        goal = public_goal(session)
        grant = data.get('goal_computation') or {}
        if not session or not goal or grant.get('goal_id') != goal['id']:
            return {'status': 'skipped', 'reason': 'stale_goal', 'started': False}
        if data.get('origin_request_id') not in goal.get('run_ids', []):
            return {'status': 'skipped', 'reason': 'stale_goal_request', 'started': False}
        # Reload the durable decision, not the possibly stale approval callback.
        saved = SharedTracker.get_review(review_id=review.get('id', ''), workdir=session.workdir)
        if not saved or saved.get('status') != 'approved' or decision != 'approved':
            return {'status': 'skipped', 'reason': 'not_approved', 'started': False}
        saved_data = saved.get('review_data') or {}
        if (saved_data.get('session_id') != session_id
                or (saved_data.get('goal_computation') or {}).get('goal_id') != goal['id']
                or saved_data.get('origin_request_id') not in goal.get('run_ids', [])
                or saved_data.get('proxy_source') != 'job_protocol_submit'
                or (saved_data.get('goal_computation') or {}).get('max_submissions') != 1):
            return {'status': 'skipped', 'reason': 'invalid_goal_grant', 'started': False}
        review = saved
        key = str(review['id'])
        consumed = goal.get('computation_reviews', {}).get(key)
        if consumed:
            return {'status': consumed.get('status', 'claimed'), 'started': False,
                    'identifier': consumed.get('identifier', ''), 'reason': 'approval_already_consumed'}
        if _resume_interrupted(review):
            return {'status': 'skipped', 'reason': 'review_resume_outcome_unknown', 'started': False}
        if goal['status'] in {'paused', 'stopped', 'completed', 'budget_exhausted', 'waiting_data'}:
            return {'status': 'skipped', 'reason': 'goal_not_active', 'started': False}
        if ServerState.is_running(session_id):
            return {'status': 'queued', 'reason': 'waiting_for_goal_round', 'started': False}
        if goal_budget_clock(goal) >= goal['deadline'] or goal['rounds_used'] >= goal['max_rounds']:
            # Leave the grant unconsumed. An explicit extension can dispatch it
            # once, with a delivery round available and all live checks repeated.
            reason = ('需要预留一轮处理计算结果。已保留审批，增加轮次后再提交。'
                      if goal['rounds_used'] >= goal['max_rounds'] else '目标预算耗尽，已批准的计算尚未提交')
            await change_goal(session_id, owner(session), goal['id'], expected_updated_at=goal['updated_at'], status='budget_exhausted', reason=reason)
            return {'status': 'skipped', 'reason': 'goal_budget_exhausted', 'started': False}
        if goal.get('review_wait_started_at') is not None:
            async with _delegated_session_lock(f'goal-control:{session_id}'):
                latest = public_goal(await SessionManager.get(session_id, **owner(session)))
                if not latest or latest['id'] != goal['id'] or latest['status'] in {'paused', 'stopped', 'completed', 'budget_exhausted', 'waiting_data'}:
                    return {'status': 'skipped', 'reason': 'goal_not_active', 'started': False}
                goal = await change_goal(session_id, owner(session), goal['id'], review_wait_finished=True)
                if not goal:
                    return {'status': 'skipped', 'reason': 'stale_goal', 'started': False}
        if review.get('execution_disposition') == 'revise_before_execute':
            async with _delegated_session_lock(f'goal-control:{session_id}'):
                latest = public_goal(await SessionManager.get(session_id, **owner(session)))
                if not latest or latest['id'] != goal['id'] or latest['status'] in {'paused', 'stopped', 'completed', 'budget_exhausted', 'waiting_data'}:
                    return {'status': 'skipped', 'reason': 'goal_not_active', 'started': False}
                claims = dict(latest.get('computation_reviews') or {})
                claims[key] = {'status': 'revision_requested', 'max_submissions': 0}
                await change_goal(session_id, owner(session), goal['id'], computation_reviews=claims,
                                  status='ready', reason='按审核反馈修订计算申请，修订后须重新审核',
                                  guidance_note=str(review.get('resume_instruction') or review.get('comments') or ''), guidance_acknowledges_questions=False)
            return {'status': 'skipped', 'reason': 'revision_requested', 'started': False}

        # Approval callbacks and deferred dispatch can inherit a different workspace.
        scope.enter_context(registry_workspace(session.workdir))
        args = review.get('approved_tool_args_override') or review.get('tool_args') or {}
        async def reject(error, reason, *, cancelled=False):
            async with _delegated_session_lock(f'goal-control:{session_id}'):
                latest = public_goal(await SessionManager.get(session_id, **owner(session)))
                if latest and latest['id'] == goal['id']:
                    active = latest['status'] not in {'paused', 'stopped', 'completed', 'budget_exhausted', 'waiting_data'}
                    claims = dict(latest.get('computation_reviews') or {})
                    if (active or cancelled) and key not in claims:
                        claims[key] = {'status': 'cancelled' if cancelled else 'failed', 'max_submissions': 1}
                        await change_goal(session_id, owner(session), goal['id'], computation_reviews=claims,
                                          **({'status': 'needs_input', 'reason': reason} if active else {}))
            return {'status': 'failed', 'error': error, 'started': False}
        from ..governance.biosafety import evaluate_tool_call
        context = ToolContext(session_id, 'goal-review', session.agent_name or 'build', asyncio.Event(), extra={'workdir': session.workdir, **owner(session)})
        server_name = str(review['tool_server']).strip()
        tool_name = str(review['tool_name']).strip()
        denial = _approved_proxy_access_denial(context, server_name, tool_name)
        if denial:
            return await reject(*denial)
        safety = evaluate_tool_call(tool_name=f"mcp_{review['tool_server']}_{review['tool_name']}", arguments=args, context=context)
        if not safety.allowed:
            return await reject(safety.reason, safety.reason)
        from ..mcp._proxy import _validate_target_args_contract
        try:
            from .goal_research import check_goal_sources, input_revision
            expected_revision = saved_data['goal_computation'].get('input_revision') or input_revision(goal)
            try:
                await asyncio.to_thread(check_goal_sources, session, goal, expected_revision=expected_revision)
            except (ValueError, LookupError, OSError) as exc:
                return await reject('research_input_changed', f'已阻止提交，实验数据需要复核。{exc}')
            invalid = await _validate_target_args_contract(target_server=server_name, target_tool=tool_name, tool_args=args, context=context)
            if invalid is None:
                latest = public_goal(await SessionManager.get(session_id, **owner(session)))
        except asyncio.CancelledError:
            # Record the cancelled approval while still holding the dispatch lock.
            # This path has no queue receipt and must never start a second attempt.
            await reject('goal_review_validation_cancelled', '参数校验已取消，计算未提交；该审批不会再次派发', cancelled=True)
            raise
        if invalid is not None:
            return await reject(invalid.error or 'invalid_arguments', invalid.error or '获批参数不符合工具契约，未提交')
        if not latest or latest['id'] != goal['id'] or latest['status'] in {'paused', 'stopped', 'completed', 'budget_exhausted', 'waiting_data'}:
            return {'status': 'skipped', 'reason': 'goal_not_active', 'started': False}
        if goal_budget_clock(latest, time.time()) >= latest['deadline'] or latest['rounds_used'] >= latest['max_rounds']:
            await change_goal(session_id, owner(session), goal['id'], expected_updated_at=latest['updated_at'], status='budget_exhausted', reason='参数核对期间目标预算耗尽，未提交计算')
            return {'status': 'skipped', 'reason': 'goal_budget_exhausted', 'started': False}
        denial = _approved_proxy_access_denial(context, server_name, tool_name)
        if denial:
            return await reject(*denial)

        @asynccontextmanager
        async def admission():
            # Only the durable queue write holds the control lock. Artifact
            # imports and service calls happen before it; refresh happens after.
            async with _delegated_session_lock(f'goal-control:{session_id}'):
                snapshot = await SessionManager.get(session_id, **owner(session))
                current = public_goal(snapshot)
                if not current or current['id'] != goal['id'] or current['status'] in {'paused', 'stopped', 'completed', 'budget_exhausted', 'waiting_data'}:
                    raise RuntimeError('goal_not_active')
                if goal_budget_clock(current, time.time()) >= current['deadline'] or current['rounds_used'] >= current['max_rounds']:
                    await change_goal(session_id, owner(session), goal['id'], status='budget_exhausted', reason='提交前目标预算耗尽，未提交计算')
                    raise RuntimeError('goal_budget_exhausted')
                claims = dict(current.get('computation_reviews') or {})
                if key in claims:
                    raise RuntimeError('approval_already_consumed')
                # Contract reads and file staging may have taken minutes.
                # Recheck the exact approved inputs before consuming the grant.
                try:
                    await asyncio.to_thread(check_goal_sources, snapshot, current, expected_revision=expected_revision)
                except (ValueError, LookupError, OSError) as exc:
                    raise RuntimeError(f'已阻止提交，实验数据需要复核。{exc}') from exc
                denial = _approved_proxy_access_denial(context, server_name, tool_name)
                if denial:
                    raise PermissionError(denial[1])
                # Claim BEFORE the queue write: ambiguous failures never retry.
                claims[key] = {'status': 'claimed', 'max_submissions': 1}
                await change_goal(session_id, owner(session), goal['id'], computation_reviews=claims)
                denial = _approved_proxy_access_denial(context, server_name, tool_name)
                if denial:
                    raise PermissionError(denial[1])
                # Check the deadline after persistence and the live policy read.
                if goal_budget_clock(current, time.time()) >= current['deadline']:
                    await change_goal(session_id, owner(session), goal['id'], status='budget_exhausted', reason='授权写盘期间目标预算耗尽，未提交计算')
                    raise RuntimeError('goal_budget_exhausted')
                yield

        result = await _enqueue_approved_proxy_review(review, session_id=session_id,
                    agent_name=session.agent_name or 'build', workdir=session.workdir, owner=owner(session), admission=admission)
        result = result or {'status': 'failed', 'error': 'invalid_goal_computation_review'}
        accepted = result.get('status') in {'queued', 'deduped'} and bool(result.get('identifier'))
        durable = (accepted and result.get('tracker') == 'sqlite'
                   and result.get('identifier_kind') == 'local_acceptance_id'
                   and str(result['identifier']).startswith('LOCAL-'))
        def finish(current):
            latest = public_goal(current)
            if not latest or latest['id'] != goal['id']:
                return
            claims = dict(latest.get('computation_reviews') or {})
            if accepted or key in claims or result.get('error') not in {'goal_not_active', 'goal_budget_exhausted'}:
                claims[key] = {'status': result.get('status', 'failed'), 'identifier': result.get('identifier', ''),
                               'max_submissions': 1, 'tool': tool_name, 'server': server_name,
                               **({'accepted_at': time.time()} if accepted else {}),
                               **({'await_receipt': True} if durable else {})}
            latest['computation_reviews'] = claims
            # Only a fresh durable admission arms preparation. Replayed approvals,
            # deduplication and legacy tasks must not schedule another attempt.
            if durable and result.get('status') == 'queued' and not result.get('interrupted_after_acceptance'):
                latest['pending_preparation_job'] = result['identifier']
            if latest['status'] not in {'paused', 'stopped', 'completed', 'budget_exhausted', 'waiting_data'}:
                latest.update(status='waiting_external' if accepted else 'needs_input',
                              reason='已批准的一次计算已受理，等待结果；不会重复提交' if accepted else str(result.get('error') or '计算未受理，请检查后重新申请'))
            latest['updated_at'] = time.time()
            # Record acceptance without a second, fallible runtime-store read.
            # The supervisor reconciles the live job(s) on its next tick.
            sync_goal_mcp_clock(current, latest, latest['status'], latest['updated_at'],
                                accepted_identifier=result.get('identifier') if accepted else None)
            current.metadata['goal_mode'] = latest
        try:
            await SessionManager.mutate(session_id, finish, **owner(session))
        except asyncio.CancelledError:
            if not accepted:
                raise
            result['interrupted_after_acceptance'] = True
            # Retry only the idempotent recording of this already accepted receipt.
            await SessionManager.mutate(session_id, finish, **owner(session))
        resume_status = 'completed' if accepted else 'skipped' if result.get('status') == 'submission_unknown' else 'failed'
        return {'status': resume_status, 'started': accepted,
                'session_id': session_id, 'approved_action': result}


async def dispatch_approved_computations(session):
    """A paused approval is deferred until explicit Resume; ordinary goals bypass."""
    goal = public_goal(session)
    if not goal or goal['status'] not in {'ready', 'waiting_external', 'recovering', 'needs_input'}:
        return
    if goal.get('auto_approve_reviews'):
        for pending in SharedTracker.load_review_store(session.workdir, status='pending_review')['reviews']:
            if (pending.get('review_data') or {}).get('session_id') == session.id:
                await auto_approve_computation(pending, session)
    for review in SharedTracker.load_review_store(session.workdir, status='approved')['reviews']:
        data = review.get('review_data') or {}
        if (data.get('session_id') == session.id
                and (data.get('goal_computation') or {}).get('goal_id') == goal['id']
                and not _resume_interrupted(review)
                and review.get('id') not in goal.get('computation_reviews', {})):
            result = await resume_approved_computation(review)
            current = SharedTracker.get_review(review_id=review['id'], workdir=session.workdir)
            if current:
                current.update(resume_status=result.get('status', 'failed'), resume_result=result)
                SharedTracker.upsert_review(current, session.workdir)
