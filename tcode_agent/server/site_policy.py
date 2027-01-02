"""Admission for optional site services. Pausing access precedes resource cleanup."""
from __future__ import annotations

import asyncio
import os
import re
import sqlite3
import uuid

from fastapi import HTTPException

from ..maintenance.paths import Blocked
from ..maintenance import runtime
from . import auth, registration
from .server_discovery import configured, site
from .site_identity import (actor, clear_web, generation, invalidate, membership, now, publish,
                            require, transaction)

# Workload capability is process-local. An old lease cannot enable a new owner.
_ready = None


def isolated():
    owner = runtime.current()
    return bool(owner and owner.lease and _ready is owner.lease and owner.scope["profile"] == "full")


def validate_runner(cfg, proof=None):
    from ..runtime.sandbox.site_proof import validate_runner_at
    from .workdirs import workspace_storage_root
    try:
        base = workspace_storage_root(str(runtime.current().root))
    except (AttributeError, OSError, TypeError, ValueError):
        return False
    return validate_runner_at(cfg, base, proof)


def authorize_dispatch(cfg, payload):
    """Recheck scope on each actual runner send, including transport retries."""
    from pathlib import Path
    from .. import desktop_scope
    from .workdirs import verified_site_path
    if not configured():
        return
    _require_capability(isolated() and runtime.background_allowed() and validate_runner(cfg))
    meta = payload.get("metadata") or {}
    tenant, user, workspace = (meta.get(k) for k in ("tenant_id", "user_id", "workspace_id"))
    require(all(isinstance(v, str) and v for v in (tenant, user, workspace, meta.get("execution_id"))))
    base = verified_site_path(tenant, user, workspace)
    try:
        owner = desktop_scope.scope(base)
    except desktop_scope.Unavailable as exc:
        raise HTTPException(403, "未获准启动执行") from exc
    path = Path(payload.get("host_workspace") or "")
    require((tenant, user, workspace) == (owner["tenant_id"], owner["user_id"], owner["workspace_id"])
            and path != base and path.is_relative_to(base) and path.resolve() == path and path.is_dir()
            and payload.get("env", {}) in ({}, {"TALL_WORKSPACE": "/workspace"})
            and payload.get("network") == "none" and not payload.get("mounts")
            and payload.get("user") == cfg.user and payload.get("image") == cfg.image
            and payload.get("read_only") is True and payload.get("tmpfs") == cfg.tmpfs)


async def admit_execution():
    global _ready
    from ..runtime.sandbox.base import get_sandbox_runtime, load_sandbox_config, strict_isolation_enabled
    _ready = None
    owner = runtime.current()
    if strict_isolation_enabled() and owner.scope["profile"] == "full":
        try:
            cfg = load_sandbox_config()
            if validate_runner(cfg):
                runner = get_sandbox_runtime(cfg)
                proof = await asyncio.wait_for(runner.site_policy(), 12)
                if isinstance(proof, dict) and validate_runner(cfg, proof):
                    _ready = owner.lease
        except (OSError, ValueError, RuntimeError, TimeoutError):
            _ready = None
    if site().mode == "public" and not isolated():
        raise Blocked("site_runner_unavailable")


def schedules_enabled():
    return runtime.background_allowed() and isolated() and os.getenv("TCODE_SITE_SCHEDULES") == "1"


def _require_capability(available):
    require(available, 403, "本站未启用此能力")


JOB_RESULT = "/api/mcp-apps/v1/job-result"


