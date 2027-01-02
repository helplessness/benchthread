"""Owner-scoped views of existing Job Protocol records. Never poll or submit here."""
from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
from datetime import datetime

from ..runtime.task_runtime import TaskRuntimeStore

LIVE = {'queued', 'running', 'waiting_external', 'collecting'}
TERMINAL = {'completed', 'failed', 'cancelled', 'canceled', 'terminated'}


def unresolved_claims(goal):
    return {key: claim for key, claim in (goal.get('computation_reviews') or {}).items()
            if claim.get('status') in {'claimed', 'submission_unknown'}}


def accepted_ids(goal):
    return {row['identifier'] for row in (goal.get('computation_reviews') or {}).values()
            if row.get('status') in {'queued', 'deduped'} and row.get('identifier')}


def matches_goal_result(goal, origin, identifier):
    """Use a saved job ID only when the original request ID is unavailable."""
    if not isinstance(goal, dict) or not identifier:
        return False
    if origin:
        return origin in (goal.get('run_ids') or [])
    return any(row.get('identifier') == identifier for row in (goal.get('computation_reviews') or {}).values())


def remember_goal_messages(session, goal, *, completion=None):
    """Retain identifiers and a display-only completion receipt, never grants or active goals."""
    stages = list(goal.get('stage_message_ids') or [])
    runs = list(goal.get('run_ids') or [])
    jobs = sorted(accepted_ids(goal) | set(goal.get('job_receipts') or {}))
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
        outstanding.difference_update(event['identifier'] for event in owned_events(session, goal))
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
    """A terminal receipt supersedes a stale queue projection, never an unrelated review."""
    goal = (session.metadata or {}).get('goal_mode')
    if not goal:
        return records
    foreign = {job_id(row) for row in records if row.get('runtime_kind') == 'mcp_job'
               and job_id(row) and (row.get('metadata') or {}).get('origin_request_id')
               and not owned_job(session, goal, row)}
    foreign.difference_update(job_id(row) for row in records if owned_job(session, goal, row))
    settled = {event['identifier'] for event in owned_events(session, goal)
               if event.get('status') != 'completed' or _validated(event)}
    if not foreign and not settled:
        return records
    result = []
    for row in records:
        if row.get('status') in LIVE:
            if row.get('runtime_kind') == 'mcp_job' and (job_id(row) in foreign or (
                    job_id(row) in settled and owned_job(session, goal, row))):
                continue
            if row.get('runtime_kind') == 'agent_tool' and row.get('status') == 'waiting_external':
                meta = row.get('metadata') or {}
                ref = (meta.get('external_refs') or meta.get('result_metadata') or {}).get('identifier')
                if ref in foreign or ref in settled:
                    continue
        result.append(row)
    return result


def matching_events(session, runs, ids, *, events=None):
    if events is None:
        events = (getattr(session, 'metadata', None) or {}).get('async_completion_events') or []
    for event in events:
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


def _validated(event):
    receipt = event.get('result_receipt') or {}
    return (event.get('status') == 'completed' and isinstance(receipt, dict)
            and (not receipt.get('job_id') or receipt['job_id'] == event.get('job_id'))
            and receipt.get('validated') is True
            and receipt.get('status') in ('completed', 'succeeded', 'success', 'done')
            and not event.get('error_summary') and not receipt.get('target_is_error')
            and receipt.get('rejected_artifact_count') == 0)


def _handed_off(event):
    # The watcher writes twice, before and after the continuation is stored.
    # Older notifications omitted delivery_status. Keep those usable.
    return event.get('status') in TERMINAL and event.get('delivery_status') != 'pending'


def _inline_result(event):
    from ..runtime.async_completion import INLINE_RESULT_MAX_BYTES, compact_job_result

    receipt = event.get('result_receipt') or {}
    if (not _validated(event) or not event.get('job_id')
            or receipt.get('job_id') != event['job_id']):
        return ''
    text = receipt.get('inline_json')
    if not isinstance(text, str) or not text or len(text) > INLINE_RESULT_MAX_BYTES:
        return ''
    try:
        return compact_job_result(json.loads(text))
    except (ValueError, RecursionError):
        return ''


