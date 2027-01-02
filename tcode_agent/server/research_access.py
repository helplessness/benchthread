"""Scope and grants for the optional background features. Never trust owner IDs from JSON."""
from __future__ import annotations

import time
from functools import lru_cache
from pathlib import Path

from fastapi import HTTPException

from ..maintenance.runtime import background_allowed, current as maintenance_owner
from ..research.analysis_provider import catalog, select
from ..research import history_access
from ..research.autonomy import Blocked, ControlStore, UpdateAutonomy, UpdateReminder, UpdateSuggestions
from ..research.config import load_research_settings
from ..research.decision_schema import SCOPE_WHERE
from ..research.decision_store import Conflict, DecisionStore, digest, root_key, uid
from . import auth, workdirs
from .server_discovery import configured
from .state import ServerState


def account(request):
    user = auth.require_current_user(request)
    if not auth.auth_required():
        raise HTTPException(403, "科研后台与外发设置需要已验证的账号")
    return ControlStore(ServerState.get_workdir(), user.tenant_id, user.user_id)


def available(control, *, reminders=False):
    if configured() or not background_allowed() or not auth.auth_required():
        raise Blocked("service_disabled")
    settings = load_research_settings()
    # The continuation switch cannot authorize or disable private reminders.
    # Both operations still require a live account and an enabled research scope.
    if (not reminders and not settings.analysis_available) or settings.mode_for(*control.owner, control.root) != "suggest":
        raise Blocked("service_disabled")
    if Path(ServerState.get_workdir()).resolve() != control.root:
        raise Blocked("site_changed")
    tenant, user = control.owner
    if not auth.desktop_local_identity(tenant, user):
        auth.resolve_active_tenant_user(tenant_id=tenant, user_id=user)


def _bound(control, project, *, expected=None, retire_changed=False):
    ws, pid = project.workspace_id, project.research_id
    ctx = workdirs.WorkspaceContext(*control.owner, ws)
    root = str(control.root)
    workdirs.assert_workspace_active(root, ctx)
    path = workdirs.resolve_user_workdir_path(root, ws, tenant_id=ctx.tenant_id, user_id=ctx.user_id)
    if path.name != ws or not path.is_dir():
        raise Blocked("workspace_changed")
    folder = path.stat()
    location = digest([root_key(root), root_key(path), folder.st_dev, folder.st_ino,
                       workdirs.workspace_generation(root, ctx)])
    if expected and expected.get("location") and expected["location"] != location:
        # Only a confirmed replacement retires the old authorization. Missing
        # files and transient read failures remain fail-closed without writes.
        if retire_changed:
            control.retire(ws, pid, expected_location=expected["location"])
        raise Blocked("workspace_changed")
    store = DecisionStore(*control.owner, ws, pid, str(path))
    with store.transaction() as db:
        data = store.one(db, "research_projects", "1", columns="status,created_at")
        if data["status"] != "active":
            raise Blocked("project_inactive")
        owner = maintenance_owner()
        cycle = (owner.state["instance_id"], owner.state["cycle"]) if owner else None
        key = digest([store.scope, cycle, location, data["created_at"]])
        high = db.execute(f"SELECT coalesce(max(sequence),0) FROM research_decision_inputs WHERE {SCOPE_WHERE}",
                          store.scope).fetchone()[0]
        notice = db.execute(f"SELECT coalesce(max(watermark),0) FROM research_notices WHERE {SCOPE_WHERE}",
                            store.scope).fetchone()[0]
        return store, dict(binding=key, location=location, input_cursor=high, notice_cursor=notice)


def validate_project(control, project, grants, *, retire_changed=False):
    key = digest([project.workspace_id, project.research_id])
    grant = grants.get(key, {})
    store, current = _bound(control, project, expected=grant, retire_changed=retire_changed)
    if grant.get("binding") != current["binding"]:
        raise Blocked("workspace_changed")
    return store, grant


def _grants(control, projects, kind, *, model_revision="", channel=None, history_projects=()):
    current, _, _, previous = control.preferences(kind)
    # Switching recipients or model endpoints starts a fresh evidence window.
    if kind == "autonomy" and model_revision != previous.get("model_revision"):
        previous = {}
    if kind == "reminder" and channel:
        from ..research.delivery import channel as target
        if target(current) != target(channel) or current.feishu_revision != channel.feishu_revision:
            previous = {}
    grants = {}
    recipients = {history_access.scope_key(p): p.grant_revision for p in history_projects}
    for p in projects:
        _, item = _bound(control, p)
        watermark = item['notice_cursor']
        key = digest([p.workspace_id, p.research_id])
        if key in previous and previous[key].get("binding") == item["binding"]:
            item = previous[key]
        if kind == "autonomy" and "cycle" not in item:
            # A removed scope must not resurrect its old external source authorization.
            item["cycle"] = uid("scope")
        if kind == "reminder":
            item = dict(item)
            previous_revision = item.pop("history_revision", "")
            start = item.pop("history_cursor", watermark)
            if key in recipients:
                item["history_revision"] = recipients[key]
                item["history_cursor"] = start if previous_revision == recipients[key] else watermark
        grants[key] = item
    return grants


