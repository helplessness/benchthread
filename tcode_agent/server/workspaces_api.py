"""Workspace creation, soft deletion, purge and recovery.

Routes retain their original paths and are registered by app.py.
"""

import asyncio
import os
import shutil
import stat
import weakref
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Request

from ..research import (
    ResearchDeadLetterReplayer,
    ResearchEventStore,
    load_research_settings,
)
from ..runtime.sandbox import get_sandbox_runtime, load_sandbox_config, sandbox_enabled
from ..runtime.shared_tracker import SharedTracker
from ..scheduled_tasks import get_scheduled_task_service
from ..session.manager import SessionManager
from ..team.registry import WorkerRegistry
from . import workdirs as workdir_utils
from ._shared import _terminate_session_processes
from .workspace_scope import (
    _create_user_workdir,
    _list_user_workdirs,
    _session_owner_kwargs,
    _session_owner_kwargs_from_session,
    _user_workdirs_root,
    _workdir_template_root,
    _workspace_context_from_request,
)
from .kanban import KanbanHiddenStore
from .schemas import WorkdirCreateRequest
from .state import ServerState
from .wiki_shares import WikiShareStore

router = APIRouter()


_WORKSPACE_DELETE_LOCKS: weakref.WeakValueDictionary[
    tuple[str, str, str], asyncio.Lock
] = weakref.WeakValueDictionary()


_WORKSPACE_PURGE_TASKS: dict[tuple[str, str, str], asyncio.Task] = {}


_WORKSPACE_PURGE_RESULTS: dict[tuple[str, str, str], dict[str, Any]] = {}


def _cleanup_error_message(error: object) -> str:
    text = str(error)
    if "MCP server 'job-protocol-mcp' not found" in text:
        return "工作区仍有未确认停止的远程任务，但任务服务当前未连接。请在设置中检查 Job Protocol 连接后重试清理；为保护数据，文件尚未永久删除。"
    return text


def _workspace_changed() -> HTTPException:
    return HTTPException(409, "workspace state changed; retry the request")


@router.get("/api/workdirs/storage", include_in_schema=False)
@router.post("/api/workdirs/storage", include_in_schema=False)
async def storage_usage(request: Request):
    from .server_discovery import configured
    from .storage import storage

    # Named deployments require the workbench's device and membership checks.
    if configured():
        raise HTTPException(403)
    from .auth import current_user_from_request
    owner = current_user_from_request(request) or workdir_utils.resolve_workspace_context()
    token = None
    if request.method == "POST":
        from .workbench import CleanHistory, ReviewChats, RemoveChat
        from pydantic import TypeAdapter
        try:
            if request.headers.get("content-type", "").split(";")[0] != "application/json":
                raise HTTPException(415)
            cmd = TypeAdapter(CleanHistory | ReviewChats | RemoveChat).validate_json(await request.body())
        except ValueError:
            raise HTTPException(422, "请重新确认清理范围") from None
        if isinstance(cmd, (ReviewChats, RemoveChat)):
            from .storage_chats import storage_chats
            return await storage_chats(ServerState.get_workdir(), owner, cmd)
        token = cmd.confirmation_token
    return await storage(ServerState.get_workdir(), owner, token)


@router.get("/api/workdirs")
async def list_workdirs(request: Request):
    workspace_context = _workspace_context_from_request(request)
    workdirs = _list_user_workdirs(workspace_context)
    from .project_files import project_names
    names = project_names(ServerState.get_workdir(), workspace_context)
    for item in workdirs:
        if item["name"] in names:
            item["project_name"] = names[item["name"]]
    return {
        "tenant_id": workspace_context.tenant_id,
        "user_id": workspace_context.user_id,
        "workspace_id": workspace_context.workspace_id,
        "root": _user_workdirs_root(workspace_context).as_posix(),
        "template_root": _workdir_template_root().as_posix(),
        "workdirs": workdirs,
    }


@router.post("/api/workdirs")
async def create_workdir(payload: WorkdirCreateRequest, request: Request):
    workspace_context = _workspace_context_from_request(
        request,
        workdir_name=payload.name,
    )
    created = _create_user_workdir(payload.name, workspace_context)
    return {
        "status": "created",
        "tenant_id": workspace_context.tenant_id,
        "user_id": workspace_context.user_id,
        "workdir": created,
    }