def _conflicting_receipts(first, other):
    """Same acceptance number must identify one job and one complete result."""
    if any(first.get(k) and other.get(k) and first[k] != other[k]
           for k in ('job_id', 'target_server', 'target_tool')):
        return True
    left, right = _inline_result(first), _inline_result(other)
    if left and right and left != right:
        return True
    a, b = (row['result_receipt'].get('reproduction') for row in (first, other))
    return bool(a and b and a != b)


def verified_acceptances(session, goal):
    """A partial replay can add detail. An ambiguous binding cannot authorize research."""
    expected = accepted_ids(goal)
    runs = set(goal.get('run_ids') or [])
    events, invalid = {}, set()
    pinned = (goal.get('job_receipts') or {}).values()
    for source in (pinned, None):
        for event in matching_events(session, runs, expected, events=source):
            key = event['identifier']
            if key not in expected or not _handed_off(event) or not _validated(event):
                continue
            if event.get('_receipt_conflict'):
                invalid.add(key)
            if not event.get('job_id') or event['result_receipt'].get('job_id') != event['job_id']:
                continue
            previous = events.setdefault(key, event)
            if previous is not event and _conflicting_receipts(previous, event):
                invalid.add(key)
    for claim in (goal.get('computation_reviews') or {}).values():
        key = claim.get('identifier')
        if key not in events or claim.get('status') not in {'queued', 'deduped'}:
            continue
        for attr in ('server', 'tool'):
            if claim.get(attr) and claim[attr] != events[key].get('target_' + attr):
                invalid.add(key)
    return {key: value for key, value in events.items() if key not in invalid}


def retain_goal_receipts(session, goal, events):
    """Pin verified outcomes and small result data, never the transport envelope."""
    runs, ids = set(goal.get('run_ids') or []), accepted_ids(goal)
    receipts = goal.setdefault('job_receipts', {})
    for event in matching_events(session, runs, ids, events=events):
        if not _handed_off(event):
            continue
        key = event['identifier']
        old = receipts.get(key)
        checked = _validated(event)
        if old and _validated(old) and checked and _conflicting_receipts(old, event):
            # Keep the original record for display, without treating it as a unique receipt.
            receipts[key] = {**old, '_receipt_conflict': True}
            continue
        if old and _validated(old) and not checked:
            # A late, sparse replay must not invalidate an already checked result.
            continue
        receipt = event.get('result_receipt') or {}
        item = {k: event[k] for k in ('identifier', 'session_id', 'origin_request_id', 'status',
                                      'created_at', 'target_server', 'target_tool') if event.get(k)}
        if checked:
            item.update({k: event[k] for k in ('output_path', 'output_abs_path', 'artifacts') if event.get(k)})
        item['result_receipt'] = {k: receipt[k] for k in (
            'status', 'validated', 'rejected_artifact_count', 'target_is_error'
        ) if isinstance(receipt, dict) and k in receipt}
        if checked and event.get('job_id'):
            if old and old.get('job_id') and old['job_id'] != event['job_id']:
                continue
            item['job_id'] = event['job_id']
            if receipt.get('job_id') == event['job_id']:
                item['result_receipt']['job_id'] = event['job_id']
                if isinstance(receipt.get('reproduction'),dict):
                    item['result_receipt']['reproduction'] = receipt['reproduction']
        if inline := _inline_result(event) or (old and _inline_result(old)):
            item['job_id'] = item.get('job_id') or old['job_id']
            item['result_receipt'].update(job_id=item['job_id'], inline_json=inline)
        item['error_summary'] = bool(event.get('error_summary'))
        receipts[key] = {**(old or {}), **item}


