"""Resolve phone navigation into the desktop's existing owner/generation records."""
from __future__ import annotations

import asyncio
import re
from dataclasses import replace
from uuid import UUID

from ...session.manager import SessionManager
from .. import session_activity, workdirs
from ..config_files import _load_tcode_config
from ..desktop_inference import require_local_model
from ..desktop_permissions import get_mode
from ..state import ServerState
from ..session_activity_jobs import Scope, activity_records, job_details
from .access import Selection, digest, require
from .reply import model_ref
from .workspace import _title, _workspace_name, selected, visible_text


def _project_key(device, row):
    return digest(f"{device.proof}:project:{row['workspace_id']}:{row['generation']}")[:32]


async def projects(gateway, device):
    """Read only active projects owned by the local user. Workspaces with zero sessions count."""
    reader = gateway.reader
    rows = await asyncio.to_thread(workdirs.list_workspace_states, ServerState.get_workdir(),
                                   statuses={"active"}, **reader.account)
    return {_project_key(device, row): row for row in rows
            if device.permits(Selection(row["workspace_id"], row["generation"],
                                        device.selection.session, device.selection.created))}


async def catalog(gateway, device, *, inbox=False):
    account = gateway.reader.account
    roots = await projects(gateway, device)
    groups = {}
    candidates = {}
    for ref, row in roots.items():
        selection = Selection(row["workspace_id"], row["generation"], "", 0)
        groups[selection.workspace] = dict(key=ref, title=_workspace_name(selection, row),
                                           sessions=[], pinned=bool(row.get("pinned")))
    sessions = await SessionManager.list(include_archived=False, **account)
    eligible = [s for s in sessions if s.workspace_id in groups and not s.parent_id
                and not (s.metadata or {}).get("private_site") and device.permits(selected(s))]
    allowed = await session_activity._visible(eligible, account)
    for s in sorted(allowed.values(), key=lambda item: item.last_active_at, reverse=True):
        selection = selected(s)
        group = groups[s.workspace_id]
        if selection.generation != roots[group["key"]]["generation"]:
            continue
        focus = replace(device, selection=selection).focus
        candidates[focus] = selection
        group["sessions"].append(dict(key=focus, title=_title(s), time=s.last_active_at,
                                       running=ServerState.is_running(s.id),
                                       approval=bool(ServerState.pending_permission_request(s.id)) if device.agent else False))
    if inbox:
        # One account-scoped read per source, with no chat bodies, tools,
        # filesystem handles or mutation tokens for inactive conversations.
        scopes = {selection.session: Scope.of(allowed[selection.session]) for selection in candidates.values()}
        _, jobs, incomplete = await asyncio.to_thread(activity_records, scopes)
        current = await session_activity._visible([allowed[k] for k in scopes], account)
        for group in groups.values():
            for row in group["sessions"]:
                selection = candidates[row["key"]]
                session = current.get(selection.session)
                require(session and selected(session) == selection, 409, "会话列表已改变，请刷新")
                row["tasks"] = list(job_details(jobs[session.id].values(),
                                    (session.metadata or {}).get("async_completion_events") or ()))
                row["incomplete"] = session.id in incomplete
    gateway.check_current(device)
    return sorted(groups.values(), key=lambda g: (not g["pinned"], not g["sessions"])), candidates


async def navigate(gateway, device, action, data):
    if action == "library":
        require(not data, 400)
        groups, _ = await catalog(gateway, device, inbox=True)
        return {"groups": groups}
    require(device.options.scope != "session", 403, "电脑只授权了当前会话")
    async with gateway.writes:
        gateway.check_current(device)
        if action == "open":
            require(set(data) == {"key"}, 400)
            _, choices = await catalog(gateway, device)
            selection = choices.get(data["key"])
            require(selection is not None, 409, "会话已变化，请刷新列表")
        else:
            require(action == "new" and device.access != "view", 403)
            require(set(data) == {"project", "request"} and re.fullmatch("[a-f0-9]{32}", data["request"]), 400)
            row = (await projects(gateway, device)).get(data["project"])
            require(row is not None, 409, "工作区已变更，请刷新列表")
            owner = dict(gateway.reader.account, workspace_id=row["workspace_id"])
            directory = await asyncio.to_thread(workdirs.verified_site_path, *(
                owner[k] for k in ("tenant_id", "user_id", "workspace_id")))
            # A lost response cannot create a second session or overwrite a
            # conversation that already received messages.
            sid = str(UUID(digest(f"{device.id}:{data['project']}:{data['request']}")[:32], version=4))
            s = await SessionManager.get(sid, **owner)
            gateway.check_current(device)
            if not s:
                s = await SessionManager.create(sid, title="New Chat", workdir=str(directory),
                                                agent_name="build", **owner)
            selection = selected(s)
            require(selection.generation == row["generation"], 409, "工作区已变更")
            gateway.changed(sid, committed=True)
        await gateway.reader.resolve(selection)
        gateway.check_current(device)
        target = gateway.select(device, selection)
        return {"focus": target.focus}


def _models(session):
    config = _load_tcode_config(session.workdir)
    current = model_ref(session) or config.get("model")
    items = {}
    for key, service in (config.get("desktop_model_services") or {}).items():
        if service.get("kind") != "chat":
            continue
        source = "desktop-" + key
        entry = (config.get("provider") or {}).get(source, {})
        for model in service.get("models", []):
            if not isinstance(model, str) or model not in entry.get("models", {}):
                continue
            ref = f"{source}/{model}"
            identifier = digest(f"{ref}:{service.get('base_url')}:{service.get('protocol')}")[:32]
            items[identifier] = (ref, dict(key=identifier, title=visible_text(model)[:100],
                                           service=visible_text(service.get("name", ""))[:60],
                                           selected=ref == current))
    return items


async def models(gateway, device, data):
    require(device.agent)
    require(not data or set(data) == {"key", "revision"}, 400)
    async with gateway.writes:
        session = await gateway.reader.resolve(device.selection)
        await require_local_model(session)
        items = await asyncio.to_thread(_models, session)
        gateway.check_current(device)
        if data:
            require(data["key"] in items, 409, "模型已更改，请刷新后重新选择")
            ref = items[data["key"]][0]

            def apply(s):
                gateway.check_current(device)
                require(not ServerState.is_running(s.id) and not ServerState.get_guidance_task(s.id)
                        and not session_activity._workflow_background_task_active(s.id, prune=False)
                        and selected(s) == device.selection and str(s.current_revision) == data["revision"],
                        409, "会话正在处理或已更新，请稍后重试")
                s.metadata = {**s.metadata, "model": ref, "config_snapshot_id": ""}
                return s

            live = await SessionManager.mutate(session.id, apply, isolate=True,
                                                workspace_id=session.workspace_id, **gateway.reader.account)
            require(live is session, 409)
            if (runtime := ServerState.sessions.get(session.id)) is not None:
                runtime.update(model=ref, config_snapshot_id="")
            gateway.changed(session.id, committed=True)
            for item in items.values():
                item[1]["selected"] = item[0] == ref
        mode = await asyncio.to_thread(get_mode, session)
        gateway.check_current(device)
        return {"items": [i[1] for i in items.values()], "mode": mode}
