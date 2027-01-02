"""Read-only, same-installation session snapshots for explicitly requested tool calls."""
from __future__ import annotations

import asyncio
import re
import time
from collections import defaultdict
from dataclasses import replace

from .. import desktop_scope
from ..maintenance import runtime
from ..message_context import is_real_user_message
from ..runtime.task_runtime import TERMINAL_TURN_STATES, TaskRuntimeStore
from ..runtime.telemetry import redact_telemetry_value
from ..session.manager import SessionManager, _archived_at_from_metadata
from ..team.coordinator import live_worker_children
from ..tools.builtin.task import live_background_children
from ..types import ToolState
from ..workspace_lifecycle import managed_workspace_owner_from_path, workspace_lifecycle_for_owner
from . import session_lifecycle, site_history
from ._shared import _direct_session_turn_active, _is_internal_frontend_message, _workflow_background_task_active
from .goal_jobs import LIVE, _stamp
from .goal_mode import goal_service
from .input_limits import COMPOSER_CREDENTIAL, composer_text
from .session_activity_jobs import Scope, activity_records, job_details
from .session_presenter import _current_goal_status, _goal_terminal_status
from .state import ServerState
from .workspace_scope import _runtime_session_matches_context
from .workdirs import WorkspaceContext, workspace_state_is_hidden


def _excluded(meta):
    return (_archived_at_from_metadata(meta) is not None or meta.get("side_question")
            or meta.get("side_chat_workdir") or meta.get("team_worker_detached")
            or meta.get("restricted_history") or (meta.get("private_site") and not site_history.configured()))


def _authorized(scopes, account, server_root):
    """Recheck the same workspace lifecycle and site/desktop bindings as the session list."""
    if desktop_scope.managed():
        records = desktop_scope.session_records(scopes, **account)
        return {sid for sid, (directory, owner, meta) in records.items()
                if directory == scopes[sid].workdir and owner["workspace_id"] == scopes[sid].workspace_id
                and owner["generation"] == scopes[sid].generation and not _excluded(meta)
                and (meta.get("private_site") or "") == scopes[sid].site}
    states, paths, visible = {}, {}, set()
    for sid, scope in scopes.items():
        owner = (scope.tenant_id, scope.user_id, scope.workspace_id)
        if scope.workdir not in paths:
            paths[scope.workdir] = managed_workspace_owner_from_path(scope.workdir, server_workdir=server_root)
        path_owner = paths[scope.workdir]
        if path_owner and path_owner != owner:
            continue
        if owner not in states:
            states[owner] = workspace_lifecycle_for_owner(server_root, owner)
        state = states[owner]
        if not workspace_state_is_hidden(state) and (
                (scope.generation or 1) == (state or {}).get("generation", 1)):
            visible.add(sid)
    return visible


def _eligible(session):
    if (session.id in session_lifecycle._SESSION_DELETE_PENDING or _excluded(session.metadata or {})
            or not session.workspace_id):
        return False
    live = ServerState.sessions.get(session.id)
    if live is not None:
        owner = WorkspaceContext(session.tenant_id, session.user_id, session.workspace_id)
        if (not isinstance(live, dict) or not all(live.get(k) for k in ("tenant_id", "user_id", "workspace_id"))
                or not _runtime_session_matches_context(live, owner, include_workspace=True)
                or (live.get("workdir") and live["workdir"] != session.workdir)):
            return False
    return True


async def _visible(rows, account):
    # A cold manager load may bootstrap a database or repair an old projection.
    # This reader only uses sessions already admitted by the running server.
    rows = await SessionManager.visible_rows(rows, **account)
    scopes = {s.id: Scope.of(s) for s in rows if _eligible(s)}
    ids = await asyncio.to_thread(_authorized, scopes, account, ServerState.get_workdir())
    return {s.id: s for s in rows if s.id in ids and SessionManager._sessions.get(s.id) is s
            and scopes[s.id] == Scope.of(s) and _eligible(s)
            and (not site_history.configured() or not (site_history.restricted(s.metadata)
                 or site_history.mixed_messages(s.messages) or site_history.mixed_messages(s.display_messages)))}


