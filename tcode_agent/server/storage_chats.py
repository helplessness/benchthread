"""Review and retire one explicitly selected chat tree at a time."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import time
from collections import defaultdict
from pathlib import Path

from fastapi import HTTPException

from .. import desktop_scope
from ..runtime.guidance_store import GuidanceSQLiteStore
from ..session import preflight
from ..session.events import SessionEventStore
from ..session.manager import SessionManager
from ..tools.builtin.process_runtime import ProcessRuntime, TERMINAL_STATUSES
from . import native_project, session_activity, session_lifecycle as lifecycle, site_history, workdirs
from .session_activity_jobs import Scope, activity_records
from .storage import Meter, _history, _slots, reclaim_batch


def _version(row):
    return (Scope.of(row), row.current_revision, row.last_active_at, row.title,
            SessionManager.is_archived_session(row), bool(row.metadata.get("archive_locked")),
            bool(row.metadata.get("agent_workspace")), bool(row.metadata.get("restricted_history")))


def _trees(rows):
    children = defaultdict(list)
    for row in rows:
        children[row.parent_id or ""].append(row)
    for root in children[""]:
        tree = [root]
        for parent in tree:
            tree.extend(children[parent.id])
        yield tree


def _inspect(root, account, trees, binding):
    states = {s["workspace_id"]: s for s in workdirs.list_workspace_states(str(root), **account)}
    managed = desktop_scope.managed()
    meter = Meter()
    folders = {}
    result = []
    for tree in trees:
        row = tree[0]
        key = row.workspace_id
        state = states.get(key, {})
        if (not key or key != workdirs.sanitize_workdir_name(key)
                or state.get("status", "active") != "active" or managed and not state):
            continue
        generation = state.get("generation", 1)
        if any(s.workspace_id != key or (managed and s.metadata.get("workspace_generation") != generation)
               or s.metadata.get("restricted_history") for s in tree):
            continue
        if key not in folders:
            folder = workdirs.resolve_user_workdir_path(str(root), key, **account)
            if (folder != workdirs.workspace_storage_root(str(root)) / account["tenant_id"] / account["user_id"] / key
                    or not folder.is_dir()):
                continue
            if managed:
                desktop_scope.verify_marker(folder, state)
            folders[key] = folder
        folder = folders[key]
        if any(not s.workdir or Path(s.workdir) != folder for s in tree):
            continue
        stamps = {}
        sizes = {}
        protected = False
        for s in tree:
            stamp, cold = _history(meter, root, s.id)
            stamps[s.id] = stamp
            sizes[s.id] = stamp[2] + cold
            # Setup worktrees can contain uncommitted edits. They require a separate review.
            protected |= bool(s.metadata.get("agent_workspace") or s.metadata.get("archive_locked")
                              or os.path.lexists(native_project._receipt(folder, s.id)))
        if meter.partial:
            raise HTTPException(503, "未能完整统计会话，请刷新后重试")
        size = sum(sizes.values())
        versions = sorted((s.id, repr(_version(s)), stamps[s.id], sizes[s.id]) for s in tree)
        token = hashlib.sha256(json.dumps([binding, generation, state.get("updated_at"), versions, size]).encode()).hexdigest()
        item = dict(workspace_id=key, generation=generation, session_id=row.id,
                    title=(site_history.display_title(row) or "未命名会话")[:240],
                    archived=SessionManager.is_archived_session(row), children=len(tree)-1,
                    updated=max(s.last_active_at for s in tree), size=size,
                    protected=protected, confirmation_token=token)
        result.append((tree, item, stamps, sizes, state.get("updated_at")))
    return result


def _idle(rows, records, busy_ids, handles, *, commit):
    from .sessions_api import _require_session_stopped

    runs, jobs, incomplete = records
    for row in rows:
        sid = row.id
        if sid in lifecycle._SESSION_DELETE_PENDING or sid in busy_ids:
            return False
        if commit:
            try:
                _require_session_stopped(row, busy_status=423)
            except HTTPException:
                return False
        status, _, _ = session_activity._activity(row, runs.get(sid), jobs[sid], sid in incomplete, handles, time.time())
        if (status.get("incomplete") or status["waiting_for"] or status["background_running"]
                or status["foreground_running"] or status["status"] in {"unknown", "partial", "running", "waiting"}
                or any(e.get("delivery_status") in {"queued", "pending"}
                       for e in row.metadata.get("async_completion_events", []))):
            return False
    return True


async def _process(root, user, cmd, binding, check):
    target = getattr(cmd, "session_id", None)
    account = dict(tenant_id=user.tenant_id, user_id=user.user_id)
    rows = await SessionManager.list(**account, workspace_id=cmd.workspace_id if target else None)
    trees = [tree for tree in _trees(rows) if not target or tree[0].id == target]
    versions = {s.id: _version(s) for tree in trees for s in tree}
    reviewed = await asyncio.to_thread(_inspect, root, account, trees, binding)
    scopes = {s.id: Scope.of(s) for tree, *_ in reviewed for s in tree}
    records = await asyncio.to_thread(activity_records, scopes)
    # Read guidance once for the whole review. The commit path also uses the
    # normal per-session live guard immediately before scheduling deletion.
    busy_ids = set()
    if scopes and not target:
        guidance = await asyncio.to_thread(GuidanceSQLiteStore.active_counts, workdir=str(root))
        busy_ids.update(scopes.keys() & guidance.keys())
    busy_ids.update(p.session_id for p in await ProcessRuntime.list(owner=account) if p.status not in TERMINAL_STATUSES)
    if check:
        await asyncio.to_thread(check)
    # No await between the final checks and marking ALL reviewed IDs pending.
    handles = session_activity.live_background_children() | session_activity.live_worker_children()
    chats = []
    for tree, item, stamps, sizes, updated_at in reviewed:
        item["protected"] |= not _idle(tree, records, busy_ids, handles, commit=bool(target))
        if not target:
            chats.append(item)
            continue
        owner = dict(account, workspace_id=item["workspace_id"])
        if (item["protected"] or cmd.workspace_id != item["workspace_id"] or cmd.generation != item["generation"]
                or cmd.confirmation_token != item["confirmation_token"]):
            return {"status": "skipped"}
        ids = set(stamps)
        if any(s.parent_id in ids and s.id not in ids for s in SessionManager._sessions.values()):
            return {"status": "skipped"}
        for s in tree:
            if (SessionManager._sessions.get(s.id) is not s or versions[s.id] != _version(s)
                    or not site_history.private(s) or os.path.lexists(native_project._receipt(Path(s.workdir), s.id))
                    or lifecycle._SESSION_DELETE_OWNERS.get(s.id, owner) != owner
                    or preflight._stamp(SessionEventStore.path_for(s.id, workdir=root, create=False)) != stamps[s.id]):
                return {"status": "skipped"}
        context = workdirs.WorkspaceContext(**owner)
        state = workdirs.workspace_state(str(root), context) or {}
        if (state.get("status", "active") != "active" or state.get("generation", 1) != cmd.generation
                or state.get("updated_at") != updated_at):
            return {"status": "skipped"}
        if desktop_scope.managed():
            if not state:
                return {"status": "skipped"}
            desktop_scope.verify_marker(Path(tree[0].workdir), state)
        if site_history.configured():
            from .compute.sessions import require_sessions_idle
            try:
                require_sessions_idle(user.tenant_id, user.user_id, list(ids), busy_status=423)
            except HTTPException as exc:
                if exc.status_code == 423:
                    return {"status": "skipped"}
                raise
        tasks = {}
        children = defaultdict(list)
        # Mark the entire selection pending before yielding. A parent must
        # remain reachable if any child changes or fails during cleanup.
        for s in reversed(tree):
            lifecycle._schedule_session_delete(
                s.id, owner_kwargs=owner, history_stamp=stamps[s.id],
                child_tasks=tuple(children[s.id]),
            )
            tasks[s.id] = lifecycle._SESSION_DELETE_TASKS[s.id]
            children[s.parent_id].append(tasks[s.id])
        results = await asyncio.gather(*(asyncio.shield(task) for task in tasks.values()), return_exceptions=True)
        scope = (user.tenant_id, user.user_id, cmd.workspace_id, cmd.generation if desktop_scope.managed() else None)
        deleted = [sid for sid, outcome in zip(tasks, results) if not isinstance(outcome, BaseException)]
        # This request just wrote the deletion events, so the preview stamps
        # no longer apply. The locked cleanup still verifies each tombstone and scope.
        batch = [(sizes[sid], scope, sid, None) for sid in deleted]
        result = await asyncio.to_thread(reclaim_batch, root, batch, check)
        return dict(status="partial" if result["cleaned"] < len(ids) else "deleted",
                    deleted=deleted, freed=result["freed"])
    return {"status": "skipped"} if target else {"chats": chats}


async def storage_chats(root, user, cmd, *, binding="", check=None):
    if not _slots.acquire(blocking=False):
        raise HTTPException(429, "正在统计空间，请稍后重试")
    try:
        return await _process(Path(root).resolve(), user, cmd, binding, check)
    except (OSError, ValueError, sqlite3.Error, RuntimeError) as exc:
        raise HTTPException(503, "无法核对会话，请刷新后检查结果") from exc
    finally:
        _slots.release()
