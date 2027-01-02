"""A phone may delete only an explicitly reviewed, idle, local conversation tree."""
from __future__ import annotations

import asyncio
import time

from ...tools.builtin.process_runtime import ProcessRuntime, TERMINAL_STATUSES
from .. import session_activity, session_lifecycle
from .._shared import _list_descendant_sessions_recursive
from ..session_activity_jobs import Scope, activity_records
from ..sessions_api import _require_session_stopped
from .access import digest, require, secret
from .library import catalog
from .workspace import selected, _title

_BUSY = "还有运行中、等待处理或状态待核实的任务，请先在电脑上核对"
_STALE = "会话已更新，请重新核对后删除"


async def _inspect(gateway, device, key):
    groups, choices = await catalog(gateway, device)
    selection = choices.get(key)
    require(selection and device.permits(selection), 409, _STALE)
    session = await gateway.reader.resolve(selection)
    owner = dict(gateway.reader.account, workspace_id=selection.workspace)
    children = await _list_descendant_sessions_recursive(session.id, owner_kwargs=owner, include_side_chats=True)
    rows = [session, *children]
    scopes = {s.id: Scope.of(s) for s in rows}
    require(len(scopes) == len(rows), 409, _STALE)
    for row in rows:
        require(device.permits(selected(row)) and not (row.metadata or {}).get("private_site")
                and selected(row).generation == selection.generation
                and row.workspace_id == selection.workspace and row.tenant_id == owner["tenant_id"]
                and row.user_id == owner["user_id"], 403, "该会话包含其他范围的记录，请在电脑上处理")

    signature = [(selected(s), s.current_revision, s.parent_id, _title(s)) for s in rows]
    runs, jobs, incomplete = await asyncio.to_thread(activity_records, scopes)
    processes = await ProcessRuntime.list(owner=owner)
    require(not any(p.session_id in scopes and p.status not in TERMINAL_STATUSES for p in processes), 423, _BUSY)
    require(await gateway.reader.resolve(selection) is session, 409, _STALE)
    current_children = await _list_descendant_sessions_recursive(session.id, owner_kwargs=owner, include_side_chats=True)
    require({s.id for s in children} == {s.id for s in current_children}, 409, _STALE)
    require(signature == [(selected(s), s.current_revision, s.parent_id, _title(s)) for s in rows], 409, _STALE)
    handles = session_activity.live_background_children() | session_activity.live_worker_children()
    for row in rows:
        sid = row.id
        _require_session_stopped(row, busy_status=423)
        activity, _, _ = session_activity._activity(row, runs.get(sid), jobs[sid], sid in incomplete, handles, time.time())
        task = session_lifecycle._SESSION_DELETE_TASKS.get(sid)
        require((task is None or task.done()) and sid not in gateway.turns
                and sid not in session_lifecycle._SESSION_DELETE_PENDING
                and not activity.get("incomplete") and not activity["waiting_for"]
                and not activity["background_running"] and not activity["foreground_running"]
                and activity["status"] not in {"unknown", "partial", "running", "waiting"}
                and not any(e.get("delivery_status") in {"queued", "pending"}
                            for e in (row.metadata or {}).get("async_completion_events", [])), 423, _BUSY)
        require(session_lifecycle._SESSION_DELETE_OWNERS.get(sid, owner) == owner, 409, _STALE)
    group = next(group for group in groups if any(item["key"] == key for item in group["sessions"]))
    gateway.check_current(device)
    require(not gateway.bindings.locked, 423, "请先解锁电脑")
    return owner, rows, digest(repr(sorted(signature, key=lambda item: item[0].session))), group["title"]


async def delete(gateway, device, action, data):
    require(device.agent and device.options.delete_sessions, 403, "电脑未授权删除会话")
    review = action == "review-delete"
    require(set(data) == ({"key"} if review else {"key", "confirmation"}), 400)
    key = data["key"]
    async with gateway.writes:
        gateway.check_current(device)
        if not review:
            approval = gateway.deletions.pop(device.id, None)
            require(approval and approval[0] == (device.focus, key, digest(data["confirmation"]))
                    and approval[1] > time.monotonic(), 409, "确认已过期，请重新核对")
        owner, rows, version, title = await _inspect(gateway, device, key)
        if review:
            token = secret()
            gateway.deletions[device.id] = ((device.focus, key, digest(token)), time.monotonic()+60, version)
            return {"confirmation": token, "project": title, "title": _title(rows[0]), "children": len(rows)-1,
                    "disconnect": device.options.scope == "session"}
        require(approval[2] == version, 409, _STALE)
        # Freeze just the reviewed IDs, as for desktop bulk history removal.
        # Do not let a late child expand the deletion or remove project files.
        tasks = []
        for row in reversed(rows):
            require(session_lifecycle._schedule_session_delete(row.id, owner_kwargs=owner, workspace_batch=True),
                    409, _STALE)
            tasks.append(session_lifecycle._SESSION_DELETE_TASKS[row.id])
        outcomes = await asyncio.gather(*(asyncio.shield(t) for t in tasks), return_exceptions=True)
        gateway.changed(rows[0].id, committed=True)
        require(not any(isinstance(item, BaseException) for item in outcomes),
                503, "部分记录仍需核实，请在电脑上检查，勿重复提交")
        disconnected = device.options.scope == "session"
        removed = {row.id for row in rows}
        for other in list(gateway.bindings.devices.values()):
            if other.options.scope == "session" and other.selection.session in removed:
                await gateway.remove_locked(other.id)
        if not disconnected and device.selection.session in removed:
            await gateway.restore_selection(device)
        return {"deleted": key, "disconnected": disconnected}