def _first_line(value):
    if not isinstance(value, str):
        return ""
    text = composer_text(value[:2048]).splitlines()
    first = " ".join(text[0].split()) if text else ""
    if COMPOSER_CREDENTIAL.search(first) or re.search(
            r"(?:密码|密钥|令牌|口令|验证码)\s*(?:是|为|[:：=])|://[^/\s]+@|https?://\S+\?", first, re.I):
        return ""
    return first


def _summary_inputs(session, goal_status):
    # No assistant reasoning, tool results, hidden prompts, drafts or attachment blocks.
    meta = session.metadata or {}
    goal = meta.get("goal_mode") or {}
    current = _first_line(goal.get("objective")) if goal_status else ""
    if not current:
        removed = set(meta.get("edited_out_message_ids") or ())
        user = next((m for m in reversed(session.messages)
                     if is_real_user_message(m) and not _is_internal_frontend_message(m)
                     and m.id not in removed and not any((m.metadata or {}).get(k) for k in
                         ("goal_round_id", "superseded_by_guidance", "side_chat_context", "async_hidden_prompt"))), None)
        current = _first_line(user.content) if user else ""
    title = "" if meta.get("edited_out_message_ids") and not meta.get("user_named_session") else session.title
    return _first_line(title), current


def _summarize(pairs):
    """Sanitize once per response, always before matching any keywords."""
    if not pairs:
        return
    inputs = [_summary_inputs(session, row.get("goal_status")) for row, session in pairs]
    safe = redact_telemetry_value(inputs, list_limit=max(2, len(inputs)), text_limit=100)
    for (row, _), (title, current) in zip(pairs, safe, strict=True):
        if not title or title == "New Chat":
            title = current[:52] or "未命名会话"
        row.update(title=title, task_summary=current or title)


def _live(task):
    return task is not None and not task.done()


def _current_view(session, jobs, live):
    """Join only the admitted live branch and receipts for independently authorized jobs."""
    from .sessions_api import _runtime_matches_history

    messages = session.messages
    runtime = ServerState.sessions.get(session.id)
    if live and runtime:
        agent = ServerState.agents.get(session.id)
        current = (agent.messages if getattr(agent, "_existing_session", None) is session
                   else runtime.get("messages"))
        if (current and _runtime_matches_history(session, current)
                and (not site_history.configured() or not site_history.mixed_messages(current))):
            messages = current
    metadata = session.metadata or {}
    events = metadata.get("async_completion_events")
    if events:
        scope = Scope.of(session)
        verified = [e for e in events if scope.matches_receipt(e, jobs)]
        metadata = dict(metadata, async_completion_events=verified)
    if messages is session.messages and metadata is session.metadata:
        return session
    return replace(session, messages=messages, metadata=metadata)


def _turn_progress(session):
    """Only aggregate tool states from the latest turn. Never read tool arguments or bodies."""
    counts = defaultdict(int)
    latest = (0, "session")
    user_message_id = None
    removed = set((session.metadata or {}).get("edited_out_message_ids") or ())
    for message in reversed(session.messages):
        if message.id in removed or (message.metadata or {}).get("superseded_by_guidance"):
            continue
        if message.role == "user":
            if is_real_user_message(message, include_image_only=True) or (message.metadata or {}).get("goal_round_id"):
                user_message_id = message.id
                latest = max(latest, (_stamp(message.created_at) or 0, "user_turn"))
                break
            continue
        if message.role != "assistant" or _is_internal_frontend_message(message):
            continue
        latest = max(latest, (_stamp(message.created_at) or 0, "assistant_turn"))
        for call in message.tool_calls or ():
            if isinstance(call.state, ToolState):
                counts[call.state.value] += 1
                latest = max(latest, (_stamp(call.end_time or call.start_time) or 0, "tool"))
    return dict(counts), latest, user_message_id