def permit(path, method, user):
    """Approved HTTP families. Unsupported/background interfaces stay closed."""
    read = method in {"GET", "HEAD"}
    if method == "DELETE" and path.startswith("/api/tenants/") and path.count("/") == 3:
        raise HTTPException(403, "本站未开放永久删除")
    if path == "/api/tenants" or path.startswith(("/api/tenants/", "/api/devices", "/api/invitations/",
                                                   "/api/auth/", "/api/admin/users", "/api/admin/runtime-capacity")):
        return
    if path == "/api/config/web-models/test" and method == "POST":
        # The site boundary and the route require an instance administrator.
        # This fixed probe resolves a saved model and uses the same outbound
        # policy as chat. It never runs a command or accepts a caller URL.
        return
    if path.startswith(("/api/config/web-models", "/api/config/websearch", "/api/mcp/config",
                        "/api/config/internet-content", "/api/artifact-services/config", "/api/artifact-services/test")):
        if path.endswith(("/test", "/check", "/discover")) or path.startswith("/api/mcp/config") and not read:
            # Managed MCP registration does not expose a shell or a raw
            # client. The route still checks the administrator and row type.
            if not isolated():
                from .compute.mcp_config import available
                from .direct_mcp import available as direct_available
                prefix = r"/api/mcp/config/[A-Za-z0-9][A-Za-z0-9._-]{0,63}"
                allowed = (method in {"DELETE", "PUT"} and re.fullmatch(prefix, path)
                           or method == "POST" and re.fullmatch(prefix + "/test", path))
                _require_capability(allowed and (available() or direct_available()))
        return
    if path.startswith(("/api/scheduled-tasks", "/api/notifications")):
        _require_capability(schedules_enabled())
        return
    if path.startswith("/api/admin/scheduled"):
        raise HTTPException(403, "不能读取或代操作其他成员的计划")
    if path == "/api/workdirs" or path in {"/api/sessions", "/api/sessions/bootstrap"}:
        return
    if path == JOB_RESULT and method == "POST":
        return
    if path == "/api/async-completions" and read:
        return
    if method == "POST" and re.fullmatch(r"/api/async-completions/(?:read-all|async-[a-f0-9]{32}/read)", path):
        return
    if path.startswith("/api/workdirs/"):
        _require_capability(not path.endswith("/purge"))
        return
    if path.startswith("/api/sessions/"):
        # No side-chat injection, project copies, alternate runtimes or auxiliary model calls.
        suffix = path.split("/", 4)[4] if path.count("/") > 3 else ""
        _require_capability(
            read and re.fullmatch(r"(?:|delete-status|side-chats|model-calls|chat-receipts/[a-zA-Z0-9._:-]{1,160}|archived-(?:events|revisions)(?:/\d+)?)", suffix)
            or method in {"PATCH", "DELETE"} and not suffix and path.count("/") == 3
            or method == "POST" and re.fullmatch(r"(?:un)?archive|archived-revisions/\d+/restore", suffix)
            or method == "POST" and re.fullmatch(r"async-completions/(?:read|exec-[0-9a-f]{32}/continued)", suffix)
        )
        return
    if path.startswith(("/api/files", "/api/media/")):
        _require_capability(not path.endswith("html-preview"))
        return
    if (path.startswith("/api/chat/guidance/") or path == "/api/chat/guide"
            or (method == "POST" and path == "/api/chat/stop-reply")):
        from .site_history import basic_project_reads
        _require_capability((isolated() or basic_project_reads()) and (read or method in {"POST", "DELETE"}))
        return
    if path.startswith("/api/workflow/"):
        # Tenant-owned drafts/templates can be edited without granting an executor.
        if (not read and (path.startswith("/api/workflow/runs")
                or path.endswith(("/confirm", "/restart", "/continue", "/execute")))):
            _require_capability(isolated())
        return
    if path.startswith("/api/paper-wiki/"):
        _require_capability(os.getenv("TCODE_SITE_WIKI") == "1" and not path.startswith("/api/paper-wiki/service/")
                            and (read or method == "POST" and path in {
                                "/api/paper-wiki/evidence-center/saved", "/api/paper-wiki/evidence-center/bookmark",
                                "/api/paper-wiki/evidence-center/list", "/api/paper-wiki/evidence-center/detail",
                            } or path.startswith(("/api/paper-wiki/share-collections",
                                                         "/api/paper-wiki/shares"))))
        return
    if path.startswith("/api/skills"):
        _require_capability(read or path.endswith("/activation"))
        return
    if (read and path == "/api/symphony/local-issues"
            or method == "DELETE" and path == "/api/symphony/local-issue"
            or method == "POST" and path == "/api/symphony/local-issues/batch-delete"):
        # Read or dismiss an owned board record. No access to the local tracker.
        return
    if method=='POST' and re.fullmatch(r'/api/runtime/jobs/[A-Za-z0-9._:-]{1,160}/cancel',path):
        _require_capability(bool(getattr(runtime.current(),'compute',None)))
        return
    if read and path.startswith(("/api/swarm/sessions/", "/api/runtime/jobs/", "/api/chat/status/",
                                "/api/evidence", "/api/ontology", "/api/research/", "/api/subagents/")):
        return
    if method == "POST" and path == "/api/evidence/resolve":
        return  # A typed read. Index rebuilds and asset maintenance remain closed.
    if method == "POST" and path == "/api/ontology/source-policy":
        return  # Only one verified workspace setting. Schema/ingestion remain closed.
    if path in {"/api/config/learning", "/api/config/rsi", "/api/chat/cancel",
                "/api/chat/question", "/api/chat/permission"}:
        return
    if read and path in {"/api/models", "/api/agents", "/api/teams", "/api/chat/runtimes", "/api/mcp/status",
                         "/api/mcp/tools", "/api/session-search", "/api/usage/sessions", "/api/usage/activity"}:
        return
    raise HTTPException(403, "本站未开放此入口")


def authority(tenant, user):
    """Durable epoch for work not tied to a single browser or device session."""
    if not configured():
        return ""
    with auth._connect() as db:
        if not membership(db, user, tenant):
            return None
        epoch = f"{site().instance}:{generation(db, tenant, '')}:{generation(db, tenant, user)}"
        owner = runtime.current()
        if owner.scope.get("site_move") == "committed":
            moved = owner.scope.get("receipt", {}).get("snapshot")
            if not moved:
                return None
            epoch += ":" + moved
        return epoch