async def _quiesce_workspace_sessions(
    workspace_context: workdir_utils.WorkspaceContext,
) -> dict[str, Any]:
    owner = _session_owner_kwargs(workspace_context, include_workspace=True)
    server_workdir = ServerState.get_workdir()
    persisted_sessions = await asyncio.to_thread(SessionManager.get_all_sync)
    matched_sessions = {
        session.id: session
        for session in persisted_sessions.values()
        if _record_targets_workspace(
            session,
            workspace_context,
            server_workdir=server_workdir,
        )
    }
    session_ids = set(matched_sessions)
    session_ids.update(
        session_id
        for session_id, runtime in list(ServerState.sessions.items())
        if _record_targets_workspace(
            runtime,
            workspace_context,
            server_workdir=server_workdir,
        )
    )
    warnings: dict[str, str] = {}
    for session_id in sorted(session_ids):
        try:
            await ServerState.cancel_session(session_id, clear_guidance=True)
            persisted = matched_sessions.get(session_id)
            await _terminate_session_processes(
                session_id,
                owner_kwargs=(
                    _session_owner_kwargs_from_session(persisted)
                    if persisted is not None
                    else owner
                ),
            )
            await ServerState.cleanup_session(session_id)
        except Exception as exc:
            warnings[session_id] = str(exc)
    return {
        "quiesced_session_ids": sorted(session_ids),
        "warnings": warnings,
    }


def _workspace_owner_key(
    workspace_context: workdir_utils.WorkspaceContext,
) -> tuple[str, str, str]:
    return (
        workspace_context.tenant_id,
        workspace_context.user_id,
        workspace_context.workspace_id,
    )


def _record_value(record: Any, name: str) -> str:
    if isinstance(record, dict):
        value = record.get(name)
        metadata = record.get("metadata")
    else:
        value = getattr(record, name, None)
        metadata = getattr(record, "metadata", None)
    if value not in (None, ""):
        return str(value).strip()
    if isinstance(metadata, dict):
        return str(metadata.get(name) or "").strip()
    return ""


def _record_owner_key(record: Any) -> tuple[str, str, str]:
    return tuple(
        _record_value(record, name)
        for name in ("tenant_id", "user_id", "workspace_id")
    )


def _record_targets_workspace(
    record: Any,
    workspace_context: workdir_utils.WorkspaceContext,
    *,
    server_workdir: str,
) -> bool:
    """Match both current owner metadata and legacy path-encoded ownership."""

    actual_context = workdir_utils.workspace_context_from_managed_path(
        server_workdir,
        _record_value(record, "workdir"),
    )
    if actual_context is not None:
        return actual_context == workspace_context
    return _record_owner_key(record) == _workspace_owner_key(workspace_context)


def _record_targets_hidden_workspace(
    record: Any,
    *,
    server_workdir: str,
    visibility_cache: Optional[dict[workdir_utils.WorkspaceContext, bool]] = None,
) -> bool:
    """Treat a managed workdir as authoritative over stale owner metadata."""

    actual_context = workdir_utils.workspace_context_from_managed_path(
        server_workdir,
        _record_value(record, "workdir"),
    )
    if actual_context is None:
        tenant_id, user_id, workspace_id = _record_owner_key(record)
        if not all((tenant_id, user_id, workspace_id)):
            return False
        actual_context = workdir_utils.resolve_workspace_context(
            tenant_id=tenant_id,
            user_id=user_id,
            workspace_id=workspace_id,
        )

    if visibility_cache is not None and actual_context in visibility_cache:
        return visibility_cache[actual_context]
    # The session list also derives groups from historical rows. Never let
    # one such row reintroduce an unregistered tracker directory as a project.
    from .. import desktop_scope
    if desktop_scope.local():
        try:
            workdir_utils.assert_selectable_workspace(server_workdir, actual_context)
            hidden = False
        except (HTTPException, OSError):
            hidden = True
    else:
        hidden = workdir_utils.workspace_is_hidden(server_workdir, actual_context)
    if visibility_cache is not None:
        visibility_cache[actual_context] = hidden
    return hidden


def _check_purge_tree(target, quarantine, state):
    """Only the generation reviewed before fencing may be moved or erased."""
    from .. import desktop_scope

    message = "工作区目录已变化，已停止清理。请核对原工作区。"
    if (target.resolve() != target or quarantine.resolve() != quarantine
            or (target.exists() and quarantine.exists())):
        raise HTTPException(409, message)
    if not desktop_scope.managed():
        return
    if not state:
        raise HTTPException(409, message)
    generation = state["generation"]
    if state["status"] == "deleted":
        if not target.is_dir():
            raise HTTPException(409, message)
    else:
        # The first transition to purging fenced the retired generation.
        # Re-entering after a failure must never fence a second generation.
        generation -= 1
    folder = target if target.exists() else quarantine
    if folder.exists():
        try:
            desktop_scope.verify_marker(folder, dict(state, generation=generation))
        except (OSError, ValueError):
            raise HTTPException(409, message) from None