def _activity(session, run, jobs, incomplete, children, now, *, detail=False):
    sid = session.id
    # The normal chat status endpoint also prunes stale handles. A query from
    # another session must leave all tasks, flags and open questions untouched.
    direct = _direct_session_turn_active(sid, prune=False)
    workflow = _workflow_background_task_active(sid, prune=False)
    guidance = _live(ServerState.guidance_tasks.get(sid))
    worker = (session.parent_id, sid) in children
    goal_task = _live(goal_service.tasks.get(sid))
    lease = bool(run and run["status"] != "queued" and (run["lease_expires_at"] or 0) > now)
    # A goal round can hold the regular turn lock while it runs unattended.
    handle = ServerState.turn_tasks.get(sid)
    automatic = direct and any(handle is task for task in (
        goal_service.tasks.get(sid), ServerState.guidance_tasks.get(sid),
        (ServerState.sessions.get(sid) or {}).get("workflow_auto_continue_task")))
    foreground = (direct or lease) and not automatic
    session = _current_view(session, jobs, direct or lease or goal_task or guidance or workflow)
    pending = []
    if ServerState.pending_permission_request(sid) is not None:
        pending.append("permission")
    if ServerState.pending_question_request(sid) is not None:
        pending.append("question")

    meta = session.metadata or {}
    goal = meta.get("goal_mode") if isinstance(meta.get("goal_mode"), dict) else {}
    goal_status = _current_goal_status(session, session.messages) or _goal_terminal_status(session, session.messages)
    if goal_status in {"waiting_external", "waiting_data", "waiting_review", "waiting_answer", "needs_input",
                       "budget_exhausted", "submission_unknown", "stalled", "verification_failed",
                       "verification_unavailable"}:
        pending.append(goal_status)
    if run and run["status"] == "queued":
        pending.append("queue")
    work = sorted(jobs.values(), key=lambda job: (job["status"] in LIVE, job["updated_at"] or 0), reverse=True)
    active = sum(job["status"] in LIVE for job in work)
    if any(job["status"] in {"waiting_external", "queued", "collecting"} for job in work):
        pending.append("mcp")
    if any(job["status"] in {"waiting_user", "waiting_review"} for job in work):
        pending.append("review")
    if any(job.get("sync_pending") for job in work):
        pending.append("sync")
    background = bool(workflow or guidance or goal_task or worker or active)
    previous, event_at = TaskRuntimeStore._session_outcome_context(meta)
    outcome = site_history.list_outcome(session, previous)
    counts, latest, current_id = _turn_progress(session)
    last_turn = meta.get("last_turn")
    last_id = last_turn.get("user_message_id") if isinstance(last_turn, dict) else None
    stale = bool(not goal_status and current_id and last_id and current_id != last_id)
    unconfirmed = (incomplete or any(job["status"] == "unknown" for job in work)
                   or (run and run["status"] != "queued" and not lease)
                   or (not (foreground or background) and (stale or ServerState.is_running(sid)
                       or session.status == "running" or goal_status in {"running", "recovering"}
                       or outcome in {"running", "submitted", "in_progress", "waiting_external"})))
    if pending:
        status = "waiting"
    elif foreground or background:
        status = "running"
    elif unconfirmed:
        status = "unknown"
    elif goal_status in {"paused", "stopped", "ready"}:
        status = {"paused": "paused", "stopped": "cancelled", "ready": "idle"}[goal_status]
    elif goal_status == "completed_unverified":
        status = "partial"
    elif goal_status in {"completed", "blocked"}:
        status = goal_status
    elif outcome in TERMINAL_TURN_STATES:
        status = outcome
    elif session.status in TERMINAL_TURN_STATES:
        status = session.status
    else:
        status = "idle" if session.status in {"active", "idle"} else "unknown"

    activity, kind = max([latest, (event_at, "turn_outcome"), (_stamp(goal.get("updated_at")) or 0, "goal"),
                          (_stamp((run or {}).get("heartbeat_at")) or 0, "heartbeat"),
                          *((job["updated_at"] or 0, "mcp") for job in work)])
    row = dict(session_id=sid, workspace_id=session.workspace_id,
               status=status, foreground_running=foreground, background_running=background,
               waiting_for=pending, last_activity_at=max(activity, _stamp(session.last_active_at) or 0),
               mcp_active=active)
    if unconfirmed:
        row["incomplete"] = True
    if goal_status:
        row["goal_status"] = goal_status
    if not detail:
        return row, {}, session

    def number(key):
        value = goal.get(key)
        return value if type(value) is int and value >= 0 else None

    progress = dict(goal_round=number("rounds_used"), max_rounds=number("max_rounds"),
                    summary=redact_telemetry_value(_first_line(goal.get("progress")), text_limit=160)) if goal_status else {}
    progress.update(workflow_running=workflow, guidance_running=guidance, goal_running=goal_task,
                    mcp_total=len(work), mcp_active=active, turn_tools=counts,
                    mcp_completed=sum(job["status"] == "completed" for job in work),
                    mcp_failed=sum(job["status"] == "failed" for job in work))
    if outcome in TERMINAL_TURN_STATES and not stale:
        progress["last_turn_outcome"] = outcome
    recent = dict(kind=kind, at=activity) if activity else dict(kind="session", at=row["last_activity_at"])
    details = list(job_details(work[:8], meta.get("async_completion_events") or ()))
    return row, dict(progress=progress, recent_activity=recent, mcp_jobs=details, mcp_truncated=len(work) > 8), session


