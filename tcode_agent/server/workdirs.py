from __future__ import annotations

import hashlib
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import threading
import time
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator
from ..sqlite_runtime import connect as sqlite_connect, enable_wal

from fastapi import HTTPException

from ..atomic_storage import file_transaction
from ..file_lock import StateLockBusy
from ..workspace_lifecycle import (
    HIDDEN_WORKSPACE_STATUSES as _HIDDEN_WORKSPACE_STATUSES,
    managed_workspace_owner_from_path,
    workspace_mutation_lock as _WORKSPACE_MUTATION_LOCK,
    workspace_state_db_path,
)


DEFAULT_USER_WORKDIRS = ("workspace-1", "workspace-2", "workspace-3")
DEFAULT_TENANT_ID = "admin_tenant"
DEFAULT_USER_ID = "local-user"
DEFAULT_WORKSPACE_ID = "workspace-1"
_WORKSPACE_STATE_LOCK = threading.RLock()
_WORKSPACE_STATUSES = {"active", *_HIDDEN_WORKSPACE_STATUSES}
_SQLITE_TIMEOUT = 30
_WORKSPACE_SCHEMA_VERSION = 2


@dataclass(frozen=True)
class WorkspaceContext:
    tenant_id: str
    user_id: str
    workspace_id: str


class WorkspaceStateConflict(RuntimeError):
    """The workspace changed after a caller checked its lifecycle state."""


def _workspace_state_connection(server_workdir: str) -> sqlite3.Connection:
    path = workspace_state_db_path(server_workdir)
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite_connect(path, timeout=_SQLITE_TIMEOUT)
    try:
        connection.row_factory = sqlite3.Row
        enable_wal(connection, timeout=_SQLITE_TIMEOUT)
        _ensure_workspace_schema(connection)
        return connection
    except BaseException:
        connection.close()
        raise


def _workspace_schema_version(connection: sqlite3.Connection) -> int:
    exists = connection.execute(
        "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'tcode_schema_versions'"
    ).fetchone()
    if not exists:
        return 0
    row = connection.execute(
        "SELECT version FROM tcode_schema_versions WHERE component = 'workspace_lifecycle'"
    ).fetchone()
    return row["version"] if row else 0


def _ensure_workspace_schema(connection: sqlite3.Connection) -> None:
    if _workspace_schema_version(connection) >= _WORKSPACE_SCHEMA_VERSION:
        return
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        if _workspace_schema_version(connection) >= _WORKSPACE_SCHEMA_VERSION:
            return
        _migrate_workspace_states(connection)
        # Project grants and permission settings also store data in this file.
        connection.execute(
            "CREATE TABLE IF NOT EXISTS tcode_schema_versions (component TEXT PRIMARY KEY, version INTEGER NOT NULL)"
        )
        connection.execute(
            """
            INSERT INTO tcode_schema_versions (component, version) VALUES ('workspace_lifecycle', ?)
            ON CONFLICT (component) DO UPDATE SET version = excluded.version
            """,
            (_WORKSPACE_SCHEMA_VERSION,),
        )