async def _stop(tenant, user=""):
    from .state import ServerState
    sessions = [(sid, s) for sid, s in list(ServerState.sessions.items()) if isinstance(s, dict)
                and s.get("tenant_id") == tenant and (not user or s.get("user_id") == user)]
    children = [task for _, session in sessions
                for task in (session.get("workflow_auto_continue_tasks") or {}).values()
                if isinstance(task, asyncio.Task) and not task.done()]
    for task in children:
        task.cancel()
    if children:
        _, pending = await asyncio.wait(children, timeout=5)
        if pending:
            raise RuntimeError("workflow_stopping")
    for sid, _ in sessions:
        if ServerState.is_running(sid):
            await ServerState.cancel_session(sid, clear_guidance=True)
    from ..scheduled_tasks import get_scheduled_task_store
    count = 0
    if (runtime.current().root / ".tcode/scheduled_tasks.sqlite").is_file():
        count = get_scheduled_task_store().suspend_scope(tenant, user)
    if any(ServerState.is_running(sid) for sid, _ in sessions):
        raise RuntimeError("active_sessions")
    if isolated():
        from ..runtime.sandbox import get_sandbox_runtime
        active = await get_sandbox_runtime().list_persistent_runtimes(tenant_id=tenant)
        if any(r.get("active_jobs") and (not user or r.get("user_id") == user) for r in active):
            raise RuntimeError("active_isolated_work")
    return count


async def finish_pause(tid):
    count = await _stop(tid)
    with transaction() as db:
        changed = db.execute("UPDATE site_pauses SET status='paused' WHERE tenant=? AND status='pending'",
                             (tid,)).rowcount
        if changed:
            publish(db, "pause_finished", "", tid)
    return count


async def retry_pauses():
    if not schedules_enabled() and (runtime.current().root / ".tcode/scheduled_tasks.sqlite").is_file():
        from ..scheduled_tasks import get_scheduled_task_store
        get_scheduled_task_store().suspend_scope()
    with auth._connect() as db:
        removals = db.execute("SELECT * FROM site_member_cleanup").fetchall()
        pending = db.execute("SELECT tenant FROM site_pauses WHERE status='pending'").fetchall()
    for entry in removals:
        try:
            await _finish_member(entry["tenant"], entry["user"], entry["revoke_shares"])
        except (OSError, RuntimeError, sqlite3.Error):
            continue
    for item in pending:
        try:
            await finish_pause(item["tenant"])
        except (OSError, RuntimeError, sqlite3.Error, TimeoutError):
            # Failed cleanup is never grounds for reactivation.
            continue


async def pause(request, tid):
    with transaction() as db:
        caller = registration._manager(db, request, tid, owner=True)
        op = uuid.uuid4().hex
        db.execute("UPDATE tenants SET status='inactive',updated_at=? WHERE id=?", (now(), tid))
        invalidate(db, tenant=tid)
        db.execute("INSERT OR REPLACE INTO site_pauses VALUES (?,?,'pending',?)", (tid, op, now()))
        publish(db, "pause", caller.user_id, tid)
    try:
        count = await finish_pause(tid)
        state = "paused"
    except (RuntimeError, OSError, sqlite3.Error, TimeoutError):
        state, count = "pending", 0
    return {"tenant": registration._summary(caller.user_id, tid), "cleanup": state,
            "operation_id": op, "suspended_scheduled_tasks": count}


def restore(request, tid):
    with transaction() as db:
        session = actor(request, db)
        user = session.user
        auth._require_target_tenant_role(db, user.user_id, tid, {"owner"})
        require(db.execute("DELETE FROM site_pauses WHERE tenant=? AND status='paused'", (tid,)).rowcount,
                409, "租户尚未完成暂停清理或已恢复")
        db.execute("UPDATE tenants SET status='active',updated_at=? WHERE id=?", (now(), tid))
        invalidate(db, tenant=tid)
        if not user.tenant_id:
            clear_web(db, session.key)
        publish(db, "restore", user.user_id, tid)
    return {"tenant": registration._summary(user.user_id, tid), "resumed_scheduled_tasks": 0}


async def _finish_member(tid, uid, removed):
    from .wiki_shares import WikiShareStore, wiki_share_db_path
    root = str(runtime.current().root)
    result = {}
    if removed and wiki_share_db_path(root).is_file():
        result["wiki_shares_deleted"] = WikiShareStore(root).delete_member_data(tenant_id=tid, user_id=uid)
    await _stop(tid, uid)
    with transaction() as db:
        db.execute("DELETE FROM site_member_cleanup WHERE tenant=? AND user=?", (tid, uid))
        publish(db, "cleanup", "", tid + "/" + uid)
    return result


async def edit_member(request, tid, uid, payload=None):
    result = registration.edit_member(request, tid, uid, payload)
    with auth._connect() as db:
        row = db.execute("SELECT * FROM site_member_cleanup WHERE tenant=? AND user=?", (tid, uid)).fetchone()
    if row:
        try:
            result.update(await _finish_member(tid, uid, row["revoke_shares"]))
        except (OSError, RuntimeError, sqlite3.Error):
            result["cleanup"] = "pending"
    return result