def _move_workspace_to_purge_quarantine(target: Path, quarantine: Path, state) -> bool:
    """Move the verified original tree before removing central records."""
    quarantine.parent.mkdir(parents=True, exist_ok=True)
    _check_purge_tree(target, quarantine, state)
    if target.exists():
        os.rename(target, quarantine)
        _check_purge_tree(target, quarantine, state)
    return quarantine.exists()


def _make_purge_tree_owner_writable(root: Path) -> None:
    """Restore owner permissions needed to remove an isolated workspace tree.

    Protein Run inputs and other immutable snapshots may intentionally use
    0555 directories and 0444 files.  Once the workspace has been moved into
    purge quarantine, those protections are no longer useful and prevent
    ``shutil.rmtree`` from unlinking children.  Never follow symlinks while
    normalizing permissions: linked resources must be unlinked, not changed.
    """

    if root.is_symlink():
        raise RuntimeError("workspace purge quarantine must not be a symlink")

    def make_writable(path: Path, *, directory: bool) -> None:
        try:
            info = path.lstat()
            current_mode = info.st_mode
            if not directory and info.st_nlink > 1:
                return
        except FileNotFoundError:
            return
        if stat.S_ISLNK(current_mode):
            return
        required = stat.S_IRUSR | stat.S_IWUSR
        if directory:
            required |= stat.S_IXUSR
        mode = stat.S_IMODE(current_mode) | required
        chmod_kwargs = (
            {"follow_symlinks": False}
            if os.chmod in os.supports_follow_symlinks
            else {}
        )
        os.chmod(path, mode, **chmod_kwargs)

    make_writable(root, directory=True)

    def raise_walk_error(error: OSError) -> None:
        raise error

    for current_root, directories, files in os.walk(
        root,
        topdown=True,
        onerror=raise_walk_error,
        followlinks=False,
    ):
        current = Path(current_root)
        make_writable(current, directory=True)
        for name in directories:
            make_writable(current / name, directory=True)
        for name in files:
            make_writable(current / name, directory=False)


_BUSY = "工作区还有运行中或结果待核实的任务，请先在任务看板核对。"


def _jobs_idle(root, context, target, quarantine):
    from ..maintenance.runtime import current
    from . import job_protocol, site_history
    from .compute.sessions import has_unfinished_workspace_job

    key = _workspace_owner_key(context)
    if not job_protocol.workspace_jobs_idle(root, context):
        return False
    if site_history.configured():
        service = getattr(current(), "compute", None)
        if service is not None:
            with service.store.open() as db:
                if has_unfinished_workspace_job(db, service.instance, *key):
                    return False
        elif (Path(root) / ".tcode/site-compute.sqlite3").exists():
            raise RuntimeError("站点任务服务不可用")
    if get_scheduled_task_service().store.has_running_workspace_task(*key):
        return False
    folder = target if target.exists() else quarantine
    # The async board also reads the server tracker, even after quarantine.
    for store in dict.fromkeys((Path(root), folder)):
        if not store.exists():
            continue
        tasks = SharedTracker.list_tasks(str(store), kind="symphony_local_issue", include_deleted=True)
        for task in tasks:
            workspace = task.get("workspace") or {}
            if _record_owner_key(workspace) != key:
                continue
            status = task.get("status")
            purge = (task.get("metadata") or {}).get("workspace_purge")
            if (status not in {"completed", "failed", "cancelled", "duplicate"}
                    or (purge and not purge.get("remote_terminated"))):
                return False
    return True


async def require_purge_idle(context):
    """Read-only preflight, repeated at acceptance and on crash recovery. Never cancel to make progress."""
    from .sessions_api import _require_session_stopped

    root = ServerState.get_workdir()
    target = workdir_utils.resolve_user_workdir_path(
        root, context.workspace_id, tenant_id=context.tenant_id, user_id=context.user_id)
    quarantine = workdir_utils.workspace_purge_path(root, context)
    try:
        state = workdir_utils.workspace_state(root, context)
        _check_purge_tree(target, quarantine, state)
        if not await asyncio.to_thread(_jobs_idle, root, context, target, quarantine):
            raise HTTPException(423, _BUSY)
        rows = await SessionManager._workspace_cleanup_rows(context, state)
        for row in rows:
            if not _record_targets_workspace(row, context, server_workdir=root):
                raise _workspace_changed()
            _require_session_stopped(row, busy_status=423)
        for sid, runtime in list(ServerState.sessions.items()):
            if (_record_targets_workspace(runtime, context, server_workdir=root)
                    and (ServerState.get_turn_task(sid) or ServerState.get_guidance_task(sid))):
                raise HTTPException(423, _BUSY)
        return rows
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(503, "暂时无法核对工作区任务，未执行清理。") from exc


