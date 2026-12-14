"""Owner-scoped views of existing Job Protocol records. Never poll or submit here."""
from __future__ import annotations

import math
from datetime import datetime

from ..runtime.task_runtime import TaskRuntimeStore

LIVE = {'queued', 'running', 'waiting_external', 'collecting'}


def accepted_ids(goal):
    return {row['identifier'] for row in (goal.get('computation_reviews') or {}).values()
            if row.get('status') in {'queued', 'deduped'} and row.get('identifier')}


def remember_goal_messages(session, goal, *, completion=None):
    """Retain identifiers and a display-only completion receipt, never grants or active goals."""
    stages = list(goal.get('stage_message_ids') or [])
    runs = list(goal.get('run_ids') or [])
    jobs = sorted(accepted_ids(goal))
    if stages or runs or jobs or completion:
        record = dict(stages=stages, run_ids=runs, job_ids=jobs)
        if completion:
            record['completion'] = completion
        session.metadata.setdefault('past_goal_messages', {})[goal['id']] = record


def past_goal_ids(session):
    history = ((session.metadata or {}).get('past_goal_messages') or {}).values()
    return ({rid for item in history for rid in item['run_ids']},
            {job for item in history for job in item['job_ids']},
            {mid for item in history for mid in item['stages']})


def awaiting_receipts(session, goal, records):
    """A durable local acceptance survives a missing runtime projection or failed sync.

    Legacy adapters without per-job delivery still use their own runtime finalization.
    An explicit failed/cancelled remote outcome may be reported as such, never retried here.
    """
    outstanding = {row['identifier'] for row in (goal.get('computation_reviews') or {}).values()
                   if row.get('await_receipt') and row.get('status') in {'queued', 'deduped'} and row.get('identifier')}
    for row in records:
        if not owned_job(session, goal, row):
            continue
        if row.get('phase') in {'sync_failed', 'sync_retry_wait'}:
            outstanding.add(job_id(row))
        elif row.get('status') in {'cancelled', 'canceled', 'failed', 'terminated'}:
            outstanding.discard(job_id(row))
    if outstanding:
        outstanding.difference_update(event['identifier'] for event in owned_events(session, goal)
                                      if event.get('status') in {'completed', 'failed', 'cancelled', 'canceled', 'terminated'})
    return outstanding


def job_id(row):
    return row.get('external_id') or (row.get('metadata') or {}).get('identifier')


def owned_job(session, goal, row):
    if row.get('runtime_kind') != 'mcp_job' or row.get('session_id') != session.id or not job_id(row):
        return False
    meta = row.get('metadata') or {}
    scope = meta.get('owner') or {}
    if any(scope.get(k) and scope[k] != getattr(session, k, None)
           for k in ('tenant_id', 'user_id', 'workspace_id')):
        return False
    origin = meta.get('origin_request_id')
    return origin in goal.get('run_ids', []) if origin else job_id(row) in accepted_ids(goal)


def scoped_records(session, records):
    """Exclude positively identified unrelated computations, never an ambiguous review or tool."""
    goal = (session.metadata or {}).get('goal_mode')
    if not goal:
        return records
    foreign = {job_id(row) for row in records if row.get('runtime_kind') == 'mcp_job'
               and job_id(row) and (row.get('metadata') or {}).get('origin_request_id')
               and not owned_job(session, goal, row)}
    foreign.difference_update(job_id(row) for row in records if owned_job(session, goal, row))
    if not foreign:
        return records
    result = []
    for row in records:
        if row.get('status') in LIVE:
            if row.get('runtime_kind') == 'mcp_job' and job_id(row) in foreign:
                continue
            if row.get('runtime_kind') == 'agent_tool' and row.get('status') == 'waiting_external':
                meta = row.get('metadata') or {}
                ref = (meta.get('external_refs') or meta.get('result_metadata') or {}).get('identifier')
                if ref in foreign:
                    continue
        result.append(row)
    return result