def capabilities(control, *, reminders=False):
    settings = load_research_settings()
    mode = settings.mode_for(*control.owner, control.root)
    _, revision, _, _ = control.preferences("suggestions")
    result = dict(service=settings.enabled, mode=mode, revision=revision, enabled=False,
                  manual_desktop=not settings.enabled and settings.suggestions_permitted,
                  suggestions_permitted=settings.suggestions_permitted and not configured(),
                  models=[], reason="", workflow_dispatch=False)
    try:
        available(control, reminders=reminders)
        result["enabled"] = True
        if not reminders:
            result["controlled_available"] = settings.controlled_available
            result["models"] = [m.public() for m in catalog(control.root).values()]
    except Blocked as exc:
        result["reason"] = str(exc)
    except HTTPException:
        result["reason"] = "account_unavailable"
    return result


def autonomous_view(control):
    result = control.view()
    result["capabilities"] = caps = capabilities(control)
    cfg, _, _, grants = control.preferences()
    caps["history"] = history_access.capabilities()
    from ..research.followups import enabled
    caps["followup_version"] = int(enabled() and caps["enabled"])
    result["history"] = history_access.summary(control, cfg, grants)
    blocked = grants.get("disabled_reason", "") or ("price_conflict" if result["usage"]["price_conflict"] else "")
    if result["enabled"]:
        try:
            available(control)
            select(control.root, cfg, grants.get("model_revision"))
            for p in cfg.projects:
                validate_project(control, p, grants)
        except (Blocked, LookupError, PermissionError, HTTPException, OSError, Conflict) as exc:
            blocked = str(exc) if isinstance(exc, Blocked) else "grant_changed"
    result["blocked"] = blocked
    result["active"] = result["enabled"] and not blocked and not result["paused"] and caps["enabled"]
    return result


def project_status(control, store):
    """Only return the selected project's remaining allowance to its own card."""
    if tuple(store.scope[:2]) != control.owner or not control.path.is_file():
        return None
    cfg, revision, _, grants = control.preferences()
    project = next((p for p in cfg.projects if (p.workspace_id, p.research_id) == tuple(store.scope[2:])), None)
    if not project or cfg.frequency == "never":
        return None
    available(control)
    validate_project(control, project, grants)
    view = control.view()
    if view["revision"] != revision:
        return None
    item = next(row for row in view["project_usage"] if
                (row["workspace_id"], row["research_id"]) == tuple(store.scope[2:]))
    blocked = "price_conflict" if view["usage"]["price_conflict"] else ""
    try:
        select(control.root, cfg, grants.get("model_revision"))
    except Blocked as exc:
        blocked = str(exc)
    return dict(item, frequency=cfg.frequency, timezone=cfg.timezone, currency=cfg.currency,
                paused=view["paused"], blocked=blocked, server_time=view["server_time"])


@lru_cache(maxsize=256)
def _notice_hint(root, owner, settings, stamps):
    """Cache only routing metadata. Display and delivery still check the live grants."""
    from ..research.delivery import channel
    control = ControlStore(root, *owner)
    if settings.mode_for(*control.owner, control.root) != "suggest" or configured():
        return None
    cfg, revision, _, _ = control.preferences("reminder")
    scopes = {}
    if settings.history_available:
        research, _, _, grants = control.preferences()
        if research.frequency != "never":
            for p in research.projects:
                h = grants.get(history_access.scope_key(p), {}).get("history")
                if h:
                    scopes.setdefault(p.workspace_id, set()).update(h["sources"])
    return channel(cfg), revision, cfg.timezone, {k: tuple(sorted(v)) for k, v in scopes.items()}


def notice_hint(control, workspace_id=''):
    """A completed-task poll must not repeatedly open a disabled control store."""
    if configured() or not control.path.is_file():
        return None
    stamps = []
    for path in (control.path, Path(str(control.path)+"-wal")):
        try:
            st = path.lstat()
            stamps.append((st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns))
        except FileNotFoundError:
            stamps.append(None)
    result = _notice_hint(control.root, control.owner, load_research_settings(), tuple(stamps))
    if result:
        hint = dict(channel=result[0], revision=result[1], timezone=result[2])
        if workspace_id:
            ctx = workdirs.WorkspaceContext(*control.owner, workspace_id)
            workdirs.assert_workspace_active(str(control.root), ctx)
            folder = workdirs.resolve_user_workdir_path(str(control.root), workspace_id,
                                                        tenant_id=ctx.tenant_id, user_id=ctx.user_id)
            files = [load_research_settings().database_path(str(folder))]
            # A chat deletion or a withdrawn source need not touch the
            # project database. Invalidate a cached bell without reading
            # message bodies, opening the knowledge service or creating files.
            if sources := result[3].get(workspace_id):
                from ..research import history_sources

                store = DecisionStore(*control.owner, workspace_id, "", str(folder))
                files.extend(history_sources.paths(store, {"sources": sources}, control.root))
                stamps.append(sources)
            for db in files:
                for path in (db, Path(str(db)+"-wal")):
                    try:
                        st = path.lstat()
                        stamps.append((st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns))
                    except FileNotFoundError:
                        stamps.append(None)
            hint["inbox_revision"] = digest([control.owner, workspace_id, stamps])
        return hint