async def _purge_workspace_data(
    workspace_context: workdir_utils.WorkspaceContext,
    *,
    expected_state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    server_workdir = ServerState.get_workdir()
    key = _workspace_owner_key(workspace_context)
    target = workdir_utils.resolve_user_workdir_path(
        server_workdir,
        workspace_context.workspace_id,
        tenant_id=workspace_context.tenant_id,
        user_id=workspace_context.user_id,
    )
    quarantine = workdir_utils.workspace_purge_path(server_workdir, workspace_context)
    lock = _WORKSPACE_DELETE_LOCKS.setdefault(key, asyncio.Lock())

    def observed_state() -> dict[str, Any]:
        latest = workdir_utils.workspace_state(server_workdir, workspace_context) or {}
        return {"status": latest.get("status", "active"), "workspace_state": latest}

    async with lock:
        current = workdir_utils.workspace_state(server_workdir, workspace_context) or {}
        if current.get("status") != "purging" or (expected_state is not None and current != expected_state):
            return {"status": current.get("status", "active"), "workspace_state": current}

        def checkpoint(stage: str, *, status: str = "purging", last_error: str = "") -> dict[str, Any]:
            nonlocal current
            current = workdir_utils.set_workspace_state(
                server_workdir, workspace_context, status, purge_stage=stage, last_error=last_error,
                expected_state=current,
            )
            return current

        try:
            checkpoint("fencing")
            # Trash already stopped this project's sessions. The fenced,
            # owner-checked inventory is authoritative here. Never cancel other
            # jobs or re-scan every open journal to make deletion go through.
            session_rows = await require_purge_idle(workspace_context)

            checkpoint("sandbox_cleanup")
            sandbox_cleanup: dict[str, Any] = {"status": "disabled"}
            if sandbox_enabled():
                sandbox_config = load_sandbox_config()
                try:
                    sandbox_cleanup = await get_sandbox_runtime(
                        sandbox_config
                    ).cleanup_workspace(
                        tenant_id=workspace_context.tenant_id,
                        user_id=workspace_context.user_id,
                        workspace_id=workspace_context.workspace_id,
                        purge_data=True,
                    )
                except Exception as sandbox_exc:
                    # The remote runner is optional unless require_runner=true.
                    # Its missing token or temporary unavailability must not
                    # leave local Workspace metadata permanently undeletable.
                    # Keep the warning in the terminal tombstone so operators
                    # can see that remote cleanup was not confirmed.
                    if sandbox_config.require_runner or not sandbox_config.runner_url:
                        raise
                    sandbox_cleanup = {
                        "status": "skipped_unavailable",
                        "cleanup_pending": True,
                        "warning": str(sandbox_exc)[:2000],
                    }
                if (
                    sandbox_cleanup.get("status") != "skipped_unavailable"
                    and sandbox_cleanup.get("runtime_data_purged") is not True
                ):
                    raise RuntimeError(
                        "sandbox runner does not confirm purge_data support; upgrade runner before retrying"
                    )
            checkpoint("workspace_data_cleanup")
            from .job_protocol import retire_workspace_jobs
            from ..workspace.write_receipt import purge_workspace_receipts
            retired_jobs = await asyncio.to_thread(retire_workspace_jobs, server_workdir, workspace_context)
            await asyncio.to_thread(purge_workspace_receipts, workspace_context)
            research_deleted: dict[str, Any] = {
                "records": {},
                "removed_paths": [],
                "dead_letters": 0,
            }
            research_workdir = target if target.exists() else quarantine
            research_settings = load_research_settings()
            research_db = research_settings.database_path(
                research_workdir.as_posix()
            )
            if research_db.exists():
                research_deleted = await asyncio.to_thread(
                    ResearchEventStore.delete_workspace_data,
                    tenant_id=workspace_context.tenant_id,
                    user_id=workspace_context.user_id,
                    workspace_id=workspace_context.workspace_id,
                    workdir=research_workdir.as_posix(),
                    settings=research_settings,
                )
            dead_letter_path = research_settings.dead_letter_path(
                research_workdir.as_posix()
            )
            if dead_letter_path.exists():
                research_deleted["dead_letters"] = await asyncio.to_thread(
                    ResearchDeadLetterReplayer.delete_workspace_data,
                    tenant_id=workspace_context.tenant_id,
                    user_id=workspace_context.user_id,
                    workspace_id=workspace_context.workspace_id,
                    workdir=research_workdir.as_posix(),
                    settings=research_settings,
                )

            checkpoint("quarantine")
            files_quarantined = await asyncio.to_thread(
                _move_workspace_to_purge_quarantine,
                target,
                quarantine,
                current,
            )

            checkpoint("metadata_cleanup")
            for session in session_rows:
                await WorkerRegistry.delete(session.id)
            # 先按已核验的归属和代次写入删除标记，再清除历史正文。
            from ..session.retirement import erase_deleted_history
            ids = [session.id for session in session_rows]
            if ids:
                # Normal list/get visibility intentionally hides this workspace.
                await SessionManager.clear(session_ids=ids, _retiring=(*key, current["generation"] - 1))
            await asyncio.to_thread(
                erase_deleted_history, server_workdir, workspace_context, current["generation"] - 1, ids,
            )

            scheduled_deleted = await asyncio.to_thread(
                get_scheduled_task_service().store.delete_workspace_data,
                tenant_id=workspace_context.tenant_id,
                user_id=workspace_context.user_id,
                workspace_id=workspace_context.workspace_id,
            )
            tracker_deleted = await asyncio.to_thread(
                SharedTracker.delete_workspace_data,
                tenant_id=workspace_context.tenant_id,
                user_id=workspace_context.user_id,
                workspace_id=workspace_context.workspace_id,
                workdir=server_workdir,
            )
            hidden_kanban_deleted = await asyncio.to_thread(
                KanbanHiddenStore.delete_workspace_data,
                server_workdir,
                tenant_id=workspace_context.tenant_id,
                user_id=workspace_context.user_id,
                workspace_id=workspace_context.workspace_id,
            )
            wiki_shares_deleted = await asyncio.to_thread(
                WikiShareStore(server_workdir).delete_workspace_data,
                tenant_id=workspace_context.tenant_id,
                owner_user_id=workspace_context.user_id,
                workspace_id=workspace_context.workspace_id,
            )

            checkpoint("delete_files")
            # Never recurse into a directory recreated at the visible path.
            _check_purge_tree(target, quarantine, current)
            if quarantine.exists():
                await asyncio.to_thread(_make_purge_tree_owner_writable, quarantine)
                _check_purge_tree(target, quarantine, current)
                await asyncio.to_thread(shutil.rmtree, quarantine)
            remaining = [
                path.as_posix()
                for path in (target, quarantine)
                if path.exists()
            ]
            if remaining:
                raise RuntimeError(
                    "workspace purge left residual paths: " + ", ".join(remaining)
                )
            state = checkpoint("complete", status="purged")
            result = {
                "status": "purged",
                "tenant_id": workspace_context.tenant_id,
                "user_id": workspace_context.user_id,
                "workspace_id": workspace_context.workspace_id,
                "files_quarantined": files_quarantined,
                "sessions_deleted": len(session_rows),
                "scheduled_records_deleted": sum(scheduled_deleted.values()),
                "tracker_records_deleted": sum(tracker_deleted.values()),
                "local_job_receipts_retired": retired_jobs,
                "hidden_kanban_records_deleted": hidden_kanban_deleted,
                "wiki_share_records_deleted": sum(wiki_shares_deleted.values()),
                "research_records_deleted": sum(
                    dict(research_deleted.get("records") or {}).values()
                ),
                "research_dead_letters_deleted": int(
                    research_deleted.get("dead_letters") or 0
                ),
                "research_paths_deleted": list(
                    research_deleted.get("removed_paths") or []
                ),
                "sandbox": sandbox_cleanup,
                "workspace_state": state,
            }
            _WORKSPACE_PURGE_RESULTS[key] = result
            return result
        except workdir_utils.WorkspaceStateConflict:
            return observed_state()
        except Exception as exc:
            detail = _cleanup_error_message(exc)
            try:
                state = checkpoint(str(current.get("purge_stage") or "failed"), status="purge_failed", last_error=detail)
            except workdir_utils.WorkspaceStateConflict:
                return observed_state()
            _WORKSPACE_PURGE_RESULTS[key] = {
                "status": "purge_failed",
                "tenant_id": workspace_context.tenant_id,
                "user_id": workspace_context.user_id,
                "workspace_id": workspace_context.workspace_id,
                "error": detail,
                "workspace_state": state,
            }
            return _WORKSPACE_PURGE_RESULTS[key]


def _workspace_purge_done(
    key: tuple[str, str, str],
):
    def _done(task: asyncio.Task) -> None:
        try:
            task.result()
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            _WORKSPACE_PURGE_RESULTS[key] = {
                "status": "purge_failed",
                "error": str(exc),
            }
        finally:
            if _WORKSPACE_PURGE_TASKS.get(key) is task:
                _WORKSPACE_PURGE_TASKS.pop(key, None)

    return _done


def _resume_interrupted_workspace_purges() -> int:
    """Resume durable purge state machines left in ``purging`` on restart."""

    server_workdir = ServerState.get_workdir()
    resumed = 0
    for row in workdir_utils.list_all_workspace_states(
        server_workdir,
        statuses={"purging"},
    ):
        context = workdir_utils.WorkspaceContext(
            tenant_id=str(row.get("tenant_id") or ""),
            user_id=str(row.get("user_id") or ""),
            workspace_id=str(row.get("workspace_id") or ""),
        )
        key = _workspace_owner_key(context)
        existing = _WORKSPACE_PURGE_TASKS.get(key)
        if existing is not None and not existing.done():
            continue
        task = asyncio.create_task(
            _purge_workspace_data(context, expected_state=row),
            name=(
                "workspace-purge-recovery:"
                f"{context.tenant_id}:{context.user_id}:{context.workspace_id}"
            ),
        )
        _WORKSPACE_PURGE_TASKS[key] = task
        task.add_done_callback(_workspace_purge_done(key))
        resumed += 1
    return resumed


@router.delete("/api/workdirs/{workdir_name}")
async def delete_workdir(workdir_name: str, request: Request):
    tag = request.headers.get("if-match")
    if tag is not None and (len(tag) != 66 or tag[0] != '"' or tag[-1] != '"'):
        raise _workspace_changed()
    return await move_to_trash(workdir_name, request, expected_snapshot=tag[1:-1] if tag else None)


async def move_to_trash(workdir_name: str, request: Request, *, expected_snapshot=None):
    workspace_context = _workspace_context_from_request(
        request,
        workspace_id=workdir_name,
        workdir_name=workdir_name,
    )
    server_workdir = ServerState.get_workdir()
    target = workdir_utils.resolve_user_workdir_path(
        server_workdir,
        workdir_name,
        tenant_id=workspace_context.tenant_id,
        user_id=workspace_context.user_id,
    )
    key = _workspace_owner_key(workspace_context)
    lock = _WORKSPACE_DELETE_LOCKS.setdefault(key, asyncio.Lock())
    async with lock:
        if not target.is_dir():
            raise HTTPException(404, "workdir not found")
        current = workdir_utils.workspace_state(server_workdir, workspace_context) or {}
        from . import site_history
        if site_history.configured():
            from .sessions_api import preview_workspace_session_deletion

            # The same review as clearing the folder, under the workspace lock.
            # An outstanding station job must not lose its original workspace.
            preview = await preview_workspace_session_deletion(workdir_name, request)
            if expected_snapshot is not None and expected_snapshot != preview["confirmation_token"]:
                raise _workspace_changed()
        if current.get("status") in {"purging", "purge_failed", "purged"}:
            raise HTTPException(409, f"workspace is {current['status']}; retry permanent deletion")
        try:
            deleting = workdir_utils.set_workspace_state(
                server_workdir, workspace_context, "deleting", expected_state=current,
            )
        except workdir_utils.WorkspaceStateConflict as exc:
            raise _workspace_changed() from exc
        try:
            sessions = await _quiesce_workspace_sessions(workspace_context)
            sandbox_cleanup: dict[str, Any] = {"status": "disabled"}
            if sandbox_enabled():
                sandbox_config = load_sandbox_config()
                try:
                    sandbox_cleanup = await get_sandbox_runtime(
                        sandbox_config
                    ).cleanup_workspace(
                        tenant_id=workspace_context.tenant_id,
                        user_id=workspace_context.user_id,
                        workspace_id=workspace_context.workspace_id,
                    )
                except Exception as sandbox_exc:
                    # A configured remote runner is optional unless
                    # require_runner=true.  Missing local credentials or an
                    # unavailable runner must not make an otherwise quiescent
                    # local Workspace impossible to move to the recycle bin.
                    # Permanent purge remains strict and will retry runner data
                    # cleanup before deleting files.
                    if sandbox_config.require_runner or not sandbox_config.runner_url:
                        raise
                    sandbox_cleanup = {
                        "status": "skipped_unavailable",
                        "cleanup_pending": True,
                        "warning": str(sandbox_exc)[:2000],
                    }
            if sessions["warnings"]:
                raise RuntimeError(
                    "; ".join(
                        f"session {session_id}: {error}"
                        for session_id, error in sessions["warnings"].items()
                    )
                )
            state = workdir_utils.set_workspace_state(
                server_workdir, workspace_context, "deleted", expected_state=deleting,
            )
        except workdir_utils.WorkspaceStateConflict as exc:
            raise _workspace_changed() from exc
        except Exception as exc:
            if workdir_utils.workspace_state(server_workdir, workspace_context) != deleting:
                raise _workspace_changed() from exc
            rollback_error = ""
            if sandbox_enabled():
                try:
                    await get_sandbox_runtime().restore_workspace(
                        tenant_id=workspace_context.tenant_id,
                        user_id=workspace_context.user_id,
                        workspace_id=workspace_context.workspace_id,
                    )
                except Exception as restore_exc:
                    rollback_error = str(restore_exc)
            detail = str(exc)
            if rollback_error:
                detail = f"{detail}; sandbox rollback failed: {rollback_error}"
            try:
                workdir_utils.set_workspace_state(
                    server_workdir, workspace_context, "deleting" if rollback_error else "active",
                    last_error=detail, expected_state=deleting,
                )
            except workdir_utils.WorkspaceStateConflict as state_exc:
                raise _workspace_changed() from state_exc
            raise HTTPException(409, f"workspace cleanup failed: {detail}") from exc

    return {
        "status": "deleted",
        "tenant_id": workspace_context.tenant_id,
        "user_id": workspace_context.user_id,
        "workspace_id": workspace_context.workspace_id,
        "files_preserved": True,
        "sessions": sessions,
        "sandbox": sandbox_cleanup,
        "workspace_state": state,
    }


@router.get("/api/workdirs/deleted")
async def list_deleted_workdirs(request: Request):
    workspace_context = _workspace_context_from_request(request)
    states = workdir_utils.list_workspace_states(
        ServerState.get_workdir(),
        tenant_id=workspace_context.tenant_id,
        user_id=workspace_context.user_id,
        statuses={"deleting", "deleted", "purging", "purge_failed", "purged"},
    )
    items: list[dict[str, Any]] = []
    for state in states:
        context = workdir_utils.WorkspaceContext(
            tenant_id=workspace_context.tenant_id,
            user_id=workspace_context.user_id,
            workspace_id=str(state.get("workspace_id") or ""),
        )
        target = workdir_utils.resolve_user_workdir_path(
            ServerState.get_workdir(),
            context.workspace_id,
            tenant_id=context.tenant_id,
            user_id=context.user_id,
        )
        quarantine = workdir_utils.workspace_purge_path(
            ServerState.get_workdir(), context
        )
        files_present = target.exists() or quarantine.exists()
        # Normally a purged record is terminal and should stay out of the
        # recycle bin.  Surface it only when files reappeared or cleanup left
        # residue, otherwise the user has no way to inspect or remove it.
        if str(state.get("status") or "") == "purged" and not files_present:
            continue
        items.append(
            {
                **state,
                "last_error": _cleanup_error_message(state.get("last_error") or ""),
                "files_present": files_present,
                "residual_files": (
                    str(state.get("status") or "") == "purged"
                    and files_present
                ),
                "purge_running": _workspace_owner_key(context)
                in _WORKSPACE_PURGE_TASKS,
            }
        )
    return {
        "tenant_id": workspace_context.tenant_id,
        "user_id": workspace_context.user_id,
        "workdirs": items,
    }


@router.post("/api/workdirs/{workdir_name}/purge", status_code=202)
async def purge_workdir(
    workdir_name: str,
    payload: dict[str, Any],
    request: Request,
):
    workspace_context = _workspace_context_from_request(
        request,
        workspace_id=workdir_name,
        workdir_name=workdir_name,
    )
    if str(payload.get("confirm_workspace_id") or "") != workdir_name:
        raise HTTPException(
            400,
            "confirm_workspace_id must exactly match workspace_id",
        )
    server_workdir = ServerState.get_workdir()
    state = workdir_utils.workspace_state(server_workdir, workspace_context) or {}
    status = str(state.get("status") or "active")
    if "expected_updated_at" in payload and payload["expected_updated_at"] != state.get("updated_at"):
        raise _workspace_changed()
    if status == "active":
        raise HTTPException(409, "soft-delete workspace before permanent deletion")
    if status in {"deleting"}:
        raise HTTPException(409, f"workspace is {status}; retry after it becomes deleted")
    if status == "purged":
        target = workdir_utils.resolve_user_workdir_path(
            server_workdir,
            workspace_context.workspace_id,
            tenant_id=workspace_context.tenant_id,
            user_id=workspace_context.user_id,
        )
        quarantine = workdir_utils.workspace_purge_path(server_workdir, workspace_context)
        if not target.exists() and not quarantine.exists():
            return {
                "status": "purged",
                "workspace_id": workspace_context.workspace_id,
                "workspace_state": state,
            }
    if status not in {"deleted", "purging", "purge_failed", "purged"}:
        raise HTTPException(409, f"workspace cannot be purged from status {status}")

    key = _workspace_owner_key(workspace_context)
    existing = _WORKSPACE_PURGE_TASKS.get(key)
    if existing is not None and not existing.done():
        return {
            "status": "purging",
            "workspace_id": workspace_context.workspace_id,
            "workspace_state": state,
        }
    await require_purge_idle(workspace_context)
    from . import site_history, site_identity
    if site_history.configured():
        actor = site_identity.check_workspace(request)
        if (actor.user.tenant_id, actor.user.user_id) != key[:2]:
            raise _workspace_changed()
    if (workdir_utils.workspace_state(server_workdir, workspace_context) != state
            or key in _WORKSPACE_PURGE_TASKS):
        raise _workspace_changed()
    lock = _WORKSPACE_DELETE_LOCKS.get(key)
    if lock is not None and lock.locked():
        raise _workspace_changed()
    if status != "purging":
        try:
            state = workdir_utils.set_workspace_state(
                server_workdir, workspace_context, "purging", expected_state=state,
            )
        except workdir_utils.WorkspaceStateConflict as exc:
            raise _workspace_changed() from exc
    task = asyncio.create_task(
        _purge_workspace_data(workspace_context, expected_state=state),
        name=(
            "workspace-purge:"
            f"{workspace_context.tenant_id}:"
            f"{workspace_context.user_id}:"
            f"{workspace_context.workspace_id}"
        ),
    )
    _WORKSPACE_PURGE_TASKS[key] = task
    task.add_done_callback(_workspace_purge_done(key))
    return {
        "status": "purging",
        "workspace_id": workspace_context.workspace_id,
        "workspace_state": state,
    }


@router.get("/api/workdirs/{workdir_name}/purge")
async def workspace_purge_status(workdir_name: str, request: Request):
    workspace_context = _workspace_context_from_request(
        request,
        workspace_id=workdir_name,
        workdir_name=workdir_name,
    )
    state = workdir_utils.workspace_state(
        ServerState.get_workdir(), workspace_context
    )
    if state is None:
        raise HTTPException(404, "workspace state not found")
    key = _workspace_owner_key(workspace_context)
    result = dict(_WORKSPACE_PURGE_RESULTS.get(key) or {})
    return {
        "status": str(state.get("status") or ""),
        "workspace_id": workspace_context.workspace_id,
        "running": key in _WORKSPACE_PURGE_TASKS,
        "error": _cleanup_error_message(state.get("last_error") or ""),
        "workspace_state": state,
        "result": result,
    }


@router.post("/api/workdirs/{workdir_name}/restore")
async def restore_workdir(workdir_name: str, request: Request):
    return await restore_from_trash(workdir_name, request)


async def restore_from_trash(workdir_name: str, request: Request, *, expected_state=None):
    workspace_context = _workspace_context_from_request(
        request,
        workspace_id=workdir_name,
        workdir_name=workdir_name,
    )
    server_workdir = ServerState.get_workdir()
    target = workdir_utils.resolve_user_workdir_path(
        server_workdir,
        workdir_name,
        tenant_id=workspace_context.tenant_id,
        user_id=workspace_context.user_id,
    )
    key = _workspace_owner_key(workspace_context)
    pending = _WORKSPACE_PURGE_TASKS.get(key)
    if pending is not None and not pending.done():
        raise HTTPException(409, "workspace permanent deletion is running")
    lock = _WORKSPACE_DELETE_LOCKS.setdefault(key, asyncio.Lock())
    async with lock:
        current_state = workdir_utils.workspace_state(server_workdir, workspace_context) or {}
        current_status = str(current_state.get("status") or "active")
        if expected_state is not None and current_state != expected_state:
            raise _workspace_changed()
        from . import site_history
        if site_history.configured():
            from .. import desktop_scope
            from . import site_identity

            site_identity.check_workspace(request)
            if current_status != "deleted" or target.name != workdir_name:
                raise _workspace_changed()
            try:
                desktop_scope.verify_marker(target, current_state)
            except desktop_scope.Unavailable:
                raise _workspace_changed() from None
        if current_status == "purging":
            raise HTTPException(409, "workspace permanent deletion is running")
        if current_status == "purge_failed":
            raise HTTPException(409, "workspace permanent deletion failed; retry purge")
        if current_status == "purged":
            raise HTTPException(410, "workspace files were permanently deleted")
        if not target.is_dir():
            raise HTTPException(404, "workdir files not found")
        if sandbox_enabled():
            try:
                await get_sandbox_runtime().restore_workspace(
                    tenant_id=workspace_context.tenant_id,
                    user_id=workspace_context.user_id,
                    workspace_id=workspace_context.workspace_id,
                )
            except Exception as exc:
                raise HTTPException(409, f"sandbox restore failed: {exc}") from exc
        try:
            state = workdir_utils.set_workspace_state(
                server_workdir, workspace_context, "active", expected_state=current_state,
            )
        except workdir_utils.WorkspaceStateConflict as exc:
            raise _workspace_changed() from exc
    return {
        "status": "restored",
        "tenant_id": workspace_context.tenant_id,
        "user_id": workspace_context.user_id,
        "workspace_id": workspace_context.workspace_id,
        "workspace_state": state,
    }