def matching_events(session, runs, ids):
    for event in (getattr(session, 'metadata', None) or {}).get('async_completion_events') or []:
        if not isinstance(event, dict) or event.get('session_id') != session.id or not event.get('identifier'):
            continue
        scope = event.get('owner') or {}
        if not isinstance(scope, dict) or any(
                any(source.get(k) and source[k] != getattr(session, k, None) for source in (event, scope))
                for k in ('tenant_id', 'user_id', 'workspace_id')):
            continue
        origin = event.get('origin_request_id')
        if (origin in runs if origin else event['identifier'] in ids):
            yield event


def owned_events(session, goal):
    return matching_events(session, goal.get('run_ids', []), accepted_ids(goal))


def received_goal_results(session, goal):
    """Only successfully validated receipts, not local completion flags."""
    for event in owned_events(session, goal):
        receipt = event.get('result_receipt') or {}
        if (event.get('status') == 'completed' and isinstance(receipt, dict)
                and receipt.get('validated') is True
                and receipt.get('status') in ('completed', 'succeeded', 'success', 'done')
                and not event.get('error_summary') and not receipt.get('target_is_error')
                and receipt.get('rejected_artifact_count') == 0):
            yield event['identifier']


def _stamp(value):
    try:
        value = float(value)
        if not math.isfinite(value) or value <= 0:
            return None
        return value / 1000 if value > 10_000_000_000 else value
    except (ValueError, TypeError):
        try:
            return datetime.fromisoformat(str(value).replace('Z', '+00:00')).timestamp()
        except (ValueError, OSError, OverflowError):
            return None


def job_snapshot(session, goal):
    """Join local status and delivery by acceptance id. No arguments, tokens or raw results."""
    jobs = {}
    for claim in (goal.get('computation_reviews') or {}).values():
        if claim.get('identifier') and claim.get('status') in {'queued', 'deduped'}:
            key = claim['identifier']
            jobs[key] = dict(identifier=key, status='unknown', server=claim.get('server', ''),
                             tool=claim.get('tool', ''), created_at=claim.get('accepted_at'))
    try:
        records = TaskRuntimeStore.list(session_id=session.id, runtime_kind='mcp_job', workdir=session.workdir)
        source = 'local_snapshot'
    except (OSError, ValueError, TypeError):
        records, source = [], 'unavailable'
    for row in records:
        if not owned_job(session, goal, row):
            continue
        key = job_id(row)
        meta = row.get('metadata') or {}
        item = jobs.setdefault(key, dict(identifier=key))
        item.update(status=row.get('status') or 'unknown', phase=row.get('phase', ''),
                    server=meta.get('target_server') or meta.get('server_name') or item.get('server', ''),
                    tool=meta.get('target_tool') or row.get('tool_name') or item.get('tool', ''),
                    created_at=_stamp(row.get('created_at')) or item.get('created_at'),
                    updated_at=_stamp(row.get('updated_at')),
                    heartbeat_at=_stamp(meta.get('last_heartbeat_at')),
                    sync_error=bool(row.get('phase') in {'sync_failed', 'sync_retry_wait'} or meta.get('sync_last_error')
                                    or meta.get('sync_status') in {'failed', 'retrying', 'sync_failed', 'retry_wait'}))
    received = set(received_goal_results(session, goal))
    for event in owned_events(session, goal):
        key = event['identifier']
        item = jobs.setdefault(key, dict(identifier=key))
        item.update(status=event.get('status') or item.get('status') or 'unknown',
                    server=event.get('target_server') or item.get('server', ''),
                    tool=event.get('target_tool') or item.get('tool', ''),
                    validated=key in received, artifacts=len(event.get('artifacts') or []),
                    received_at=_stamp(event.get('created_at')), sync_error=False)
    for identifier in awaiting_receipts(session, goal, records):
        if identifier in jobs and jobs[identifier].get('status') not in LIVE:
            jobs[identifier]['pending_receipt'] = True
    items = sorted(jobs.values(), key=lambda item: (item.get('created_at') or 0, item['identifier']))
    return dict(source=source, jobs=items,
                active=sum(j['status'] in LIVE - {'collecting'} for j in items),
                collecting=sum(j['status'] == 'collecting' for j in items),
                observed_at=max((j.get('updated_at') or j.get('received_at') or 0 for j in items), default=0) or None)
