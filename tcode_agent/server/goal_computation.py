"""One approved goal computation uses the existing durable async queue once."""
from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from contextlib import AsyncExitStack, asynccontextmanager

from ..runtime.shared_tracker import SharedTracker
from ..runtime.workspace_registry import registry_workspace
from ..session.manager import SessionManager
from ..tools.base import ToolContext
from .goal_jobs import unresolved_claims
from .goal_mode import public_goal, owner, change_goal, goal_budget_clock, sync_goal_mcp_clock
from .state import ServerState


async def auto_approve_computation(review, session):
    """Explicit per-goal opt-in; reserve its budget before recording approval."""
    from datetime import datetime, timezone
    from ._shared import _delegated_session_lock
    from ..runtime.task_runtime import TaskRuntimeStore
    from ..research.experiment_rounds import is_round_review
    if is_round_review(review.get("review_data") or {}):
        return False
    async with _delegated_session_lock(f'goal-control:{session.id}'):
        session = await SessionManager.get(session.id, **owner(session))
        goal = public_goal(session)
        data = review.get('review_data') or {}
        if (not goal or not goal.get('auto_approve_reviews')
                or (data.get('goal_computation') or {}).get("research_execution")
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


_HELD = {'paused', 'stopped', 'completed', 'budget_exhausted', 'waiting_data'}
_CHECK_SUBMISSION = '暂时无法确认计算是否已受理。请核对作业列表，系统不会重复提交。'


def _record_acceptance(session, goal, key, claim, *, prepare=False):
    from ..task.outcome_planner import requests_workspace_work

    goal.setdefault('computation_reviews', {})[key] = claim
    # The optional preparation turn only has file tools. Pure remote
    # experiments should wait without spending a turn or proposing file I/O.
    if prepare and (goal.get('files') or requests_workspace_work(
            '\n'.join([goal['objective'], goal['criteria'], *(goal.get('guidance') or [])]))):
        goal['pending_preparation_job'] = claim['identifier']
    if goal['status'] not in _HELD:
        goal.update(status='waiting_external', reason='计算已受理，收到结果后继续处理')
    goal['updated_at'] = time.time()
    # A restart may be days later. Only a confirmed assignment can restore
    # this interval. A manual pause must still settle at the actual wall time.
    start = goal['updated_at']
    if claim.get('recovered') and goal['status'] == 'waiting_external':
        start = min(start, claim['accepted_at'])
    sync_goal_mcp_clock(session, goal, goal['status'], start, accepted_identifier=claim['identifier'])
    session.metadata['goal_mode'] = goal


def _confirmed_reservation(session, goal, key, claim):
    """Join a consumed grant to its exact tracker row. Never search by tool or arguments."""
    review = SharedTracker.get_review(review_id=key, workdir=session.workdir)
    if not review or review['status'] != 'approved' or review.get('execution_disposition') == 'revise_before_execute':
        return None
    data = review.get('review_data') or {}
    grant = data.get('goal_computation') or {}
    origin = data.get('origin_request_id')
    scope = owner(session)
    if (data.get('session_id') != session.id or data.get('proxy_source') != 'job_protocol_submit'
            or any(data.get(k) and data[k] != v for k, v in scope.items())
            or grant.get('goal_id') != goal['id'] or grant.get('max_submissions') != 1
            or not origin or origin not in goal.get('run_ids', [])):
        return None
    reservation = claim.get('reservation') or {}
    if reservation and reservation.get('origin') != origin:
        return None
    # Pre-reservation versions sometimes persisted the exact acceptance in the
    # review callback. A tool/session match alone would be ambiguous.
    prior = (review.get('resume_result') or {}).get('approved_action') or {}
    task_id = reservation.get('task_id') or prior.get('id')
    identifier = reservation.get('identifier') or prior.get('identifier')
    if not task_id or not identifier or not identifier.startswith('LOCAL-'):
        return None
    if any(prior.get(k) and prior[k] != v for k, v in (('id', task_id), ('identifier', identifier))):
        return None
    task = SharedTracker.get_task(task_id=task_id, workdir=session.workdir)
    if not task or task.get('identifier') != identifier or task.get('session_id') != session.id:
        return None
    workspace = task.get('workspace') or {}
    generation = session.metadata.get('workspace_generation')
    deduped = reservation.get('deduped', prior.get('status') == 'deduped')
    task_origin = (task.get('resume_data') or {}).get('origin_request_id')
    if (any(workspace.get(k) != v for k, v in scope.items())
            or (generation and workspace.get('workspace_generation') != generation)
            or (task_origin != origin and not (deduped and task_origin in goal.get('run_ids', [])))
            or task.get('tool_server') != review.get('tool_server') or task.get('tool_name') != review.get('tool_name')):
        return None
    return dict(status='deduped' if deduped else 'queued', max_submissions=1, identifier=identifier,
                accepted_at=reservation.get('claimed_at') or time.time(), server=task['tool_server'],
                tool=task['tool_name'], await_receipt=True, recovered=True)


async def _reconcile_claims(session, goal):
    from ._shared import _delegated_session_lock
    async with _delegated_session_lock(f'goal-computation:{session.id}'):
        current = await SessionManager.get(session.id, **owner(session))
        latest = public_goal(current)
        if not latest or latest['id'] != goal['id']:
            return
        for key, claim in unresolved_claims(latest).items():
            confirmed = await asyncio.to_thread(_confirmed_reservation, current, latest, key, claim)
            if not confirmed and claim['status'] == 'submission_unknown' and latest['status'] in _HELD | {'needs_input'}:
                continue

            def reconcile(stored):
                updated = public_goal(stored)
                if (not updated or updated['id'] != goal['id']
                        or unresolved_claims(updated).get(key) != claim):
                    return
                if confirmed:
                    # No preparation, replay of the grant, or extra delivery round.
                    _record_acceptance(stored, updated, key, confirmed)
                else:
                    updated['computation_reviews'][key]['status'] = 'submission_unknown'
                if unresolved_claims(updated) and updated['status'] not in _HELD:
                    updated.update(status='needs_input', reason=_CHECK_SUBMISSION)
                updated['updated_at'] = time.time()
                stored.metadata['goal_mode'] = updated

            await SessionManager.mutate(session.id, reconcile, **owner(session))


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
            from .goal_research import check_goal_sources, input_revision, verify_computation_binding
            expected_revision = saved_data['goal_computation'].get('input_revision') or input_revision(goal)
            try:
                await asyncio.to_thread(verify_computation_binding, session, goal, saved_data["goal_computation"],
                                        server_name, tool_name, args)
                await asyncio.to_thread(check_goal_sources, session, goal, expected_revision=expected_revision)
            except (ValueError, LookupError, OSError) as exc:
                return await reject('research_input_changed', f'已阻止提交，实验数据需要复核。{exc}')
            invalid = await _validate_target_args_contract(target_server=server_name, target_tool=tool_name, tool_args=args, context=context)
            expected = saved_data["goal_computation"].get("tool_version")
            if invalid is None and expected:
                from ..presentation.research_result import version_for
                if version_for(context, server_name, tool_name) != expected:
                    return await reject("tool_version_changed", "审批后的工具版本已变化，请重新核对。")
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
        async def admission(*, task_id='', identifier='', deduped=False):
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
                    await asyncio.to_thread(verify_computation_binding, snapshot, current, saved_data["goal_computation"],
                                            server_name, tool_name, args)
                    await asyncio.to_thread(check_goal_sources, snapshot, current, expected_revision=expected_revision)
                except (ValueError, LookupError, OSError) as exc:
                    raise RuntimeError(f'已阻止提交，实验数据需要复核。{exc}') from exc
                denial = _approved_proxy_access_denial(context, server_name, tool_name)
                if denial:
                    raise PermissionError(denial[1])
                # Claim BEFORE the queue write: ambiguous failures never retry.
                # Bind the proposed queue identity to this grant *before* the
                # SQLite commit. A reservation is never proof of acceptance.
                claims[key] = {'status': 'claimed', 'max_submissions': 1,
                               'reservation': {'task_id': task_id, 'identifier': identifier,
                                               'deduped': deduped, 'origin': saved_data['origin_request_id'],
                                               'claimed_at': time.time()}}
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
            if accepted:
                claim = dict(status=result['status'], identifier=result['identifier'], max_submissions=1,
                             tool=tool_name, server=server_name, accepted_at=time.time())
                if durable:
                    claim['await_receipt'] = True
                prepare = durable and result['status'] == 'queued' and not result.get('interrupted_after_acceptance')
                _record_acceptance(current, latest, key, claim, prepare=prepare)
                return
            claims = dict(latest.get('computation_reviews') or {})
            if result.get('status') == 'submission_unknown' and key in claims:
                claims[key] = {**claims[key], 'status': 'submission_unknown'}
            elif key in claims or result.get('error') not in {'goal_not_active', 'goal_budget_exhausted'}:
                claims[key] = {'status': result.get('status', 'failed'), 'identifier': result.get('identifier', ''),
                               'max_submissions': 1, 'tool': tool_name, 'server': server_name}
            latest['computation_reviews'] = claims
            if latest['status'] not in _HELD:
                latest.update(status='needs_input', reason=str(result.get('error') or '计算未受理，请检查后重新申请'))
            latest['updated_at'] = time.time()
            sync_goal_mcp_clock(current, latest, latest['status'], latest['updated_at'])
            current.metadata['goal_mode'] = latest
        try:
            await SessionManager.mutate(session_id, finish, **owner(session))
        except (OSError, sqlite3.Error):
            if not durable:
                raise
            # The original queue write succeeded. An immediate reconciliation
            # is only a hint; the next startup/sweep uses the persisted identity.
            from .goal_mode import goal_service
            logging.getLogger(__name__).exception('Goal acceptance link pending recovery for session %s', session_id)
            goal_service.wake(session_id, goal['id'])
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
    if goal and unresolved_claims(goal) and goal['status'] not in {'completed', 'stopped', 'running'}:
        await _reconcile_claims(session, goal)
        session = await SessionManager.get(session.id, **owner(session))
        goal = public_goal(session)
        if not goal or unresolved_claims(goal):
            return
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