def _tree(rows, roots):
    """Only traverse visible edges in the same workspace. Never jump past a private parent."""
    children = defaultdict(list)
    for s in rows.values():
        parent = rows.get(s.parent_id)
        if parent and s.workspace_id == parent.workspace_id:
            children[parent.id].append(s.id)
    groups = {}
    for root in roots:
        if root not in rows or rows[root].parent_id:
            continue
        ids = [root]
        for sid in ids:
            ids.extend(children[sid])
        groups[root] = ids
    return groups


def _matches(row, status):
    if status == "running":
        return row["foreground_running"] or row["background_running"] or row["subtasks_running"] > 0
    if status in {"foreground", "background"}:
        return row[status + "_running"]
    return status == "all" or row["status"] == status


async def snapshot(context, *, session_id=None, workspace_id="", query="", limit=8,
                   status="all", include_current=False):
    extra = context.extra or {}
    caller = context.session_id
    owner = {k: extra.get(k) for k in ("tenant_id", "user_id", "workspace_id")}
    if (not caller or not all(isinstance(v, str) and v.strip() == v and v for v in owner.values())
            or extra.get("side_chat_workdir") or extra.get("parent_session_id") or not SessionManager._loaded):
        return None
    account = {k: owner[k] for k in ("tenant_id", "user_id")}
    origin = SessionManager._sessions.get(caller)
    if (not origin or origin.parent_id or not SessionManager._matches_identity(origin, **owner)
            or not _eligible(origin)):
        return None
    original_scope = Scope.of(origin)
    if site_history.configured():
        from .site_identity import principal, job_owner
        actor = principal.get()
        if (not actor or job_owner.get() or actor.device
                or any(getattr(actor.user, k) != v for k, v in account.items())):
            return None
        await site_history.personal_read_root(context, session=origin)
    elif not runtime.background_allowed():
        return None
    elif (extra.get("control_workdir") or extra.get("workdir")) != origin.workdir:
        return None
    workspace_id = workspace_id.strip()
    candidates = {s.id: s for s in SessionManager._sessions.values()
                  if (not workspace_id or s.workspace_id == workspace_id)
                  and SessionManager._matches_identity(s, **account) and _eligible(s)}
    # A direct lookup should not open snapshots or stores of unrelated workspaces.
    if session_id is not None:
        ids = _tree(candidates, [session_id]).get(session_id, [])
        candidates = {sid: candidates[sid] for sid in ids}
    candidates[caller] = origin
    rows = await _visible(list(candidates.values()), account)
    if rows.get(caller) is not origin or Scope.of(origin) != original_scope:
        return None
    roots = [s.id for s in rows.values() if not s.parent_id and (
        s.id == session_id if session_id is not None else (
            (include_current or s.id != caller) and (not workspace_id or workspace_id == s.workspace_id)))]
    groups = _tree(rows, roots)
    scopes = {sid: Scope.of(rows[sid]) for ids in groups.values() for sid in ids}
    runs, jobs, incomplete = await asyncio.to_thread(activity_records, scopes)
    # Revoke on changes during I/O, including archive/delete, generation or account changes.
    checked = await _visible([rows[sid] for sid in set(scopes) | {caller}], account)
    if checked.get(caller) is not origin or Scope.of(origin) != original_scope:
        return None
    if site_history.configured():
        await site_history.personal_read_root(context, session=origin)
    checked = {sid: s for sid, s in checked.items() if scopes.get(sid) == Scope.of(s)}
    groups = _tree(checked, roots)
    now = time.time()
    handles = live_background_children() | live_worker_children()
    words = query.casefold().split()
    result = []
    for sid, ids in groups.items():
        row, details, view = _activity(checked[sid], runs.get(sid), jobs[sid], sid in incomplete,
                                       handles, now, detail=session_id is not None)
        children = []
        for child in ids[1:]:
            item, _, _ = _activity(checked[child], runs.get(child), jobs[child], child in incomplete, handles, now)
            children.append(dict(session_id=child, status=item["status"], waiting_for=item["waiting_for"],
                                 running=item["foreground_running"] or item["background_running"],
                                 mcp_active=item["mcp_active"], last_activity_at=item["last_activity_at"]))
        children.sort(key=lambda item: (item["running"], bool(item["waiting_for"]), item["last_activity_at"]),
                      reverse=True)
        row["subtasks_running"] = sum(item["running"] for item in children)
        if children:
            last_child = max(i["last_activity_at"] for i in children)
            if last_child > row["last_activity_at"]:
                row["last_activity_at"] = last_child
                details["recent_activity"] = dict(kind="subtask", at=last_child)
            if any(item["waiting_for"] for item in children):
                row["waiting_for"].append("subtask")
                row["status"] = "waiting"
            elif row["subtasks_running"] and row["status"] != "waiting":
                row["status"] = "running"
            if any(item["status"] == "unknown" for item in children):
                row["incomplete"] = True
                if row["status"] not in {"running", "waiting"}:
                    row["status"] = "unknown"
        if session_id is not None:
            _summarize([(row, view)])
            return dict(row, **details, observed_at=now, subtasks=children[:8],
                        subtask_count=len(children), subtasks_truncated=len(children) > 8)
        if _matches(row, status):
            result.append((row, view))
    if session_id is not None:
        return None
    result.sort(key=lambda pair: (pair[0]["last_activity_at"], pair[0]["session_id"]), reverse=True)
    _summarize(result if words else result[:limit])
    if words:
        items = []
        for row, _ in result:
            text = " ".join((row["title"], row["task_summary"])).casefold()
            if all(word in text for word in words):
                items.append(row)
    else:
        items = [row for row, _ in result]
    return dict(count=min(limit, len(items)), items=items[:limit], has_more=len(items) > limit, observed_at=now)