def reminder_view(control, *, channel_info):
    cfg, rev, _, grants = control.preferences("reminder")
    with control.db() as db:
        recent = [] if not db else [dict(row) for row in db.execute(
            "SELECT channel,state,purpose,updated,delivery_id FROM research_deliveries "
            "WHERE tenant_id=? AND user_id=? ORDER BY updated DESC LIMIT 20", control.owner)]
    return dict(settings=cfg.model_dump(), revision=rev, capabilities=capabilities(control, reminders=True),
                history_projects=history_access.recipients(control, cfg, grants),
                feishu=channel_info, entries=recent, blocked=grants.get("disabled_reason", ""))


def reminder_channel(control, cmd=None):
    # Feishu manager/store SQLite connections are owned by the server event loop.
    from .feishu_schedules import channel_state, require_scope
    channel = channel_state(*control.owner)
    cfg = cmd.settings if cmd else None
    scope = ""
    if cfg and cfg.feishu:
        if not channel["revision"] or channel["revision"] != cfg.feishu_revision:
            raise HTTPException(409, "飞书私聊绑定已变化，请重新确认")
        if any(p.workspace_id != channel["workspace_id"] for p in cfg.projects):
            raise HTTPException(409, "飞书推送仅限当前已绑定工作区")
        try:
            scope = require_scope(*control.owner, channel["workspace_id"])
        except ValueError as exc:
            raise HTTPException(409, "请核对飞书绑定工作区") from exc
    return dict(channel_info=channel, feishu_scope=scope)


def change(control, cmd, *, channel_info=None, feishu_scope=""):
    grants = {}
    before = None
    if isinstance(cmd, UpdateSuggestions):
        if not cmd.settings.enabled:
            before = control.preferences()
        if cmd.settings.enabled and (not load_research_settings().suggestions_permitted or configured()):
            raise PermissionError("当前服务未开放科研建议")
    elif isinstance(cmd, UpdateAutonomy):
        if cmd.action in {"enable", "revoke_history", "disable"}:
            before = control.preferences()
        if cmd.history_changes and control.history_replay(cmd):
            return autonomous_view(control)
        if cmd.settings and (cmd.action == "enable" or (cmd.action == "preview" and cmd.history_changes)):
            available(control)
            select(control.root, cmd.settings, cmd.model_revision)
            grants = _grants(control, cmd.settings.projects, "autonomy", model_revision=cmd.model_revision)
            if cmd.history_changes:
                previews = history_access.confirmations(control, cmd, grants, now=time.time())
                if cmd.action == "preview":
                    return dict(autonomous_view(control), history_preview=previews)
        if cmd.action == "resume":
            available(control)
            current, _, _, previous = control.preferences()
            select(control.root, current, previous.get("model_revision"))
            for project in current.projects:
                validate_project(control, project, previous)
    elif isinstance(cmd, UpdateReminder):
        cfg = cmd.settings
        if cfg.desktop or cfg.feishu:
            available(control, reminders=True)
            if len({(p.workspace_id, p.research_id) for p in cfg.projects}) != len(cfg.projects):
                raise ValueError("提醒范围中存在重复课题")
            if cfg.mode == "silent":
                raise ValueError("静默模式请关闭主动推送")
            grants = _grants(control, cfg.projects, "reminder", channel=cfg,
                             history_projects=cmd.history_projects)
            if cfg.feishu:
                if not feishu_scope:
                    raise Conflict("飞书私聊绑定已变化，请重新确认")
                grants["feishu_scope"] = feishu_scope
    control.change(cmd, grants=grants, now=time.time())
    if before:
        history_access.purge_removed(control, before)
    if isinstance(cmd, UpdateSuggestions) and not cmd.settings.enabled:
        # The settings revision is already the hard fence. Clear stale inbox
        # entries too, without running a job or visiting a subscribed source.
        from .research_authority import recover
        recover(control, retire_only=True)
    return reminder_view(control, channel_info=channel_info) if isinstance(cmd, UpdateReminder) else autonomous_view(control)