def owned_events(session, goal):
    """Old sessions still have only notifications. Each job contributes at most once."""
    runs, ids = set(goal.get('run_ids') or []), accepted_ids(goal)
    pinned = goal.get('job_receipts') or {}
    events = {e['identifier']: e for e in matching_events(session, runs, ids, events=pinned.values())
               if _handed_off(e)}
    for event in matching_events(session, runs, ids):
        if _handed_off(event) and event['identifier'] not in pinned:
            events[event['identifier']] = event
    return events.values()


def validated_goal_events(session, goal):
    for event in owned_events(session, goal):
        if _validated(event):
            yield event


def received_goal_results(session, goal):
    """Only successfully validated receipts, not local completion flags."""
    for event in validated_goal_events(session, goal):
        yield event['identifier']


def goal_result_entries(session, goal):
    """The model and reviewer see the same whole, owned collection receipts."""
    from ..runtime.evidence_ledger import EvidenceEntry

    entries = []
    remaining = 12_000
    for event in reversed(list(validated_goal_events(session, goal))):
        identifier = event['identifier']
        text = _inline_result(event)
        if not text or not re.fullmatch(r'LOCAL-[\w-]{1,100}', identifier):
            continue
        size = len(text.encode())
        if size > remaining:
            continue
        remaining -= size
        entries.append(EvidenceEntry(
            tool_name='mcp_job-protocol-mcp_collect_job_result', call_id=identifier,
            content_preview=text, content_hash=hashlib.sha256(text.encode()).hexdigest(),
            references={'async_result': {'identifier': identifier, 'job_id': event['job_id'],
                                         'tool': event.get('target_tool', '')}},
        ))
        if len(entries) == 12:
            break
    return entries[::-1]


def complete_result_snapshot(session, goal, entries):
    """Bind a text-only follow-up to *all* accepted jobs, including their actual data."""
    ids = accepted_ids(goal)
    if (not ids or unresolved_claims(goal) or ids != {e.call_id for e in entries}
            or ids != {e['identifier'] for e in owned_events(session, goal)}):
        return {}
    return {e.call_id: [e.references['async_result']['job_id'], e.content_hash] for e in entries}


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
                             accepted=bool(claim.get('await_receipt')), recovered=bool(claim.get('recovered')),
                             tool=claim.get('tool', ''), created_at=claim.get('accepted_at'))
    try:
        records = TaskRuntimeStore.list(session_id=session.id, runtime_kind='mcp_job', workdir=session.workdir)
        source = 'local_snapshot'
    except (OSError, ValueError, TypeError, RuntimeError, sqlite3.Error):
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
                    dispatched=bool(meta.get('job_id') and meta['job_id'] != key),
                    sync_error=bool(row.get('phase') in {'sync_failed', 'sync_retry_wait'} or meta.get('sync_last_error')
                                    or meta.get('sync_status') in {'failed', 'retrying', 'sync_failed', 'retry_wait'}))
    for event in owned_events(session, goal):
        key = event['identifier']
        item = jobs.setdefault(key, dict(identifier=key))
        item.update(status=event.get('status') or item.get('status') or 'unknown',
                    server=event.get('target_server') or item.get('server', ''),
                    tool=event.get('target_tool') or item.get('tool', ''),
                    validated=_validated(event), artifacts=len(event.get('artifacts') or []),
                    received_at=_stamp(event.get('created_at')), sync_error=False)
    for identifier in awaiting_receipts(session, goal, records):
        if identifier in jobs and jobs[identifier].get('status') not in LIVE:
            jobs[identifier]['pending_receipt'] = True
    items = sorted(jobs.values(), key=lambda item: (item.get('created_at') or 0, item['identifier']))
    return dict(source=source, jobs=items, unconfirmed=len(unresolved_claims(goal)),
                active=sum(j['status'] in LIVE - {'collecting'} for j in items),
                collecting=sum(j['status'] == 'collecting' for j in items),
                observed_at=max((j.get('updated_at') or j.get('received_at') or 0 for j in items), default=0) or None)