async def reference_matches(context, session_id, query, limit, *, revision=None):
    """Bounded text excerpts from a visible same-workspace conversation."""
    extra = context.extra or {}
    selected = extra.get("current_tool_ids")
    if selected is not None and "session_search" not in selected:
        return []
    words = query.strip().casefold().split()
    if not words or site_history.configured() or len(words) > 20:
        return []
    workspace = extra.get("workspace_id")
    try:
        allowed = await snapshot(context, session_id=session_id, workspace_id=workspace)
    except Exception:
        return []
    source = SessionManager._sessions.get(session_id)
    if not allowed or not source or source.workspace_id != workspace or not _eligible(source):
        return []
    if revision is not None and source.current_revision != revision:
        return []
    result = []
    for message in reversed(SessionManager.visible_messages(source)):
        if (message.role not in ("user", "assistant") or _is_internal_frontend_message(message)
                or message.presentation in ("async_hidden_prompt", "commentary")
                or str(message.content).startswith("Async Symphony issue finished:")):
            continue
        text = composer_text(message.content or "")
        folded = text.casefold()
        if all(word in folded for word in words):
            start = max(0, folded.index(words[0]) - 80)
            excerpt = text[start:start + 400]
            if COMPOSER_CREDENTIAL.search(excerpt):
                continue
            result.append(dict(session_id=session_id, message_id=message.id, role=message.role, snippet=excerpt))
            if len(result) >= limit:
                break
    return result