def _migrate_workspace_states(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS workspace_states (
            tenant_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            workspace_id TEXT NOT NULL,
            status TEXT NOT NULL,
            generation INTEGER NOT NULL DEFAULT 1,
            purge_stage TEXT NOT NULL DEFAULT '',
            display_name TEXT NOT NULL DEFAULT '',
            last_error TEXT NOT NULL DEFAULT '',
            delete_started_at REAL NOT NULL DEFAULT 0,
            deleted_at REAL NOT NULL DEFAULT 0,
            purge_started_at REAL NOT NULL DEFAULT 0,
            purged_at REAL NOT NULL DEFAULT 0,
            updated_at REAL NOT NULL,
            PRIMARY KEY (tenant_id, user_id, workspace_id)
        )
        """
    )
    migrations = {
        "purge_started_at": "REAL NOT NULL DEFAULT 0",
        "purged_at": "REAL NOT NULL DEFAULT 0",
        "generation": "INTEGER NOT NULL DEFAULT 1",
        "purge_stage": "TEXT NOT NULL DEFAULT ''",
        "display_name": "TEXT NOT NULL DEFAULT ''",
        "list_alias": "TEXT NOT NULL DEFAULT ''",
        "list_pinned": "INTEGER NOT NULL DEFAULT 0",
        "list_rank": "INTEGER NOT NULL DEFAULT -1",
    }
    columns = {row["name"] for row in connection.execute("PRAGMA table_info(workspace_states)")}
    for name, definition in migrations.items():
        if name not in columns:
            connection.execute(f"ALTER TABLE workspace_states ADD COLUMN {name} {definition}")


def _read_workspace_state(
    connection: sqlite3.Connection,
    context: WorkspaceContext,
) -> dict[str, Any] | None:
    row = connection.execute(
        """
        SELECT tenant_id, user_id, workspace_id, display_name, status, generation, list_alias, list_pinned, list_rank,
               purge_stage, last_error,
               delete_started_at, deleted_at, purge_started_at,
               purged_at, updated_at
        FROM workspace_states
        WHERE tenant_id = ? AND user_id = ? AND workspace_id = ?
        """,
        (context.tenant_id, context.user_id, context.workspace_id),
    ).fetchone()
    return dict(row) if row is not None else None


@contextmanager
def keep_workspace_wal_open(server_workdir: str) -> Iterator[None]:
    """Keep SQLite's WAL index mapped while the station serves reads.

    Even mode=ro can reinitialize -shm after the last reader disconnects.
    No transaction or permission result survives here. Requests still open
    their own connections and check the current generation.
    """
    path = workspace_state_db_path(server_workdir)
    with ExitStack() as handles:
        if path.is_file():
            try:
                db = handles.enter_context(closing(sqlite_connect(path.as_uri() + "?mode=ro", uri=True, timeout=0)))
                db.row_factory = sqlite3.Row
                if (db.execute("PRAGMA journal_mode").fetchone()[0] != "wal"
                        or _workspace_schema_version(db) < _WORKSPACE_SCHEMA_VERSION):
                    handles.close()
            except sqlite3.OperationalError:
                # A concurrent writer may be initializing the DB. Use the normal readers.
                handles.close()
        yield


@contextmanager
def _workspace_state_reader(server_workdir: str) -> Iterator[sqlite3.Connection]:
    from .server_discovery import configured

    with _WORKSPACE_STATE_LOCK:
        if configured():
            # Last-close cleanup on a writable connection repeatedly unlinks and
            # recreates WAL sidecars during station polling. Read the live WAL
            # (never immutable) and leave creation/migration to the normal writer.
            path = workspace_state_db_path(server_workdir)
            if path.is_file():
                with closing(sqlite_connect(path.as_uri() + "?mode=ro", uri=True, timeout=_SQLITE_TIMEOUT)) as db:
                    db.row_factory = sqlite3.Row
                    if _workspace_schema_version(db) >= _WORKSPACE_SCHEMA_VERSION:
                        yield db
                        return
        with closing(_workspace_state_connection(server_workdir)) as db:
            yield db


def workspace_state(server_workdir: str, context: WorkspaceContext) -> dict[str, Any] | None:
    with _workspace_state_reader(server_workdir) as connection:
        return _read_workspace_state(connection, context)


def set_workspace_state(
    server_workdir: str,
    context: WorkspaceContext,
    status: str,
    *,
    last_error: str = "",
    purge_stage: str | None = None,
    display_name: str | None = None,
    expected_state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    normalized = str(status or "").strip().lower()
    if normalized not in _WORKSPACE_STATUSES:
        raise ValueError("invalid workspace status")
    with (
        _WORKSPACE_STATE_LOCK,
        closing(_workspace_state_connection(server_workdir)) as connection,
        connection,
    ):
        connection.execute("BEGIN IMMEDIATE")
        existing = _read_workspace_state(connection, context) or {}
        if expected_state is not None and existing != expected_state:
            raise WorkspaceStateConflict("workspace state changed")

        now = time.time()
        previous_status = str(existing.get("status") or "").strip().lower()
        starting_purge = normalized == "purging" and previous_status not in {"purging", "purge_failed", "purged"}
        generation = max(1, int(existing.get("generation") or 1)) + int(starting_purge)
        next_purge_stage = str(existing.get("purge_stage") or "").strip()
        if purge_stage is not None:
            next_purge_stage = str(purge_stage or "").strip()
        elif normalized == "active":
            next_purge_stage = ""

        delete_started_at = float(existing.get("delete_started_at") or 0)
        deleted_at = float(existing.get("deleted_at") or 0)
        purge_started_at = float(existing.get("purge_started_at") or 0)
        purged_at = float(existing.get("purged_at") or 0)
        if normalized == "active":
            deleted_at = purge_started_at = purged_at = 0.0
        elif normalized == "deleting":
            delete_started_at = now
        elif normalized == "deleted":
            deleted_at = now
        elif starting_purge:
            purge_started_at = now
        elif normalized == "purged":
            purged_at = now
        if display_name is None:
            display_name = existing.get("display_name", "")

        connection.execute(
            """
            INSERT INTO workspace_states (
                tenant_id, user_id, workspace_id, status, generation,
                purge_stage, last_error,
                delete_started_at, deleted_at, purge_started_at,
                purged_at, updated_at, display_name
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(tenant_id, user_id, workspace_id) DO UPDATE SET
                status = excluded.status,
                generation = excluded.generation,
                purge_stage = excluded.purge_stage,
                last_error = excluded.last_error,
                delete_started_at = excluded.delete_started_at,
                deleted_at = excluded.deleted_at,
                purge_started_at = excluded.purge_started_at,
                purged_at = excluded.purged_at,
                updated_at = excluded.updated_at,
                display_name = excluded.display_name,
                list_alias = CASE WHEN generation = excluded.generation THEN list_alias ELSE '' END,
                list_pinned = CASE WHEN generation = excluded.generation THEN list_pinned ELSE 0 END,
                list_rank = CASE WHEN generation = excluded.generation THEN list_rank ELSE -1 END
            """,
            (
                context.tenant_id,
                context.user_id,
                context.workspace_id,
                normalized,
                generation,
                next_purge_stage,
                str(last_error or "")[:4000],
                delete_started_at,
                deleted_at,
                purge_started_at,
                purged_at,
                now,
                display_name,
            ),
        )
        return _read_workspace_state(connection, context) or {}


def folder_view(state: dict[str, Any]) -> dict[str, Any]:
    return {"alias": state.get("list_alias", ""), "pinned": bool(state.get("list_pinned")),
            "rank": state.get("list_rank", -1)}


def organize_folders(server_workdir, user, projects, operation, label):
    """Update just the selected preference. Never rename directories or rebind sessions."""
    with _WORKSPACE_STATE_LOCK, closing(_workspace_state_connection(server_workdir)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        for rank, project in enumerate(projects):
            target = (user.tenant_id, user.user_id, project.workspace_id, project.generation)
            where = " WHERE tenant_id=? AND user_id=? AND workspace_id=? AND generation=? AND status='active'"
            if operation == "rename":
                # Invalidate a destructive confirmation made against an older name.
                row = db.execute("UPDATE workspace_states SET list_alias=?, updated_at=?" + where,
                                 (label, time.time(), *target))
            elif operation in ("pin", "unpin"):
                row = db.execute("UPDATE workspace_states SET list_pinned=?" + where, (int(operation == "pin"), *target))
            elif operation == "order":
                row = db.execute("UPDATE workspace_states SET list_rank=?" + where, (rank, *target))
            else:
                raise ValueError("unknown folder operation")
            if row.rowcount != 1:
                raise WorkspaceStateConflict("workspace state changed")


def list_workspace_states(
    server_workdir: str,
    *,
    tenant_id: str,
    user_id: str,
    statuses: set[str] | None = None,
) -> list[dict[str, Any]]:
    safe_tenant_id = sanitize_owner_id(tenant_id, default_tenant_id())
    safe_user_id = sanitize_owner_id(user_id, default_user_id())
    normalized_statuses = {
        str(status or "").strip().lower()
        for status in (statuses or set())
        if str(status or "").strip().lower() in _WORKSPACE_STATUSES
    }
    clauses = ["tenant_id = ?", "user_id = ?"]
    params: list[Any] = [safe_tenant_id, safe_user_id]
    if normalized_statuses:
        placeholders = ",".join("?" for _ in normalized_statuses)
        clauses.append(f"status IN ({placeholders})")
        params.extend(sorted(normalized_statuses))
    with _workspace_state_reader(server_workdir) as connection:
        rows = connection.execute(
            f"""
            SELECT tenant_id, user_id, workspace_id, display_name, status, generation, list_alias, list_pinned, list_rank,
                   purge_stage, last_error,
                   delete_started_at, deleted_at, purge_started_at,
                   purged_at, updated_at
            FROM workspace_states
            WHERE {' AND '.join(clauses)}
            ORDER BY updated_at DESC
            """,
            tuple(params),
        ).fetchall()
    return [dict(row) for row in rows]


def list_all_workspace_states(
    server_workdir: str,
    *,
    statuses: set[str] | None = None,
) -> list[dict[str, Any]]:
    """List persisted workspace lifecycle rows across every owner.

    This is intentionally an internal recovery primitive. User-facing callers
    must keep using :func:`list_workspace_states` so tenant isolation remains
    enforced at the API boundary.
    """

    normalized_statuses = {
        str(status or "").strip().lower()
        for status in (statuses or set())
        if str(status or "").strip().lower() in _WORKSPACE_STATUSES
    }
    params: list[Any] = []
    where = ""
    if normalized_statuses:
        placeholders = ",".join("?" for _ in normalized_statuses)
        where = f"WHERE status IN ({placeholders})"
        params.extend(sorted(normalized_statuses))
    with _WORKSPACE_STATE_LOCK, closing(
        _workspace_state_connection(server_workdir)
    ) as connection:
        rows = connection.execute(
            f"""
            SELECT tenant_id, user_id, workspace_id, display_name, status, generation, list_alias, list_pinned, list_rank,
                   purge_stage, last_error, delete_started_at, deleted_at,
                   purge_started_at, purged_at, updated_at
            FROM workspace_states
            {where}
            ORDER BY updated_at ASC
            """,
            tuple(params),
        ).fetchall()
    return [dict(row) for row in rows]


def workspace_generation(server_workdir: str, context: WorkspaceContext) -> int:
    state = workspace_state(server_workdir, context) or {}
    return max(1, int(state.get("generation") or 1))


def workspace_is_hidden(server_workdir: str, context: WorkspaceContext) -> bool:
    return workspace_state_is_hidden(workspace_state(server_workdir, context))


def workspace_state_is_hidden(state: dict[str, Any] | None) -> bool:
    return str((state or {}).get("status") or "active") in _HIDDEN_WORKSPACE_STATUSES


def assert_workspace_active(server_workdir: str, context: WorkspaceContext) -> None:
    assert_workspace_state_active(workspace_state(server_workdir, context))


def assert_workspace_state_active(state: dict[str, Any] | None) -> None:
    if state and workspace_state_is_hidden(state):
        raise HTTPException(410, f"workspace is {state['status']}")


def sanitize_owner_id(raw_value: Any, default: str) -> str:
    text = re.sub(r"[^A-Za-z0-9._@-]+", "-", str(raw_value or "").strip())
    text = text.strip(".-_@")
    if not text:
        text = default
    return text[:128]


def default_tenant_id() -> str:
    return sanitize_owner_id(
        os.environ.get("TCODE_DEFAULT_TENANT_ID"),
        DEFAULT_TENANT_ID,
    )


def default_user_id() -> str:
    return sanitize_owner_id(
        os.environ.get("TCODE_DEFAULT_USER_ID"),
        DEFAULT_USER_ID,
    )


def default_workspace_id() -> str:
    return sanitize_workdir_name(
        os.environ.get("TCODE_DEFAULT_WORKSPACE_ID") or DEFAULT_WORKSPACE_ID
    ) or DEFAULT_WORKSPACE_ID


def _lookup(mapping: Any, *names: str) -> str:
    if mapping is None:
        return ""
    for name in names:
        try:
            value = mapping.get(name)
        except Exception:
            value = None
        if value not in (None, ""):
            return str(value)
    return ""


def resolve_workspace_context(
    *,
    headers: Any = None,
    query_params: Any = None,
    tenant_id: str = "",
    user_id: str = "",
    workspace_id: str = "",
    workdir_name: str = "",
) -> WorkspaceContext:
    tenant = (
        tenant_id
        or _lookup(headers, "x-tcode-tenant-id", "x-tenant-id")
        or _lookup(query_params, "tenant_id")
        or default_tenant_id()
    )
    user = (
        user_id
        or _lookup(headers, "x-tcode-user-id", "x-user-id")
        or _lookup(query_params, "user_id")
        or default_user_id()
    )
    workspace = (
        workspace_id
        or _lookup(headers, "x-tcode-workspace-id", "x-workspace-id")
        or _lookup(query_params, "workspace_id")
        or workdir_name
        or _lookup(query_params, "workdir_name")
        or default_workspace_id()
    )
    return WorkspaceContext(
        tenant_id=sanitize_owner_id(tenant, default_tenant_id()),
        user_id=sanitize_owner_id(user, default_user_id()),
        workspace_id=sanitize_workdir_name(workspace) or default_workspace_id(),
    )


def workspace_storage_root(server_workdir: str) -> Path:
    """Return the directory that directly contains tenant directories."""

    configured = str(os.environ.get("TCODE_USER_WORKDIRS_ROOT", "") or "").strip()
    if configured:
        root = Path(configured)
        if not root.is_absolute():
            root = Path(server_workdir) / root
    else:
        root = Path(server_workdir) / "workdirs"
    return root.resolve()


def managed_workspace_paths(server_workdir: str, *, after: str = ""):
    """Sorted live layout, resumable after a tenant/user/workspace key.

    Only walk the three configured levels. An alias is never a second owner.
    The caller still has to check its store and the workspace lifecycle.
    """
    root = workspace_storage_root(server_workdir)

    def directories(path):
        if path.is_dir() and not path.is_symlink():
            for child in sorted(path.iterdir()):
                if not child.is_symlink() and child.is_dir() and not child.name.startswith("."):
                    yield child

    cursor = tuple(after.split("/")) if after else ()
    for tenant in directories(root):
        for user in directories(tenant):
            for path in directories(user):
                key = path.relative_to(root).parts
                if cursor and key <= cursor:
                    continue
                if (sanitize_owner_id(key[0], "") == key[0]
                        and sanitize_owner_id(key[1], "") == key[1]
                        and sanitize_workdir_name(key[2]) == key[2]):
                    yield path


def workspace_context_from_managed_path(
    server_workdir: str,
    path_text: Any,
) -> WorkspaceContext | None:
    """Return the actual workspace encoded by a managed filesystem path."""

    owner = managed_workspace_owner_from_path(
        path_text,
        server_workdir=server_workdir,
    )
    if owner is None:
        return None
    tenant_id, user_id, workspace_id = owner
    safe_workspace_id = sanitize_workdir_name(workspace_id)
    if not safe_workspace_id:
        return None
    return WorkspaceContext(
        tenant_id=sanitize_owner_id(tenant_id, default_tenant_id()),
        user_id=sanitize_owner_id(user_id, default_user_id()),
        workspace_id=safe_workspace_id,
    )


def workspace_purge_path(server_workdir: str, context: WorkspaceContext) -> Path:
    """Return the deterministic quarantine path used by permanent deletion."""

    root = workspace_storage_root(server_workdir) / ".tcode-purge"
    if root.is_symlink():
        raise ValueError("workspace purge root must not be a symlink")
    safe_tenant = sanitize_owner_id(context.tenant_id, default_tenant_id())
    safe_user = sanitize_owner_id(context.user_id, default_user_id())
    safe_workspace = sanitize_workdir_name(context.workspace_id)
    if not safe_workspace:
        raise ValueError("invalid workspace id")
    quarantine = root / safe_tenant / safe_user / safe_workspace
    if quarantine.resolve(strict=False) != quarantine:
        raise ValueError("workspace purge path must not follow symlinks")
    try:
        quarantine.relative_to(root.resolve(strict=False))
    except ValueError as exc:
        raise ValueError("workspace purge path escapes quarantine root") from exc
    return quarantine


def tenant_workdirs_root(server_workdir: str, *, tenant_id: str = "") -> Path:
    safe_tenant_id = sanitize_owner_id(tenant_id, default_tenant_id())
    target = workspace_storage_root(server_workdir) / safe_tenant_id
    from .server_discovery import configured
    if configured() and (tenant_id != safe_tenant_id or target != target.resolve()):
        raise HTTPException(403, "无效的空间目录")
    return target.resolve()


def user_workdirs_root(
    server_workdir: str,
    *,
    tenant_id: str = "",
    user_id: str = "",
) -> Path:
    safe_user_id = sanitize_owner_id(user_id, default_user_id())
    target = tenant_workdirs_root(server_workdir, tenant_id=tenant_id) / safe_user_id
    from .server_discovery import configured
    if configured() and (user_id != safe_user_id or target != target.resolve()):
        raise HTTPException(403, "无效的个人目录")
    return target.resolve()


def delete_tenant_workspace_states(server_workdir: str, tenant_id: str) -> None:
    safe_tenant_id = sanitize_owner_id(tenant_id, default_tenant_id())
    with _WORKSPACE_MUTATION_LOCK, _WORKSPACE_STATE_LOCK, closing(
        _workspace_state_connection(server_workdir)
    ) as connection:
        # Grants share this database, but ordinary Web and older installations
        # may never have created these tables. Do not initialize them at deletion.
        for table in ("desktop_roots", "desktop_root_sets", "desktop_projects"):
            if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                connection.execute(f"DELETE FROM {table} WHERE tenant=?", (safe_tenant_id,))
        connection.execute(
            "DELETE FROM workspace_states WHERE tenant_id = ?",
            (safe_tenant_id,),
        )
        connection.commit()


def workdir_template_root(server_workdir: str) -> Path:
    configured = str(os.environ.get("TCODE_WORKDIR_TEMPLATE_DIR", "") or "").strip()
    if configured:
        root = Path(configured)
        if not root.is_absolute():
            root = Path(server_workdir) / root
    else:
        root = Path(server_workdir) / "config" / "workdir_template"
    return root.resolve()


def sanitize_workdir_name(raw_name: str) -> str:
    text = re.sub(r"[^A-Za-z0-9._-]+", "-", str(raw_name or "").strip())
    text = text.strip(".-_")
    return text[:64]


def resolve_user_workdir_path(
    server_workdir: str,
    workdir_name: str,
    *,
    tenant_id: str = "",
    user_id: str = "",
) -> Path:
    root = user_workdirs_root(
        server_workdir,
        tenant_id=tenant_id,
        user_id=user_id,
    )
    safe_name = sanitize_workdir_name(workdir_name)
    if not safe_name:
        raise HTTPException(400, "invalid workdir name")
    target = (root / safe_name).resolve()
    from .. import desktop_scope
    if desktop_scope.managed() and target != root / safe_name:
        raise HTTPException(403, "无效的工作目录")
    try:
        target.relative_to(root)
    except Exception:
        raise HTTPException(403, "workdir escapes allowed root")
    return target


def verified_site_path(tenant, user, workspace):
    from ..maintenance.runtime import current
    root = str(current().root)
    ctx = WorkspaceContext(tenant, user, workspace)
    state = workspace_state(root, ctx)
    path = resolve_user_workdir_path(root, workspace, tenant_id=tenant, user_id=user)
    _verify_project_directory(path, state)
    return path


def _verify_project_directory(path, state):
    from .. import desktop_scope
    if (not state or state["status"] != "active" or state["workspace_id"] != path.name
            or path.is_symlink() or not path.is_dir()):
        raise HTTPException(403, "工作区不可用")
    try:
        desktop_scope.verify_marker(path, state)
    except desktop_scope.Unavailable as exc:
        raise HTTPException(403, "工作区不可用") from exc


def assert_selectable_workspace(server_workdir: str, context: WorkspaceContext) -> None:
    """A worker's default scope may have storage without being a chat project."""
    from .. import desktop_scope
    state = workspace_state(server_workdir, context)
    assert_workspace_state_active(state)
    if desktop_scope.managed():
        path = resolve_user_workdir_path(
            server_workdir, context.workspace_id, tenant_id=context.tenant_id, user_id=context.user_id,
        )
        _verify_project_directory(path, state)


def workdir_name_from_path(
    server_workdir: str,
    path_text: str,
    *,
    tenant_id: str = "",
    user_id: str = "",
) -> str:
    root = user_workdirs_root(
        server_workdir,
        tenant_id=tenant_id,
        user_id=user_id,
    )
    path = Path(str(path_text or "").strip())
    try:
        rel = path.resolve().relative_to(root)
    except Exception:
        return ""
    parts = rel.parts
    return parts[0] if parts else ""


def copy_template_to_workdir(server_workdir: str, target: Path) -> str:
    template = workdir_template_root(server_workdir)
    warning = ""
    if template.is_dir():
        try:
            for entry in template.iterdir():
                dst = target / entry.name
                if entry.is_dir():
                    shutil.copytree(entry, dst, dirs_exist_ok=True)
                else:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(entry, dst)
        except Exception as exc:
            warning = f"template copy failed: {exc}; created empty workspace"
    elif template.exists():
        warning = "template path is not a directory; created empty workspace"
    return warning


def list_user_workdir_entries(
    server_workdir: str,
    *,
    tenant_id: str,
    user_id: str,
    include_hidden: bool = False,
) -> list[tuple[Path, dict[str, Any]]]:
    """List visible directories first, followed by other registered paths for recovery."""

    root = user_workdirs_root(server_workdir, tenant_id=tenant_id, user_id=user_id)
    if not include_hidden:
        root.mkdir(parents=True, exist_ok=True)
    try:
        directories = sorted(
            (entry for entry in root.iterdir() if entry.is_dir()), key=lambda path: path.name.lower(),
        )
    except OSError:
        if not include_hidden:
            raise
        directories = []
    if not directories and not include_hidden:
        return []

    states = list_workspace_states(server_workdir, tenant_id=tenant_id, user_id=user_id)
    states_by_name = {row["workspace_id"]: row for row in states}
    entries = []
    for directory in directories:
        state = states_by_name.get(directory.name, {})
        if state.get("status") not in _HIDDEN_WORKSPACE_STATUSES:
            entries.append((directory, state))

    if include_hidden:
        visible = {directory.name for directory, _ in entries}
        for state in states:
            name = str(state["workspace_id"] or "").strip()
            if not name or name in visible:
                continue
            try:
                directory = resolve_user_workdir_path(
                    server_workdir, name, tenant_id=tenant_id, user_id=user_id,
                )
            except (HTTPException, OSError, RuntimeError, ValueError):
                continue
            # A configured Tracker database can outlive its workspace directory.
            entries.append((directory, state))
    return entries


def list_user_workdirs(
    server_workdir: str,
    *,
    tenant_id: str = "",
    user_id: str = "",
) -> list[dict[str, Any]]:
    safe_tenant_id = sanitize_owner_id(tenant_id, default_tenant_id())
    safe_user_id = sanitize_owner_id(user_id, default_user_id())
    rows: list[dict[str, Any]] = []
    entries = list_user_workdir_entries(server_workdir, tenant_id=safe_tenant_id, user_id=safe_user_id)
    from .. import desktop_scope
    managed = desktop_scope.managed()
    for entry, state in entries:
        if managed:
            try:
                _verify_project_directory(entry, state)
            except (HTTPException, OSError):
                continue
        try:
            stat = entry.stat()
            created_at, updated_at = float(stat.st_ctime), float(stat.st_mtime)
        except OSError:
            created_at = updated_at = 0.0
        rows.append({
            "name": entry.name,
            "workspace_id": entry.name,
            "display_name": state.get("display_name") or entry.name,
            **({"generation": state["generation"], "folder": folder_view(state)} if state.get("generation") else {}),
            "tenant_id": safe_tenant_id,
            "owner_user_id": safe_user_id,
            "path": entry.as_posix(),
            "created_at": created_at,
            "updated_at": updated_at,
        })
    return rows


@contextmanager
def locked_workspace_creation_path(server_workdir: str, context: WorkspaceContext) -> Iterator[Path]:
    """Serialize Web and desktop publication of the same managed directory."""
    safe_name = sanitize_workdir_name(context.workspace_id)
    if not safe_name:
        raise HTTPException(400, "invalid workdir name")
    root = user_workdirs_root(server_workdir, tenant_id=context.tenant_id, user_id=context.user_id)
    target = root / safe_name
    database = workspace_state_db_path(server_workdir)
    # Fold case for filesystems where spellings like Project and project share a directory.
    lock_key = hashlib.sha256(os.fsencode(str(target).casefold())).hexdigest()
    lock = database.with_name(f"{database.name}.creation-locks") / lock_key
    try:
        with _WORKSPACE_MUTATION_LOCK, file_transaction(lock):
            if target.is_symlink():
                raise HTTPException(403, "workdir is a symbolic link")
            yield target
    except StateLockBusy as exc:
        raise HTTPException(409, "workdir creation is already in progress") from exc


def workspace_directory_matches(path: Path, identity: os.stat_result) -> bool:
    try:
        current = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISDIR(current.st_mode) and os.path.samestat(current, identity)


def create_user_workdir(
    server_workdir: str,
    name: str,
    *,
    tenant_id: str = "",
    user_id: str = "",
) -> dict[str, Any]:
    safe_name = sanitize_workdir_name(name)
    label = name.strip()
    if not label.isascii():
        if len(label) > 100 or any(not (c.isalnum() or c in " ._-（）()") for c in label):
            raise HTTPException(400, "工作区名称最多 100 字，可使用中文、字母、数字、空格、括号、点、下划线或短横线")
        safe_name = "ws-" + hashlib.sha256(label.encode()).hexdigest()[:24]
    if not safe_name:
        raise HTTPException(400, "workdir name is required")
    context = WorkspaceContext(
        tenant_id=sanitize_owner_id(tenant_id, default_tenant_id()),
        user_id=sanitize_owner_id(user_id, default_user_id()),
        workspace_id=safe_name,
    )
    with locked_workspace_creation_path(server_workdir, context) as target:
        state = workspace_state(server_workdir, context) or {}
        status = str(state.get("status") or "active")
        recovery_target: Path | None = None
        if status in _HIDDEN_WORKSPACE_STATUSES and status != "purged":
            if target.exists():
                raise HTTPException(
                    409,
                    "workdir is soft-deleted; restore it before reuse",
                )
            raise HTTPException(
                409,
                f"workdir cleanup is incomplete ({status}); retry purge or restore it",
            )
        if target.exists() and status != "purged":
            raise HTTPException(409, "workdir already exists")

        if target.exists() and status == "purged":
            storage_root = workspace_storage_root(server_workdir)
            recovery_root = (storage_root / ".tcode-recreate" / context.tenant_id / context.user_id).resolve()
            if not recovery_root.is_relative_to(storage_root):
                raise HTTPException(500, "invalid workspace recovery path")
            recovery_root.mkdir(parents=True, exist_ok=True)
            recovery_directory = Path(tempfile.mkdtemp(prefix=f"{safe_name}-", dir=recovery_root))
            recovery_target = recovery_directory / "workspace"
            try:
                target.rename(recovery_target)
            except OSError:
                recovery_directory.rmdir()
                raise

        identity = None
        try:
            try:
                target.mkdir(parents=True, exist_ok=False)
            except FileExistsError as exc:
                raise HTTPException(409, "workdir already exists") from exc
            identity = target.lstat()
            from .server_discovery import configured
            if configured():
                for directory in (target.parent, target):
                    directory.chmod(0o700)
                (target / "tmp").mkdir(mode=0o700, exist_ok=True)
            warning = copy_template_to_workdir(server_workdir, target)
            metadata = target.lstat()
            if not stat.S_ISDIR(metadata.st_mode) or not os.path.samestat(metadata, identity):
                raise HTTPException(409, "workdir changed during creation")
            from .. import desktop_scope
            desktop_scope.initialize(target, context, int(state.get("generation") or 1))
            set_workspace_state(
                server_workdir, context, "active", display_name=label if not label.isascii() else "", expected_state=state,
            )
        except Exception as exc:
            if identity is not None and workspace_directory_matches(target, identity):
                shutil.rmtree(target)
            if isinstance(exc, WorkspaceStateConflict):
                raise HTTPException(409, "workspace state changed; retry the request") from exc
            if recovery_target is not None and not os.path.lexists(target):
                recovery_target.rename(target)
                recovery_target.parent.rmdir()
            raise
        if recovery_target is not None:
            try:
                shutil.rmtree(recovery_target.parent)
            except OSError as exc:
                cleanup_warning = f"purged workspace residual cleanup failed: {exc}"
                warning = f"{warning}; {cleanup_warning}" if warning else cleanup_warning
    return {
        "name": target.name,
        "display_name": label if not label.isascii() else target.name,
        "workspace_id": target.name,
        "tenant_id": context.tenant_id,
        "owner_user_id": context.user_id,
        "path": target.as_posix(),
        "created_at": float(metadata.st_ctime),
        "updated_at": float(metadata.st_mtime),
        "warning": warning,
    }


def resolve_workdir_from_name_or_path(
    server_workdir: str,
    *,
    workdir_name: str = "",
    workdir_path: str = "",
    tenant_id: str = "",
    user_id: str = "",
) -> str:
    safe_tenant_id = sanitize_owner_id(tenant_id, default_tenant_id())
    safe_user_id = sanitize_owner_id(user_id, default_user_id())
    name_text = str(workdir_name or "").strip()
    path_text = str(workdir_path or "").strip()

    if name_text:
        target = resolve_user_workdir_path(
            server_workdir,
            name_text,
            tenant_id=safe_tenant_id,
            user_id=safe_user_id,
        )
        if not target.is_dir():
            raise HTTPException(404, "workdir not found")
        assert_selectable_workspace(
            server_workdir,
            resolve_workspace_context(
                tenant_id=safe_tenant_id,
                user_id=safe_user_id,
                workspace_id=target.name,
            ),
        )
        return target.as_posix()

    if path_text:
        resolved = Path(path_text).expanduser().resolve()
        root = user_workdirs_root(
            server_workdir,
            tenant_id=safe_tenant_id,
            user_id=safe_user_id,
        )
        try:
            resolved.relative_to(root)
        except Exception:
            raise HTTPException(403, "workdir is outside user root")
        if not resolved.is_dir():
            raise HTTPException(404, "workdir not found")
        assert_selectable_workspace(
            server_workdir,
            resolve_workspace_context(
                tenant_id=safe_tenant_id,
                user_id=safe_user_id,
                workspace_id=workdir_name_from_path(
                    server_workdir,
                    resolved.as_posix(),
                    tenant_id=safe_tenant_id,
                    user_id=safe_user_id,
                ),
            ),
        )
        return resolved.as_posix()

    raise HTTPException(400, "workdir_name is required")


def same_resolved_path(left: str, right: str) -> bool:
    left_text = str(left or "").strip()
    right_text = str(right or "").strip()
    if not left_text or not right_text:
        return False
    try:
        return (
            Path(left_text).expanduser().resolve()
            == Path(right_text).expanduser().resolve()
        )
    except Exception:
        return left_text == right_text


def resolve_requested_workdir_for_session(
    server_workdir: str,
    *,
    workdir_name: str = "",
    workdir_path: str = "",
    existing_workdir: str = "",
    tenant_id: str = "",
    user_id: str = "",
) -> str:
    name_text = str(workdir_name or "").strip()
    path_text = str(workdir_path or "").strip()
    if not name_text and not path_text:
        return ""

    existing_text = str(existing_workdir or "").strip()
    if existing_text and path_text and same_resolved_path(existing_text, path_text):
        try:
            existing_path = Path(existing_text).expanduser().resolve()
        except Exception:
            return existing_text
        if existing_path.is_dir():
            assert_selectable_workspace(
                server_workdir,
                resolve_workspace_context(
                    tenant_id=tenant_id,
                    user_id=user_id,
                    workspace_id=workdir_name_from_path(
                        server_workdir,
                        existing_path.as_posix(),
                        tenant_id=tenant_id,
                        user_id=user_id,
                    ),
                ),
            )
            return existing_path.as_posix()
        return existing_text

    return resolve_workdir_from_name_or_path(
        server_workdir,
        workdir_name=name_text,
        workdir_path=path_text,
        tenant_id=tenant_id,
        user_id=user_id,
    )
