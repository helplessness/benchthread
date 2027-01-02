"""Shared Tracker backed by SQLite for async control-plane state."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import sqlite3
import threading
import uuid
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from itertools import chain
from pathlib import Path
from typing import Any, Optional, TypedDict
from ..sqlite_runtime import connect as sqlite_connect, enable_wal

from ..file_lock import StateLockBusy
from ..workspace_lifecycle import assert_managed_workspace_creation_allowed
from . import task_runtime_db
from .job_input import submit_input_from_description
from .symphony_projection import issue_projection_lock, read_issue_projection, write_issue_projection


_LOCK = threading.RLock()
_SCHEMA_VERSION = 5
_BUSY_TIMEOUT = 30

_TASK_TERMINAL_STATUSES = {"completed", "failed", "cancelled", "duplicate"}
_TASK_STATUSES = {
    "queued",
    "review_pending",
    "claimed",
    "running",
    "completed",
    "failed",
    "cancelled",
    "duplicate",
    "retrying",
}
_WORKSPACE_SCOPE_KEYS = ("tenant_id", "user_id", "workspace_id")
_WORKSPACE_OWNER_KEYS = (*_WORKSPACE_SCOPE_KEYS, "workspace_generation")
_AUTO_RESUME_FIELDS = ("auto_resume_status", "auto_resume_result", "auto_resume_token", "auto_resume_updated_at")
_PREVIOUS_ATTEMPT_FIELDS = (*_AUTO_RESUME_FIELDS, "execution_pid", "cancel_actions")
_VISIBLE_ISSUE = "deleted_at = '' AND kind = 'symphony_local_issue'"
_ISSUE_IDENTIFIER = "trim(identifier, char(32, 9, 10, 13))"
_ISSUE_FINGERPRINT = "trim(fingerprint, char(32, 9, 10, 13))"
_ISSUE_COLUMNS = ", ".join(
    f"tracker_tasks.{column}" for column in (
        "task_id", "identifier", "title", "description", "status", "labels_json",
        "created_at", "updated_at", "workspace_json", "result_summary", "error_summary",
        "execution_channel", "claim_owner", "claim_expires_at", "claim_heartbeat_at",
        "job_ref_json", "resume_data_json", "session_id", "parent_session_id", "fingerprint", "metadata_json",
    )
)
_REVIEW_PATCH_COLUMNS = {
    "status": "status", "reviewed_at": "reviewed_at", "reviewer": "reviewer",
    "comments": "comments", "rejection_reason": "rejection_reason",
    "resume_instruction": "resume_instruction", "execution_disposition": "execution_disposition",
    "approved_tool_args_override": "approved_override_json",
    "resume_status": "resume_status", "resume_result": "resume_result_json",
}


class IssueResultObservation(TypedDict):
    task_id: str
    expected_updated_at: str
    state: str
    result_summary: str
    updated_at: str


class TrackerIssueConflict(ValueError):
    """The requested operation no longer matches the current issue state."""


def _indexed_json_text(column: str, path: str) -> str:
    return (
        f"CASE WHEN json_valid({column}) "
        f"THEN trim(json_extract({column}, '{path}'), char(32, 9, 10, 13)) END"
    )


def _json_value(column: str, path: str) -> str:
    return f"CASE WHEN json_valid({column}) THEN json_extract({column}, '{path}') END"


def _json_reference_candidate(column: str, path: str, requested: str) -> str:
    # Let the caller verify legacy non-text references using Python's original conversion.
    return f"""
        CASE WHEN json_valid({column}) THEN CASE json_type({column}, '{path}')
            WHEN 'text' THEN json_extract({column}, '{path}') IN (SELECT value FROM {requested})
            WHEN 'null' THEN 0
            ELSE json_type({column}, '{path}') IS NOT NULL
        END END
    """


_REMOTE_RECEIPT = f"COALESCE(({_json_value('job_ref_json', '$.job_id')}), '') <> ''"
_WATCHER_SYNC_STATE = _json_value("metadata_json", "$.async_watcher.sync_status")
_WATCHER_RUN_LINK = " OR ".join(
    f"({_json_value(column, '$.protein_run.control_workdir')}) IS NOT NULL"
    for column in ("workspace_json", "resume_data_json", "metadata_json")
)
_TERMINAL_STATUS_SQL = ", ".join(f"'{status}'" for status in sorted(_TASK_TERMINAL_STATUSES))
_WATCHER_RECOVERY_CANDIDATE = f"""
    ({_WATCHER_SYNC_STATE}) IS NOT 'discarded'
    AND (status NOT IN ({_TERMINAL_STATUS_SQL})
         OR COALESCE(({_WATCHER_SYNC_STATE}), '') NOT IN ('', 'succeeded')
         OR (({_WATCHER_SYNC_STATE}) IS NOT 'succeeded' AND {_REMOTE_RECEIPT})
         OR {_WATCHER_RUN_LINK})
"""
# These states can need recovery even while a worker still holds its lease.
_REMOTE_RECOVERY_WITHOUT_LEASE_CHECK = f"""
    ({_json_value('workspace_json', '$.cancellation.state')}) = 'pending'
    OR (status = 'queued' AND (
        {_REMOTE_RECEIPT}
        OR COALESCE(({_json_value('workspace_json', '$.job_id')}), '') <> ''
        OR COALESCE(({_json_value('workspace_json', '$.local_submission')}), '') <> ''
    ))
    OR (status IN ('completed', 'failed') AND {_REMOTE_RECEIPT}
        AND ({_json_value('workspace_json', '$.transfer_state')}) IS NOT 'ready')
"""
_REMOTE_RECOVERY_CANDIDATE = f"""
    ({_REMOTE_RECOVERY_WITHOUT_LEASE_CHECK})
    OR status IN ('claimed', 'running', 'retrying')
"""


_ISSUE_JOB_ID = "COALESCE(" + ", ".join(
    f"NULLIF({_indexed_json_text(column, path)}, '')"
    for column, path in (
        ("workspace_json", "$.job_id"),
        ("job_ref_json", "$.job_id"),
        ("submit_input_json", "$.workspace.job_id"),
    )
) + ", '')"


def _task_lookup_key(column: str, path: str, prefix: str) -> str:
    value = f"json_extract({column}, '{path}')"
    # Match the whitespace stripped by Python's str.strip().
    whitespace = (
        "char(9, 10, 11, 12, 13, 28, 29, 30, 31, 32, 133, 160, 5760, "
        "8192, 8193, 8194, 8195, 8196, 8197, 8198, 8199, 8200, 8201, 8202, 8232, 8233, 8239, 8287, 12288)"
    )
    return f"""
        CASE WHEN json_valid({column}) THEN CASE json_type({column}, '{path}')
            WHEN 'text' THEN '{prefix}:' || NULLIF(trim({value}, {whitespace}), '')
            WHEN 'integer' THEN CASE WHEN typeof({value}) = 'integer'
                THEN '{prefix}:' || CAST(NULLIF({value}, 0) AS TEXT) ELSE 'legacy' END
            WHEN 'true' THEN '{prefix}:True'
            WHEN 'false' THEN NULL
            WHEN 'null' THEN NULL
            ELSE CASE WHEN {value} IS NOT NULL THEN 'legacy' END
        END END
    """


_TASK_JOB_INDEXES = (
    ("idx_tracker_task_workspace_job", _task_lookup_key("workspace_json", "$.job_id", "job")),
    ("idx_tracker_task_receipt_job", _task_lookup_key("job_ref_json", "$.job_id", "job")),
)
_TASK_PLAN_KEY = f"""
    CASE WHEN (
        CASE WHEN json_valid(metadata_json) THEN
            CASE WHEN json_type(metadata_json, '$.orchestration') = 'object'
                 THEN json(json_extract(metadata_json, '$.orchestration')) <> '{{}}' END
        END
    ) THEN ({_task_lookup_key('metadata_json', '$.orchestration.plan_id', 'plan')})
    ELSE ({_task_lookup_key('workspace_json', '$.orchestration.plan_id', 'plan')})
    END
"""
_ISSUE_WORKDIR = (
    "CASE WHEN json_type(CASE WHEN json_valid(workspace_json) THEN workspace_json END, "
    f"'$.workdir') IS NOT NULL THEN COALESCE({_indexed_json_text('workspace_json', '$.workdir')}, '') "
    f"ELSE COALESCE({_indexed_json_text('submit_input_json', '$.workdir')}, '') END"
)


def task_lease_expired(value: str | None, now: float) -> bool:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp() <= now
    except (ValueError, TypeError):
        return True


def remote_task_needs_recovery(task: dict[str, Any], now: float) -> bool:
    workspace = task.get("workspace") or {}
    from ..artifact_delivery import site_managed
    if site_managed(workspace):
        # A pending cancellation belongs to the submitter, not a same-id
        # direct job. This reader can only restore a missing manifest.
        return bool(workspace.get("site_delivery") and workspace.get("transfer_state") != "catalog"
                    and (workspace.get("cancellation") or {}).get("state") != "pending")
    if (workspace.get("cancellation") or {}).get("state") == "pending":
        return True
    job_id = (task.get("job_ref") or {}).get("job_id")
    status = task.get("status")
    if status == "queued" and (job_id or workspace.get("job_id") or workspace.get("local_submission")):
        return True
    if status in {"completed", "failed"} and job_id and workspace.get("transfer_state") != "ready":
        return True
    return status in {"claimed", "running", "retrying"} and task_lease_expired(task.get("claim_expires_at"), now)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_json_text(value: Any) -> str:
    try:
        return json.dumps(value if value is not None else {}, ensure_ascii=False)
    except Exception:
        return "{}"


def _parse_json_text(value: Any, default: Any) -> Any:
    if value in (None, ""):
        return default
    if isinstance(value, (dict, list)):
        return value
    try:
        parsed = json.loads(str(value))
        if isinstance(default, dict) and not isinstance(parsed, dict):
            return default
        if isinstance(default, list) and not isinstance(parsed, list):
            return default
        return parsed
    except Exception:
        return default


def _merge_workspace(
    current: Any,
    patch: Any,
) -> dict[str, Any]:
    workspace = dict(current) if isinstance(current, dict) else {}
    if not isinstance(patch, dict):
        return workspace
    for key, value in patch.items():
        if key in _WORKSPACE_OWNER_KEYS and str(workspace.get(key, "") or "").strip():
            continue
        workspace[key] = value
    return workspace


def tracker_status_to_issue_state(status: Any) -> str:
    text = str(status or "").strip().lower()
    if text in {"queued", "review_pending"}:
        return "Todo"
    if text in {"claimed", "running", "retrying"}:
        return "In Progress"
    if text == "completed":
        return "Done"
    if text == "failed":
        return "Failed"
    if text == "cancelled":
        return "Cancelled"
    if text == "duplicate":
        return "Duplicate"
    return "Todo"


def issue_state_to_tracker_status(state: Any) -> str:
    text = str(state or "").strip().lower()
    if text in {"todo", "queued"}:
        return "queued"
    if text in {"in progress", "running"}:
        return "running"
    if text in {"done", "closed", "completed"}:
        return "completed"
    if text in {"failed", "error"}:
        return "failed"
    if text in {"cancelled", "canceled"}:
        return "cancelled"
    if text == "duplicate":
        return "duplicate"
    return "queued"


def _preserve_terminal_status(existing_status: Any, next_status: Any, state_status: Any) -> str:
    current = str(existing_status or "").strip().lower()
    candidate = str(next_status or "").strip().lower()
    state_candidate = str(state_status or "").strip().lower()

    if state_candidate in _TASK_TERMINAL_STATUSES and state_candidate != candidate:
        return state_candidate
    if current in _TASK_TERMINAL_STATUSES and candidate not in _TASK_TERMINAL_STATUSES:
        return current
    return candidate


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any]:
    if row is None:
        return {}
    return {key: row[key] for key in row.keys()}


def mcp_task_title(server: str, tool: str) -> str:
    name = server.removesuffix("-mcp")
    if not name or re.fullmatch(r"plugin-[0-9a-fA-F]{32}", name):
        name = "异步计算"
    return f"{name} · {tool.replace('_', ' ')}" if tool else name


def task_orchestration(task: dict[str, Any]) -> dict[str, Any]:
    for key in ("metadata", "workspace"):
        source = task.get(key)
        payload = source.get("orchestration") if isinstance(source, dict) else None
        if isinstance(payload, dict) and payload:
            return payload
    return {}


def _reconcile_orchestration_task(task: dict[str, Any], workdir: Optional[str]) -> None:
    plan_id = str(task_orchestration(task).get("plan_id") or "").strip()
    if not plan_id:
        return
    try:
        from ..task.orchestration import OrchestrationManager

        OrchestrationManager.reconcile_plan(plan_id, workdir)
    except StateLockBusy:
        # The task is already committed. Retry a contended plan read/write off
        # the event loop, where the state lock can wait.
        try:
            asyncio.get_running_loop().run_in_executor(
                None, _reconcile_orchestration_task, task, workdir,
            )
        except RuntimeError:
            return
    except Exception:
        pass


class SharedTracker:
    """SQLite-backed shared tracker for async control-plane state."""

    @staticmethod
    def _require_matching_claim_token(task: dict[str, Any], claim_token: str) -> None:
        provided = str(claim_token or "").strip()
        expected = str(task.get("claim_token", "") or "").strip()
        if not provided:
            raise ValueError("claim token is required")
        if not expected or not hmac.compare_digest(provided, expected):
            raise ValueError("claim token mismatch")

    @classmethod
    def bind_workspace_owner(
        cls,
        task: dict[str, Any],
        *,
        tenant_id: str,
        user_id: str,
        workspace_id: str,
        workspace_generation: int | None = None,
    ) -> dict[str, Any]:
        payload = dict(task or {})
        workspace = (
            dict(payload.get("workspace"))
            if isinstance(payload.get("workspace"), dict)
            else {}
        )
        workspace.update(
            {
                "tenant_id": str(tenant_id or "").strip(),
                "user_id": str(user_id or "").strip(),
                "workspace_id": str(workspace_id or "").strip(),
            }
        )
        if workspace_generation is not None:
            workspace["workspace_generation"] = max(
                1, int(workspace_generation or 1)
            )
        payload["workspace"] = workspace
        return payload

    @classmethod
    def db_path(cls, workdir: Optional[str] = None) -> Path:
        configured = str(os.environ.get("TCODE_SHARED_TRACKER_DB_PATH", "") or "").strip()
        if configured:
            configured_path = Path(configured)
            server_root_text = str(
                os.environ.get("TCODE_WORKDIR", "") or ""
            ).strip()
            if workdir and server_root_text:
                try:
                    server_root = Path(server_root_text).expanduser().resolve(
                        strict=False
                    )
                    scoped_workdir = Path(workdir).expanduser().resolve(strict=False)
                    if scoped_workdir != server_root:
                        scoped_workdir.relative_to(server_root)
                        digest = hashlib.sha256(
                            scoped_workdir.as_posix().encode("utf-8")
                        ).hexdigest()[:16]
                        suffix = configured_path.suffix or ".sqlite"
                        stem = configured_path.stem or "shared_tracker"
                        return configured_path.with_name(f"{stem}-{digest}{suffix}")
                except ValueError:
                    pass
            return configured_path
        base = workdir or os.environ.get("TCODE_WORKDIR") or os.getcwd()
        return Path(base) / "tmp" / "shared_tracker.sqlite"

    @classmethod
    def _connect(cls, workdir: Optional[str] = None) -> sqlite3.Connection:
        path = cls.db_path(workdir)
        if not path.exists():
            assert_managed_workspace_creation_allowed(path)
            path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite_connect(
            path.as_posix(),
            timeout=_BUSY_TIMEOUT,
            isolation_level=None,
            check_same_thread=False,
        )
        try:
            conn.row_factory = sqlite3.Row
            enable_wal(conn, timeout=_BUSY_TIMEOUT)
            conn.execute("PRAGMA foreign_keys=ON")
            cls._ensure_schema(conn)
            return conn
        except BaseException:
            conn.close()
            raise

    @classmethod
    def _open_read(cls, workdir: Optional[str] = None) -> sqlite3.Connection | None:
        """Online reads participate in WAL locking but cannot initialize a store.

        Stopped-site R0 uses the sealed offline reader, never this path.
        """
        path = cls.db_path(workdir)
        if not path.exists():
            from ..maintenance.runtime import current

            owner = current()
            if owner:
                original = str(task_runtime_db.workspace_path(workdir))
                known = owner.scope.get("inventory", {}).get("partitions", {})
                if any(record["original"] == original for record in known.values()):
                    raise RuntimeError("task_partition_missing")
            return None
        if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
            raise RuntimeError("invalid_task_store")
        conn = sqlite_connect(path.resolve().as_uri() + "?mode=ro", uri=True,
                              timeout=_BUSY_TIMEOUT, isolation_level=None, check_same_thread=False)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            conn.execute("PRAGMA temp_store=MEMORY")
            if conn.execute("PRAGMA user_version").fetchone()[0] != _SCHEMA_VERSION:
                raise RuntimeError("task_store_initialization_required")
            return conn
        except BaseException:
            conn.close()
            raise

    @classmethod
    @contextmanager
    def _reader(cls, workdir: Optional[str] = None):
        conn = cls._open_read(workdir)
        try:
            yield conn
        finally:
            if conn is not None:
                conn.close()

    @classmethod
    def ensure_initialized(cls, workdir: Optional[str] = None) -> Path:
        """初始化唯一 SQLite 权威存储，不再读取旧 JSON 数据。"""

        with _LOCK, closing(cls._connect(workdir)):
            return cls.db_path(workdir)

    @classmethod
    def _ensure_schema(cls, conn: sqlite3.Connection) -> None:
        if conn.execute("PRAGMA user_version").fetchone()[0] >= _SCHEMA_VERSION:
            return
        conn.execute("BEGIN IMMEDIATE")
        try:
            # A different process might have upgraded the database while we waited.
            if conn.execute("PRAGMA user_version").fetchone()[0] < _SCHEMA_VERSION:
                cls._create_schema(conn)
                conn.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise

    @classmethod
    def delete_tenant_data(
        cls,
        tenant_id: str,
        *,
        workdir: Optional[str] = None,
    ) -> dict[str, int]:
        """Permanently remove central tracker rows belonging to one tenant."""

        normalized_tenant = str(tenant_id or "").strip()
        if not normalized_tenant:
            raise ValueError("tenant_id is required")
        with _LOCK:
            conn = cls._connect(workdir)
            try:
                task_rows = conn.execute(
                    "SELECT task_id, workspace_json FROM tracker_tasks"
                ).fetchall()
                task_ids = [
                    str(row["task_id"])
                    for row in task_rows
                    if str(
                        _parse_json_text(row["workspace_json"], {}).get(
                            "tenant_id", ""
                        )
                        or ""
                    ).strip()
                    == normalized_tenant
                ]
                review_rows = conn.execute(
                    "SELECT review_id, task_id, review_data_json FROM tracker_reviews"
                ).fetchall()
                review_ids = []
                task_id_set = set(task_ids)
                for row in review_rows:
                    review_data = _parse_json_text(row["review_data_json"], {})
                    workspace = (
                        review_data.get("workspace")
                        if isinstance(review_data.get("workspace"), dict)
                        else {}
                    )
                    review_tenant = str(
                        review_data.get("tenant_id")
                        or workspace.get("tenant_id")
                        or ""
                    ).strip()
                    if review_tenant == normalized_tenant or str(row["task_id"] or "") in task_id_set:
                        review_ids.append(str(row["review_id"]))

                conn.execute("BEGIN IMMEDIATE")
                deleted_reviews = 0
                if review_ids:
                    placeholders = ",".join("?" for _ in review_ids)
                    cursor = conn.execute(
                        f"DELETE FROM tracker_reviews WHERE review_id IN ({placeholders})",
                        tuple(review_ids),
                    )
                    deleted_reviews = int(cursor.rowcount or 0)
                deleted_tasks = 0
                if task_ids:
                    placeholders = ",".join("?" for _ in task_ids)
                    cursor = conn.execute(
                        f"DELETE FROM tracker_tasks WHERE task_id IN ({placeholders})",
                        tuple(task_ids),
                    )
                    deleted_tasks = int(cursor.rowcount or 0)
                task_runtime_db.import_legacy(conn, task_runtime_db.workspace_path(workdir))
                conn.execute("DELETE FROM task_runtime_records WHERE tenant_id = ?",
                             (normalized_tenant,))
                conn.commit()
                return {
                    "tracker_tasks": deleted_tasks,
                    "tracker_reviews": deleted_reviews,
                }
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    @classmethod
    def delete_workspace_data(
        cls,
        *,
        tenant_id: str,
        user_id: str,
        workspace_id: str,
        workdir: Optional[str] = None,
    ) -> dict[str, int]:
        """Permanently remove tracker rows for one exact workspace owner."""

        owner = {
            "tenant_id": str(tenant_id or "").strip(),
            "user_id": str(user_id or "").strip(),
            "workspace_id": str(workspace_id or "").strip(),
        }
        if any(not value for value in owner.values()):
            raise ValueError("tenant_id, user_id and workspace_id are required")

        def matches(value: Any) -> bool:
            payload = _parse_json_text(value, {})
            workspace = payload.get("workspace") if isinstance(payload.get("workspace"), dict) else payload
            return all(
                str(workspace.get(key) or payload.get(key) or "").strip() == expected
                for key, expected in owner.items()
            )

        with _LOCK:
            conn = cls._connect(workdir)
            try:
                task_rows = conn.execute(
                    "SELECT task_id, workspace_json FROM tracker_tasks"
                ).fetchall()
                task_ids = [
                    str(row["task_id"])
                    for row in task_rows
                    if matches(row["workspace_json"])
                ]
                task_id_set = set(task_ids)
                review_rows = conn.execute(
                    "SELECT review_id, task_id, review_data_json FROM tracker_reviews"
                ).fetchall()
                review_ids = [
                    str(row["review_id"])
                    for row in review_rows
                    if str(row["task_id"] or "") in task_id_set
                    or matches(row["review_data_json"])
                ]

                conn.execute("BEGIN IMMEDIATE")
                deleted_reviews = 0
                if review_ids:
                    placeholders = ",".join("?" for _ in review_ids)
                    cursor = conn.execute(
                        f"DELETE FROM tracker_reviews WHERE review_id IN ({placeholders})",
                        tuple(review_ids),
                    )
                    deleted_reviews = int(cursor.rowcount or 0)
                deleted_tasks = 0
                if task_ids:
                    placeholders = ",".join("?" for _ in task_ids)
                    cursor = conn.execute(
                        f"DELETE FROM tracker_tasks WHERE task_id IN ({placeholders})",
                        tuple(task_ids),
                    )
                    deleted_tasks = int(cursor.rowcount or 0)
                task_runtime_db.import_legacy(conn, task_runtime_db.workspace_path(workdir))
                conn.execute("DELETE FROM task_runtime_records WHERE tenant_id = ? AND user_id = ? AND workspace_id = ?",
                             (owner["tenant_id"], owner["user_id"], owner["workspace_id"]))
                conn.commit()
                return {
                    "tracker_tasks": deleted_tasks,
                    "tracker_reviews": deleted_reviews,
                }
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    @classmethod
    def _create_schema(cls, conn: sqlite3.Connection) -> None:
        statements = (
            """
            CREATE TABLE IF NOT EXISTS tracker_tasks (
                task_id TEXT PRIMARY KEY,
                identifier TEXT UNIQUE,
                kind TEXT NOT NULL DEFAULT 'symphony_local_issue',
                title TEXT NOT NULL DEFAULT '',
                description TEXT NOT NULL DEFAULT '',
                labels_json TEXT NOT NULL DEFAULT '[]',
                fingerprint TEXT NOT NULL DEFAULT '',
                tool_server TEXT NOT NULL DEFAULT '',
                tool_name TEXT NOT NULL DEFAULT '',
                tool_args_json TEXT NOT NULL DEFAULT '{}',
                submit_input_json TEXT NOT NULL DEFAULT '{}',
                resume_data_json TEXT NOT NULL DEFAULT '{}',
                session_id TEXT NOT NULL DEFAULT '',
                parent_session_id TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'queued',
                execution_channel TEXT NOT NULL DEFAULT 'symphony',
                claim_owner TEXT NOT NULL DEFAULT '',
                claim_token TEXT NOT NULL DEFAULT '',
                claim_expires_at TEXT NOT NULL DEFAULT '',
                claim_heartbeat_at TEXT NOT NULL DEFAULT '',
                workspace_json TEXT NOT NULL DEFAULT '{}',
                job_ref_json TEXT NOT NULL DEFAULT '{}',
                result_summary TEXT NOT NULL DEFAULT '',
                error_summary TEXT NOT NULL DEFAULT '',
                metadata_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                deleted_at TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS tracker_task_events (
                event_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                source TEXT NOT NULL,
                payload_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                FOREIGN KEY(task_id) REFERENCES tracker_tasks(task_id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS tracker_reviews (
                review_id TEXT PRIMARY KEY,
                identifier TEXT UNIQUE,
                task_id TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending_review',
                tool_server TEXT NOT NULL DEFAULT '',
                tool_name TEXT NOT NULL DEFAULT '',
                tool_args_json TEXT NOT NULL DEFAULT '{}',
                reason TEXT NOT NULL DEFAULT '',
                review_data_json TEXT NOT NULL DEFAULT '{}',
                approved_override_json TEXT NOT NULL DEFAULT '{}',
                resume_instruction TEXT NOT NULL DEFAULT '',
                execution_disposition TEXT NOT NULL DEFAULT '',
                comments TEXT NOT NULL DEFAULT '',
                rejection_reason TEXT NOT NULL DEFAULT '',
                resume_status TEXT NOT NULL DEFAULT '',
                resume_result_json TEXT NOT NULL DEFAULT '{}',
                reviewer TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                reviewed_at TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS tracker_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_tracker_tasks_status ON tracker_tasks(status);
            CREATE INDEX IF NOT EXISTS idx_tracker_tasks_channel_status ON tracker_tasks(execution_channel, status);
            DROP INDEX IF EXISTS idx_tracker_tasks_identifier;
            DROP INDEX IF EXISTS idx_tracker_tasks_jobref;
            CREATE INDEX IF NOT EXISTS idx_tracker_tasks_kind_active_created
                ON tracker_tasks(kind, deleted_at, created_at);
            DROP INDEX IF EXISTS idx_tracker_tasks_kind;
            CREATE INDEX IF NOT EXISTS idx_tracker_events_task ON tracker_task_events(task_id, created_at);
            CREATE INDEX IF NOT EXISTS idx_tracker_reviews_status ON tracker_reviews(status);
            CREATE INDEX IF NOT EXISTS idx_tracker_reviews_task_id ON tracker_reviews(task_id);
            CREATE INDEX IF NOT EXISTS idx_tracker_reviews_tool
                ON tracker_reviews(LOWER(trim(tool_server)), trim(tool_name));
            """
            f"""
            CREATE INDEX IF NOT EXISTS idx_tracker_issues_job
                ON tracker_tasks(({_ISSUE_JOB_ID}), created_at DESC) WHERE {_VISIBLE_ISSUE};
            CREATE INDEX IF NOT EXISTS idx_tracker_issues_workdir
                ON tracker_tasks(({_ISSUE_WORKDIR}), created_at DESC) WHERE {_VISIBLE_ISSUE};
            CREATE INDEX IF NOT EXISTS idx_tracker_issues_fingerprint
                ON tracker_tasks(({_ISSUE_FINGERPRINT}), created_at ASC) WHERE {_VISIBLE_ISSUE};
            CREATE INDEX IF NOT EXISTS idx_tracker_issues_identifier
                ON tracker_tasks(({_ISSUE_IDENTIFIER}), created_at DESC) WHERE {_VISIBLE_ISSUE};
            CREATE INDEX IF NOT EXISTS idx_tracker_watcher_recovery
                ON tracker_tasks(created_at)
                WHERE {_VISIBLE_ISSUE} AND ({_WATCHER_RECOVERY_CANDIDATE});
            CREATE INDEX IF NOT EXISTS idx_tracker_remote_recovery
                ON tracker_tasks(created_at)
                WHERE {_VISIBLE_ISSUE} AND ({_REMOTE_RECOVERY_CANDIDATE});
            CREATE INDEX IF NOT EXISTS idx_tracker_task_plan
                ON tracker_tasks(({_TASK_PLAN_KEY}), created_at)
                WHERE deleted_at = '' AND ({_TASK_PLAN_KEY}) IS NOT NULL;
            """
        )
        statements += "".join(
            f"CREATE INDEX IF NOT EXISTS {index} ON tracker_tasks(({key})) "
            f"WHERE deleted_at = '' AND ({key}) IS NOT NULL;"
            for index, key in _TASK_JOB_INDEXES
        )
        # Execute simple DDL inside the migration transaction. executescript commits first.
        for statement in statements.split(";"):
            if statement.strip():
                conn.execute(statement)
        task_runtime_db.create_schema(conn)
        review_columns = {
            str(row["name"] or "")
            for row in conn.execute("PRAGMA table_info(tracker_reviews)").fetchall()
        }
        if "resume_instruction" not in review_columns:
            conn.execute(
                "ALTER TABLE tracker_reviews ADD COLUMN resume_instruction TEXT NOT NULL DEFAULT ''"
            )
        if "execution_disposition" not in review_columns:
            conn.execute(
                "ALTER TABLE tracker_reviews ADD COLUMN execution_disposition TEXT NOT NULL DEFAULT ''"
            )

    @classmethod
    def _projection_paths(cls, workdir: Optional[str]) -> dict[str, Path]:
        """返回供 Symphony 适配器消费的可丢弃 JSON 投影路径。"""

        base = Path(workdir or os.environ.get("TCODE_WORKDIR") or os.getcwd())
        return {
            "issues": base / "tmp" / "symphony_memory_issues.json",
            "reviews": base / "tmp" / "human_review_queue.json",
        }

    @staticmethod
    def _derive_issue_tools(submit_input: dict[str, Any], workspace: Any) -> tuple[str, str]:
        tool_server = str(submit_input.get("tool") or submit_input.get("target_server") or "").strip()
        tool_name = str(submit_input.get("task_type") or submit_input.get("target_tool") or "").strip()
        if isinstance(workspace, dict):
            tool_server = tool_server or str(workspace.get("tool", "") or "").strip()
            tool_name = tool_name or str(workspace.get("task_type", "") or "").strip()
        return tool_server, tool_name

    @classmethod
    def _materialize_issue_store_conn(
        cls,
        conn: sqlite3.Connection,
        workdir: Optional[str],
        *,
        kind: str = "symphony_local_issue",
    ) -> None:
        """从 SQLite 生成供 Symphony 消费的单向、可重建 Issue 投影。"""

        path = cls._projection_paths(workdir)["issues"]
        retained_ids: set[str] = set()
        with (
            issue_projection_lock(path),
            closing(cls._retain_sidecar_issues(conn, path, kind, retained_ids)) as retained,
        ):
            first = next(retained, None)
            sidecar = chain((first,), retained) if first is not None else ()
            with closing(conn.execute(
                f"""
                SELECT {_ISSUE_COLUMNS} FROM tracker_tasks
                WHERE deleted_at = '' AND kind = ?
                ORDER BY created_at ASC
                """,
                (kind,),
            )) as rows:
                canonical = (
                    cls._task_row_to_issue(_row_to_dict(row), include_continuation=False)
                    for row in rows if row["task_id"] not in retained_ids
                )
                write_issue_projection(
                    path, chain(sidecar, canonical), sidecar_issues=first is not None,
                )

    @classmethod
    def _retain_sidecar_issues(
        cls, conn: sqlite3.Connection, path: Path, kind: str, retained_ids: set[str],
    ) -> Iterator[dict[str, Any]]:
        for issue in read_issue_projection(path, sidecar_only=True):
            task_id = str(issue.get("id") or "")
            state = str(issue.get("state") or "")
            projection = issue.get("_tracker_projection")
            if not task_id or not state or not isinstance(projection, dict):
                continue
            row = cls._get_task_row(conn, task_id)
            if row and row["kind"] == kind:
                current = cls._task_row_to_issue(row, include_continuation=False)
                owner = issue.get("workspace") if isinstance(issue.get("workspace"), dict) else {}
                workspace = current["workspace"]
                if all(owner.get(key, "") == workspace.get(key, "") for key in _WORKSPACE_SCOPE_KEYS):
                    handoff_generation = str(projection.get("workspace_generation") or 1)
                    current_generation = str(workspace.get("workspace_generation") or 1)
                    # Renewal does not acknowledge delivery. The adapter reports when execution starts.
                    if (
                        row["deleted_at"] or row["status"] not in {"claimed", "running"}
                        or owner.get("claim_owner", "") != row["claim_owner"]
                        or handoff_generation != current_generation
                        or (state == "Todo" and current.get("execution_started_at"))
                    ):
                        continue
                    current["state"] = state
                    current["_tracker_projection"] = projection
                    if state in {"Failed", "Cancelled"} and issue.get("error_summary"):
                        current["error_summary"] = issue["error_summary"]
                    issue = current
            retained_ids.add(task_id)
            yield issue

    @classmethod
    def _task_row_to_issue(
        cls, row: dict[str, Any], *, include_continuation: bool = True,
    ) -> dict[str, Any]:
        workspace = _parse_json_text(row.get("workspace_json"), {})
        if not isinstance(workspace, dict):
            workspace = {}
        job_ref = _parse_json_text(row.get("job_ref_json"), {})
        resume_data = _parse_json_text(row.get("resume_data_json"), {})
        labels = _parse_json_text(row.get("labels_json"), [])
        metadata = _parse_json_text(row.get("metadata_json"), {})
        workspace.setdefault("task_id", str(row.get("task_id", "") or ""))
        workspace["execution_channel"] = str(row.get("execution_channel", "") or workspace.get("execution_channel", "") or "")
        workspace["claim_owner"] = str(row.get("claim_owner", "") or workspace.get("claim_owner", "") or "")
        workspace["job_ref"] = job_ref if isinstance(job_ref, dict) else {}
        workspace["tracker_status"] = str(row.get("status", "") or "")
        title = str(row.get("title", "") or "")
        # Older auto-generated titles contained the internal registration ID.
        # Only rewrite the exact placeholder for this issue, never free text.
        if title.startswith("SMOKE: submit_job via "):
            server = str(workspace.get("tool") or "")
            tool = str(workspace.get("task_type") or "")
            if server and tool and title in {
                f"SMOKE: submit_job via {channel} - {server}.{tool}" for channel in ("Bridge", "Symphony")
            }:
                title = mcp_task_title(server, tool)
        issue = {
            "id": str(row.get("task_id", "") or ""),
            "identifier": str(row.get("identifier", "") or ""),
            "title": title,
            "description": str(row.get("description", "") or ""),
            "state": tracker_status_to_issue_state(row.get("status")),
            "tracker_status": str(row.get("status", "") or ""),
            "labels": labels if isinstance(labels, list) else [],
            "created_at": str(row.get("created_at", "") or ""),
            "updated_at": str(row.get("updated_at", "") or ""),
            "workspace": workspace,
            "result_summary": str(row.get("result_summary", "") or ""),
            "error_summary": str(row.get("error_summary", "") or ""),
            "execution_channel": str(row.get("execution_channel", "") or ""),
            "claim_owner": str(row.get("claim_owner", "") or ""),
            "claim_expires_at": str(row.get("claim_expires_at", "") or ""),
            "claim_heartbeat_at": str(row.get("claim_heartbeat_at", "") or ""),
            "resume_data": resume_data if isinstance(resume_data, dict) else {},
            "session_id": str(row.get("session_id", "") or ""),
            "parent_session_id": str(row.get("parent_session_id", "") or ""),
            "fingerprint": str(row.get("fingerprint", "") or ""),
        }
        if isinstance(metadata, dict):
            continuation_fields = _AUTO_RESUME_FIELDS if include_continuation else ()
            for key in (
                "execution_pid",
                "cancel_actions",
                "last_turn_id",
                *continuation_fields,
                "execution_started_at",
            ):
                if key in metadata:
                    issue[key] = metadata[key]
        return issue

    @classmethod
    def _task_row_to_task(cls, row: dict[str, Any]) -> dict[str, Any]:
        workspace = _parse_json_text(row.get("workspace_json"), {})
        if not isinstance(workspace, dict):
            workspace = {}
        job_ref = _parse_json_text(row.get("job_ref_json"), {})
        if not isinstance(job_ref, dict):
            job_ref = {}
        task = {
            "task_id": str(row.get("task_id", "") or ""),
            "id": str(row.get("task_id", "") or ""),
            "identifier": str(row.get("identifier", "") or ""),
            "kind": str(row.get("kind", "") or ""),
            "title": str(row.get("title", "") or ""),
            "description": str(row.get("description", "") or ""),
            "labels": _parse_json_text(row.get("labels_json"), []),
            "fingerprint": str(row.get("fingerprint", "") or ""),
            "tool_server": str(row.get("tool_server", "") or ""),
            "tool_name": str(row.get("tool_name", "") or ""),
            "tool_args": _parse_json_text(row.get("tool_args_json"), {}),
            "submit_input": _parse_json_text(row.get("submit_input_json"), {}),
            "resume_data": _parse_json_text(row.get("resume_data_json"), {}),
            "session_id": str(row.get("session_id", "") or ""),
            "parent_session_id": str(row.get("parent_session_id", "") or ""),
            "status": str(row.get("status", "") or ""),
            "tracker_status": str(row.get("status", "") or ""),
            "state": tracker_status_to_issue_state(row.get("status")),
            "execution_channel": str(row.get("execution_channel", "") or ""),
            "claim_owner": str(row.get("claim_owner", "") or ""),
            "claim_token": str(row.get("claim_token", "") or ""),
            "claim_expires_at": str(row.get("claim_expires_at", "") or ""),
            "claim_heartbeat_at": str(row.get("claim_heartbeat_at", "") or ""),
            "workspace": workspace,
            "job_ref": job_ref,
            "result_summary": str(row.get("result_summary", "") or ""),
            "error_summary": str(row.get("error_summary", "") or ""),
            "metadata": _parse_json_text(row.get("metadata_json"), {}),
            "created_at": str(row.get("created_at", "") or ""),
            "updated_at": str(row.get("updated_at", "") or ""),
            "deleted_at": str(row.get("deleted_at", "") or ""),
        }
        task["workspace"].setdefault("task_id", task["task_id"])
        task["workspace"]["execution_channel"] = str(
            task["execution_channel"] or task["workspace"].get("execution_channel") or ""
        )
        task["workspace"]["claim_owner"] = str(
            task["claim_owner"] or task["workspace"].get("claim_owner") or ""
        )
        task["workspace"]["job_ref"] = job_ref
        task["workspace"]["tracker_status"] = task["tracker_status"]
        return task

    @classmethod
    def _review_row_to_review(cls, row: dict[str, Any]) -> dict[str, Any]:
        review_data = _parse_json_text(row.get("review_data_json"), {})
        if not isinstance(review_data, dict):
            review_data = {}
        approved_override = _parse_json_text(row.get("approved_override_json"), {})
        if not isinstance(approved_override, dict):
            approved_override = {}
        resume_result = _parse_json_text(row.get("resume_result_json"), {})
        if not isinstance(resume_result, dict):
            resume_result = {}
        review = {
            "id": str(row.get("review_id", "") or ""),
            "identifier": str(row.get("identifier", "") or ""),
            "task_id": str(row.get("task_id", "") or ""),
            "status": str(row.get("status", "") or ""),
            "tool_server": str(row.get("tool_server", "") or ""),
            "tool_name": str(row.get("tool_name", "") or ""),
            "tool_args": _parse_json_text(row.get("tool_args_json"), {}),
            "reason": str(row.get("reason", "") or ""),
            "review_data": review_data,
            "approved_tool_args_override": approved_override if approved_override else None,
            "resume_instruction": str(row.get("resume_instruction", "") or ""),
            "execution_disposition": str(row.get("execution_disposition", "") or ""),
            "comments": str(row.get("comments", "") or ""),
            "rejection_reason": str(row.get("rejection_reason", "") or ""),
            "resume_status": str(row.get("resume_status", "") or ""),
            "resume_result": resume_result if resume_result else None,
            "reviewer": str(row.get("reviewer", "") or ""),
            "created_at": str(row.get("created_at", "") or ""),
            "updated_at": str(row.get("updated_at", "") or ""),
            "reviewed_at": str(row.get("reviewed_at", "") or ""),
        }
        return review

    @classmethod
    def _issue_to_task_record(cls, issue: dict[str, Any], existing: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        existing = existing or {}
        existing_workspace = (
            existing.get("workspace")
            if isinstance(existing.get("workspace"), dict)
            else {}
        )
        incoming_workspace = (
            issue.get("workspace")
            if isinstance(issue.get("workspace"), dict)
            else {}
        )
        workspace = _merge_workspace(existing_workspace, incoming_workspace)
        resume_data = issue.get("resume_data")
        if not isinstance(resume_data, dict):
            resume_data = existing.get("resume_data") if isinstance(existing.get("resume_data"), dict) else {}
        metadata = dict(existing.get("metadata")) if isinstance(existing.get("metadata"), dict) else {}
        incoming_metadata = issue.get("metadata")
        if isinstance(incoming_metadata, dict) and incoming_metadata:
            metadata.update(incoming_metadata)
        for key in (
            "execution_pid",
            "cancel_actions",
            "last_turn_id",
            *_AUTO_RESUME_FIELDS,
            "execution_started_at",
        ):
            if key in issue:
                metadata[key] = issue.get(key)
        parsed_input = submit_input_from_description(str(issue.get("description", "") or ""))
        submit_input = parsed_input
        if not parsed_input and isinstance(existing.get("submit_input"), dict):
            submit_input = existing["submit_input"]
        tool_server = str(issue.get("tool_server", "") or existing.get("tool_server", "") or "").strip()
        tool_name = str(issue.get("tool_name", "") or existing.get("tool_name", "") or "").strip()
        if not tool_server or not tool_name:
            derived_server, derived_tool = cls._derive_issue_tools(parsed_input, incoming_workspace)
            tool_server = tool_server or derived_server
            tool_name = tool_name or derived_tool
        state_status = issue_state_to_tracker_status(issue.get("state"))
        status = str(issue.get("tracker_status") or issue.get("status") or "").strip().lower()
        if status not in _TASK_STATUSES:
            status = state_status
        status = _preserve_terminal_status(existing.get("status"), status, state_status)
        execution_channel = str(
            issue.get("execution_channel")
            or workspace.get("execution_channel")
            or existing.get("execution_channel")
            or "symphony"
        ).strip().lower() or "symphony"
        if execution_channel not in {"symphony", "bridge", "research"}:
            execution_channel = "symphony"
        task = {
            "task_id": str(
                issue.get("id", "")
                or issue.get("task_id", "")
                or existing.get("task_id")
                or f"local-{uuid.uuid4().hex[:10]}"
            ),
            "identifier": str(issue.get("identifier", "") or existing.get("identifier") or ""),
            "kind": str(issue.get("kind", "") or existing.get("kind") or "symphony_local_issue"),
            "title": str(issue.get("title", "") or existing.get("title") or ""),
            "description": str(issue.get("description", "") or existing.get("description") or ""),
            "labels": issue.get("labels") if isinstance(issue.get("labels"), list) else existing.get("labels") or [],
            "fingerprint": str(issue.get("fingerprint", "") or existing.get("fingerprint") or ""),
            "tool_server": tool_server,
            "tool_name": tool_name,
            "tool_args": issue.get("tool_args") if isinstance(issue.get("tool_args"), dict) else existing.get("tool_args") or workspace.get("input_snapshot") if isinstance(workspace.get("input_snapshot"), dict) else {},
            "submit_input": submit_input,
            "resume_data": resume_data,
            "session_id": str(
                issue.get("session_id")
                or resume_data.get("session_id")
                or workspace.get("session_id")
                or existing.get("session_id")
                or ""
            ),
            "parent_session_id": str(
                issue.get("parent_session_id")
                or resume_data.get("parent_session_id")
                or workspace.get("parent_session_id")
                or existing.get("parent_session_id")
                or ""
            ),
            "status": status,
            "execution_channel": execution_channel,
            "workspace": workspace,
            "job_ref": workspace.get("job_ref") if isinstance(workspace.get("job_ref"), dict) else existing.get("job_ref") or {},
            "result_summary": str(issue.get("result_summary", "") or existing.get("result_summary") or ""),
            "error_summary": str(issue.get("error_summary", "") or existing.get("error_summary") or ""),
            "metadata": metadata,
            "created_at": str(issue.get("created_at", "") or existing.get("created_at") or _utc_now_iso()),
            "updated_at": str(issue.get("updated_at", "") or _utc_now_iso()),
            "claim_owner": str(issue.get("claim_owner", "") or existing.get("claim_owner") or ""),
            "claim_token": str(existing.get("claim_token", "") or ""),
            "claim_expires_at": str(issue.get("claim_expires_at", "") or existing.get("claim_expires_at") or ""),
            "claim_heartbeat_at": str(existing.get("claim_heartbeat_at", "") or ""),
            "deleted_at": str(existing.get("deleted_at", "") or ""),
        }
        return task

    @classmethod
    def _review_to_record(cls, review: dict[str, Any], existing: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        existing = existing or {}
        return {
            "review_id": str(review.get("id", "") or existing.get("review_id") or f"review-{uuid.uuid4().hex[:10]}"),
            "identifier": str(review.get("identifier", "") or existing.get("identifier") or ""),
            "task_id": str(review.get("task_id", "") or existing.get("task_id") or ""),
            "status": str(review.get("status", "") or existing.get("status") or "pending_review"),
            "tool_server": str(review.get("tool_server", "") or existing.get("tool_server") or ""),
            "tool_name": str(review.get("tool_name", "") or existing.get("tool_name") or ""),
            "tool_args": review.get("tool_args") if isinstance(review.get("tool_args"), dict) else existing.get("tool_args") or {},
            "reason": str(review.get("reason", "") or existing.get("reason") or ""),
            "review_data": review.get("review_data") if isinstance(review.get("review_data"), dict) else existing.get("review_data") or {},
            "approved_override": review.get("approved_tool_args_override") if isinstance(review.get("approved_tool_args_override"), dict) else existing.get("approved_override") or {},
            "resume_instruction": str(review.get("resume_instruction", "") or existing.get("resume_instruction") or ""),
            "execution_disposition": str(review.get("execution_disposition", "") or existing.get("execution_disposition") or ""),
            "comments": str(review.get("comments", "") or existing.get("comments") or ""),
            "rejection_reason": str(review.get("rejection_reason", "") or existing.get("rejection_reason") or ""),
            "resume_status": str(review.get("resume_status", "") or existing.get("resume_status") or ""),
            "resume_result": review.get("resume_result") if isinstance(review.get("resume_result"), dict) else existing.get("resume_result") or {},
            "reviewer": str(review.get("reviewer", "") or existing.get("reviewer") or ""),
            "created_at": str(review.get("created_at", "") or existing.get("created_at") or _utc_now_iso()),
            "updated_at": str(review.get("updated_at", "") or _utc_now_iso()),
            "reviewed_at": str(review.get("reviewed_at", "") or existing.get("reviewed_at") or ""),
        }

    @classmethod
    def _get_task_row(cls, conn: sqlite3.Connection, task_id: str, identifier: str = "") -> dict[str, Any]:
        row = None
        if task_id:
            row = conn.execute("SELECT * FROM tracker_tasks WHERE task_id = ? LIMIT 1", (task_id,)).fetchone()
        if row is None and identifier:
            row = conn.execute("SELECT * FROM tracker_tasks WHERE identifier = ? LIMIT 1", (identifier,)).fetchone()
        return _row_to_dict(row)

    @classmethod
    def _get_existing_task(cls, conn: sqlite3.Connection, task_id: str = "", identifier: str = "") -> dict[str, Any]:
        payload = cls._get_task_row(conn, task_id, identifier)
        if not payload:
            return {}
        payload["labels"] = _parse_json_text(payload.get("labels_json"), [])
        payload["tool_args"] = _parse_json_text(payload.get("tool_args_json"), {})
        payload["submit_input"] = _parse_json_text(payload.get("submit_input_json"), {})
        payload["resume_data"] = _parse_json_text(payload.get("resume_data_json"), {})
        payload["workspace"] = _parse_json_text(payload.get("workspace_json"), {})
        payload["job_ref"] = _parse_json_text(payload.get("job_ref_json"), {})
        payload["metadata"] = _parse_json_text(payload.get("metadata_json"), {})
        return payload

    @classmethod
    def _get_review_row(cls, conn: sqlite3.Connection, review_id: str = "", identifier: str = "") -> dict[str, Any]:
        row = None
        if review_id:
            row = conn.execute("SELECT * FROM tracker_reviews WHERE review_id = ? LIMIT 1", (review_id,)).fetchone()
        if row is None and identifier:
            row = conn.execute("SELECT * FROM tracker_reviews WHERE identifier = ? LIMIT 1", (identifier,)).fetchone()
        return _row_to_dict(row)

    @classmethod
    def _get_existing_review(cls, conn: sqlite3.Connection, review_id: str = "", identifier: str = "") -> dict[str, Any]:
        payload = cls._get_review_row(conn, review_id, identifier)
        if not payload:
            return {}
        payload["tool_args"] = _parse_json_text(payload.get("tool_args_json"), {})
        payload["review_data"] = _parse_json_text(payload.get("review_data_json"), {})
        payload["approved_override"] = _parse_json_text(payload.get("approved_override_json"), {})
        payload["resume_result"] = _parse_json_text(payload.get("resume_result_json"), {})
        return payload

    @classmethod
    def _upsert_task(
        cls,
        conn: sqlite3.Connection,
        task: dict[str, Any],
        *,
        source: str = "app",
        append_event: bool = False,
    ) -> dict[str, Any]:
        now = _utc_now_iso()
        existing = cls._get_existing_task(
            conn, task_id=str(task.get("task_id", "") or ""), identifier=str(task.get("identifier", "") or "")
        )
        created = not existing
        record = cls._issue_to_task_record(task, existing=existing)
        record["updated_at"] = str(task.get("updated_at", "") or now)
        if created:
            record["created_at"] = str(task.get("created_at", "") or now)

        conn.execute(
            """
            INSERT INTO tracker_tasks (
                task_id, identifier, kind, title, description, labels_json, fingerprint,
                tool_server, tool_name, tool_args_json, submit_input_json, resume_data_json,
                session_id, parent_session_id, status, execution_channel,
                claim_owner, claim_token, claim_expires_at, claim_heartbeat_at,
                workspace_json, job_ref_json, result_summary, error_summary, metadata_json,
                created_at, updated_at, deleted_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(task_id) DO UPDATE SET
                identifier=excluded.identifier,
                kind=excluded.kind,
                title=excluded.title,
                description=excluded.description,
                labels_json=excluded.labels_json,
                fingerprint=excluded.fingerprint,
                tool_server=excluded.tool_server,
                tool_name=excluded.tool_name,
                tool_args_json=excluded.tool_args_json,
                submit_input_json=excluded.submit_input_json,
                resume_data_json=excluded.resume_data_json,
                session_id=excluded.session_id,
                parent_session_id=excluded.parent_session_id,
                status=excluded.status,
                execution_channel=excluded.execution_channel,
                claim_owner=CASE WHEN excluded.claim_owner != '' THEN excluded.claim_owner ELSE tracker_tasks.claim_owner END,
                claim_token=CASE WHEN excluded.claim_token != '' THEN excluded.claim_token ELSE tracker_tasks.claim_token END,
                claim_expires_at=CASE WHEN excluded.claim_expires_at != '' THEN excluded.claim_expires_at ELSE tracker_tasks.claim_expires_at END,
                claim_heartbeat_at=CASE WHEN excluded.claim_heartbeat_at != '' THEN excluded.claim_heartbeat_at ELSE tracker_tasks.claim_heartbeat_at END,
                workspace_json=excluded.workspace_json,
                job_ref_json=excluded.job_ref_json,
                result_summary=excluded.result_summary,
                error_summary=excluded.error_summary,
                metadata_json=excluded.metadata_json,
                updated_at=excluded.updated_at,
                deleted_at=excluded.deleted_at
            """,
            (
                record["task_id"],
                record["identifier"],
                record["kind"],
                record["title"],
                record["description"],
                _normalize_json_text(record["labels"]),
                record["fingerprint"],
                record["tool_server"],
                record["tool_name"],
                _normalize_json_text(record["tool_args"]),
                _normalize_json_text(record["submit_input"]),
                _normalize_json_text(record["resume_data"]),
                record["session_id"],
                record["parent_session_id"],
                record["status"],
                record["execution_channel"],
                record["claim_owner"],
                record["claim_token"],
                record["claim_expires_at"],
                record["claim_heartbeat_at"],
                _normalize_json_text(record["workspace"]),
                _normalize_json_text(record["job_ref"]),
                record["result_summary"],
                record["error_summary"],
                _normalize_json_text(record["metadata"]),
                record["created_at"],
                record["updated_at"],
                record["deleted_at"],
            ),
        )
        if append_event:
            cls._append_event_conn(
                conn,
                task_id=record["task_id"],
                kind="created" if created else "updated",
                source=source,
                payload={
                    "status": record["status"],
                    "execution_channel": record["execution_channel"],
                    "identifier": record["identifier"],
                },
            )
        return record

    @classmethod
    def _upsert_review(cls, conn: sqlite3.Connection, review: dict[str, Any]) -> dict[str, Any]:
        existing = cls._get_existing_review(
            conn, review_id=str(review.get("id") or review.get("review_id") or ""),
            identifier=str(review.get("identifier") or ""),
        )
        record = cls._review_to_record(review, existing=existing)
        conn.execute(
            """
            INSERT INTO tracker_reviews (
                review_id, identifier, task_id, status, tool_server, tool_name, tool_args_json,
                reason, review_data_json, approved_override_json, resume_instruction,
                execution_disposition, comments, rejection_reason, resume_status,
                resume_result_json, reviewer, created_at, updated_at, reviewed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(review_id) DO UPDATE SET
                identifier=excluded.identifier,
                task_id=excluded.task_id,
                status=excluded.status,
                tool_server=excluded.tool_server,
                tool_name=excluded.tool_name,
                tool_args_json=excluded.tool_args_json,
                reason=excluded.reason,
                review_data_json=excluded.review_data_json,
                approved_override_json=excluded.approved_override_json,
                resume_instruction=excluded.resume_instruction,
                execution_disposition=excluded.execution_disposition,
                comments=excluded.comments,
                rejection_reason=excluded.rejection_reason,
                resume_status=excluded.resume_status,
                resume_result_json=excluded.resume_result_json,
                reviewer=excluded.reviewer,
                updated_at=excluded.updated_at,
                reviewed_at=excluded.reviewed_at
            """,
            (
                record["review_id"],
                record["identifier"],
                record["task_id"],
                record["status"],
                record["tool_server"],
                record["tool_name"],
                _normalize_json_text(record["tool_args"]),
                record["reason"],
                _normalize_json_text(record["review_data"]),
                _normalize_json_text(record["approved_override"]),
                record["resume_instruction"],
                record["execution_disposition"],
                record["comments"],
                record["rejection_reason"],
                record["resume_status"],
                _normalize_json_text(record["resume_result"]),
                record["reviewer"],
                record["created_at"],
                record["updated_at"],
                record["reviewed_at"],
            ),
        )
        return record

    @classmethod
    def _append_event_conn(
        cls,
        conn: sqlite3.Connection,
        *,
        task_id: str,
        kind: str,
        source: str,
        payload: Optional[dict[str, Any]] = None,
        created_at: Optional[str] = None,
    ) -> dict[str, Any]:
        event_id = f"event-{uuid.uuid4().hex[:12]}"
        when = str(created_at or _utc_now_iso())
        conn.execute(
            """
            INSERT INTO tracker_task_events (
                event_id, task_id, kind, source, payload_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                event_id,
                task_id,
                str(kind or "").strip(),
                str(source or "").strip() or "tracker",
                _normalize_json_text(payload or {}),
                when,
            ),
        )
        return {
            "event_id": event_id,
            "task_id": task_id,
            "kind": kind,
            "source": source,
            "payload": payload or {},
            "created_at": when,
        }

    @classmethod
    def load_issue_store(
        cls,
        workdir: Optional[str] = None,
        *,
        kinds: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        kind_list = kinds or ["symphony_local_issue"]
        placeholders = ",".join("?" for _ in kind_list)
        with _LOCK, cls._reader(workdir) as conn:
            if conn is None:
                return {"issues": []}
            rows = conn.execute(
                f"""
                SELECT {_ISSUE_COLUMNS} FROM tracker_tasks
                WHERE deleted_at = '' AND kind IN ({placeholders})
                ORDER BY created_at ASC
                """,
                kind_list,
            )
            return {"issues": [cls._task_row_to_issue(_row_to_dict(row)) for row in rows]}

    @classmethod
    def get_issue(
        cls,
        *,
        task_id: str = "",
        identifier: str = "",
        workdir: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        with _LOCK:
            conn = cls._open_read(workdir)
            if conn is None:
                return None
            try:
                row = cls._get_task_row(conn, task_id, identifier)
                if not row or str(row["deleted_at"] or "").strip():
                    return None
                return cls._task_row_to_issue(row)
            finally:
                conn.close()

    @classmethod
    def issues_by_identifiers(
        cls, identifiers: Iterable[str], workdir: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        keys = tuple(dict.fromkeys(identifiers))
        if not keys:
            return []
        with _LOCK, cls._reader(workdir) as conn:
            if conn is None:
                return []
            rows = conn.execute(
                f"""
                SELECT {_ISSUE_COLUMNS} FROM json_each(?) AS requested
                CROSS JOIN tracker_tasks INDEXED BY idx_tracker_issues_identifier
                WHERE {_VISIBLE_ISSUE} AND {_ISSUE_IDENTIFIER} = requested.value
                ORDER BY created_at ASC, tracker_tasks.rowid ASC
                """,
                (_normalize_json_text(keys),),
            )
            return [cls._task_row_to_issue(_row_to_dict(row)) for row in rows]

    @classmethod
    def find_symphony_issue(
        cls, identifier: str, workdir: Optional[str] = None, *, task_id: str = "", deleted: bool = False,
    ) -> Optional[dict[str, Any]]:
        if not task_id and not identifier:
            return None
        where = ["kind = 'symphony_local_issue' AND deleted_at != ''" if deleted else _VISIBLE_ISSUE]
        params = []
        if task_id:
            where.append("task_id = ?")
            params.append(task_id)
        if identifier:
            where.append(f"{_ISSUE_IDENTIFIER} = ?")
            params.append(identifier)
        with _LOCK, cls._reader(workdir) as conn:
            if conn is None:
                return None
            row = conn.execute(
                f"""
                SELECT {_ISSUE_COLUMNS}, deleted_at FROM tracker_tasks
                WHERE {' AND '.join(where)}
                ORDER BY created_at DESC, rowid DESC LIMIT 1
                """,
                params,
            ).fetchone()
            if row is None:
                return None
            issue = cls._task_row_to_issue(_row_to_dict(row))
            if deleted:
                issue["deleted_at"] = row["deleted_at"]
            return issue

    @classmethod
    def issues_with_fingerprint(
        cls, fingerprint: str, workdir: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        with _LOCK, cls._reader(workdir) as conn:
            if conn is None:
                return []
            rows = conn.execute(
                f"""
                SELECT {_ISSUE_COLUMNS} FROM tracker_tasks
                WHERE {_VISIBLE_ISSUE} AND {_ISSUE_FINGERPRINT} = ?
                ORDER BY created_at ASC
                """,
                (fingerprint,),
            )
            return [cls._task_row_to_issue(_row_to_dict(row)) for row in rows]

    @classmethod
    def related_job_issues(
        cls, *, job_id: str = "", job_workdir: str = "", workdir: Optional[str] = None
    ) -> list[dict[str, Any]]:
        if not (job_id or job_workdir):
            return []
        with _LOCK:
            conn = cls._open_read(workdir)
            if conn is None:
                return []
            try:
                issues = []
                for field, value in ((_ISSUE_JOB_ID, job_id), (_ISSUE_WORKDIR, job_workdir)):
                    if not value:
                        continue
                    # A directory can be reused by a later attempt.
                    without_job = (
                        f"AND ({_ISSUE_JOB_ID}) = ''" if field == _ISSUE_WORKDIR and job_id else ""
                    )
                    rows = conn.execute(
                        f"""
                        SELECT {_ISSUE_COLUMNS} FROM tracker_tasks WHERE {_VISIBLE_ISSUE} AND ({field}) = ?
                        {without_job}
                        ORDER BY created_at DESC, rowid DESC
                        """,
                        (value,),
                    )
                    issues.extend(cls._task_row_to_issue(_row_to_dict(row)) for row in rows)
                return issues
            finally:
                conn.close()

    @classmethod
    def contains_task_id(cls, task_id: str, workdir: str) -> bool:
        """Check identity in a Tracker store, including deleted tasks."""
        return task_id in cls.task_ids_present([task_id], workdir)

    @classmethod
    def task_ids_present(cls, task_ids: Iterable[str], workdir: str) -> set[str]:
        ids = tuple(dict.fromkeys(task_ids))
        if not ids:
            return set()
        with _LOCK, cls._reader(workdir) as conn:
            if conn is None:
                return set()
            rows = conn.execute(
                "SELECT task.task_id FROM json_each(?) AS requested "
                "JOIN tracker_tasks AS task ON task.task_id = requested.value",
                (_normalize_json_text(ids),),
            )
            return {row["task_id"] for row in rows}

    @classmethod
    def legacy_job_issue_refs(cls, workdir: Optional[str] = None) -> list[dict[str, Any]]:
        """Read only the fields needed to locate issues with file-derived job IDs."""
        with _LOCK:
            conn = cls._open_read(workdir)
            if conn is None:
                return []
            try:
                rows = conn.execute(
                    f"""
                    SELECT task_id, workspace_json, description FROM tracker_tasks
                    WHERE {_VISIBLE_ISSUE} AND ({_ISSUE_JOB_ID}) = ''
                      AND (({_ISSUE_WORKDIR}) != '' OR instr(description, 'submit_job.input:') > 0)
                    ORDER BY created_at DESC, rowid DESC
                    """
                )
                return [
                    {
                        "id": row["task_id"],
                        "workspace": _parse_json_text(row["workspace_json"], {}),
                        "description": row["description"],
                    }
                    for row in rows
                ]
            finally:
                conn.close()

    @classmethod
    def reconcile_issue_result(
        cls,
        *,
        task_id: str,
        expected_updated_at: str,
        state: str,
        result_summary: str,
        updated_at: str,
        workdir: Optional[str] = None,
    ) -> bool:
        observation = IssueResultObservation(
            task_id=task_id, expected_updated_at=expected_updated_at, state=state,
            result_summary=result_summary, updated_at=updated_at,
        )
        return task_id in cls.reconcile_issue_results([observation], workdir)

    @classmethod
    def reconcile_issue_results(
        cls, observations: Iterable[IssueResultObservation], workdir: Optional[str] = None,
    ) -> set[str]:
        """Persist only artifact observations whose task revisions are still current."""
        updated: set[str] = set()
        with _LOCK, closing(cls._connect(workdir)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            for observation in observations:
                row = conn.execute(
                    f"""
                    UPDATE tracker_tasks SET status = :status, result_summary = :result_summary, updated_at = :updated_at
                    WHERE {_VISIBLE_ISSUE} AND task_id = :task_id AND updated_at = :expected_updated_at
                      AND status IN ('claimed', 'running', 'retrying', 'completed', 'failed')
                    """,
                    {**observation, "status": issue_state_to_tracker_status(observation["state"])},
                )
                if row.rowcount:
                    updated.add(observation["task_id"])
            if updated:
                cls._materialize_issue_store_conn(conn, workdir)
            conn.commit()
        return updated

    @classmethod
    def record_job_resubmission(
        cls,
        source_issue: dict[str, Any],
        replacement: dict[str, Any],
        *,
        event_kind: str,
        event_payload: dict[str, Any],
        workdir: str,
    ) -> Optional[dict[str, Any]]:
        """Attach an accepted Broker job without replacing unrelated Tracker rows."""
        source_id = source_issue["id"]
        replacement_id = replacement["id"]
        with _LOCK:
            conn = cls._connect(workdir)
            try:
                conn.execute("BEGIN IMMEDIATE")
                current = cls._get_existing_task(conn, task_id=source_id)
                if (
                    not current
                    or current["deleted_at"]
                    or current["kind"] != "symphony_local_issue"
                    or current["updated_at"] != source_issue["updated_at"]
                ):
                    return None

                workspace = {
                    **replacement["workspace"],
                    **{key: current["workspace"][key] for key in _WORKSPACE_OWNER_KEYS
                       if key in current["workspace"]},
                    "task_id": replacement_id,
                }
                job_ref = workspace.get("job_ref")
                if not isinstance(job_ref, dict) or job_ref.get("job_id") != workspace["job_id"]:
                    job_ref = {}
                workspace["job_ref"] = job_ref
                record = {key: value for key, value in replacement.items() if key not in _PREVIOUS_ATTEMPT_FIELDS}
                record.update(workspace=workspace, tracker_status="running")
                if replacement_id == source_id:
                    metadata = dict(current["metadata"])
                    for key in _PREVIOUS_ATTEMPT_FIELDS:
                        metadata.pop(key, None)
                    metadata["execution_started_at"] = replacement["execution_started_at"]
                    conn.execute(
                        """
                        UPDATE tracker_tasks
                        SET status = 'running', workspace_json = ?, job_ref_json = ?,
                            metadata_json = ?, result_summary = ?, error_summary = '',
                            claim_owner = '', claim_token = '', claim_expires_at = '',
                            claim_heartbeat_at = '', updated_at = ?
                        WHERE task_id = ?
                        """,
                        (
                            _normalize_json_text(workspace), _normalize_json_text(job_ref),
                            _normalize_json_text(metadata), replacement["result_summary"],
                            replacement["updated_at"], source_id,
                        ),
                    )
                else:
                    if cls._get_existing_task(conn, task_id=replacement_id, identifier=replacement["identifier"]):
                        return None
                    cls._upsert_task(conn, record)
                cls._append_event_conn(
                    conn, task_id=source_id, kind=event_kind, source="app", payload=event_payload,
                )
                cls._materialize_issue_store_conn(conn, workdir)
                conn.commit()
                row = conn.execute(
                    f"SELECT {_ISSUE_COLUMNS} FROM tracker_tasks WHERE task_id = ?", (replacement_id,)
                ).fetchone()
                return cls._task_row_to_issue(_row_to_dict(row))
            finally:
                conn.close()

    @classmethod
    def list_tasks(
        cls,
        workdir: Optional[str] = None,
        *,
        kind: Optional[str] = None,
        status: Optional[str] = None,
        channel: Optional[str] = None,
        include_deleted: bool = False,
        limit: Optional[int] = None,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        with _LOCK:
            conn = cls._open_read(workdir)
            if conn is None:
                return []
            try:
                where: list[str] = []
                params: list[Any] = []
                if not include_deleted:
                    where.append("deleted_at = ''")
                if kind:
                    where.append("kind = ?")
                    params.append(str(kind).strip())
                if status:
                    where.append("LOWER(status) = ?")
                    params.append(str(status).strip().lower())
                if channel:
                    where.append("LOWER(execution_channel) = ?")
                    params.append(str(channel).strip().lower())
                sql = "SELECT * FROM tracker_tasks"
                if where:
                    sql += " WHERE " + " AND ".join(where)
                sql += " ORDER BY created_at ASC"
                if limit is not None:
                    sql += f" LIMIT {max(1, int(limit))}"
                    if int(offset or 0) > 0:
                        sql += f" OFFSET {max(0, int(offset))}"
                rows = conn.execute(sql, params).fetchall()
                return [cls._task_row_to_task(_row_to_dict(row)) for row in rows]
            finally:
                conn.close()

    @classmethod
    def session_job_rows(cls, workdir: str, workspaces: dict[str, str], *,
                         tenant_id: str, user_id: str) -> tuple[list, list]:
        """One read snapshot for a workspace. No arguments, result bodies or tracker claims."""
        if not tenant_id or not user_id or not workspaces:
            return [], []
        ids = _normalize_json_text(workspaces)
        identity = ("session_id", "tenant_id", "user_id", "workspace_id", "workspace_generation", "private_site")

        def fields(column, prefix, *names):
            # All SQL names and paths below are internal constants. Keep large
            # private payloads inside SQLite even when inspecting a long history.
            return "json_object(" + ",".join(
                f"'{name}',json_extract({column},'$.{prefix}{name}')" for name in names) + ")"

        with cls._reader(workdir) as conn:
            if conn is None:
                return [], []
            conn.execute("BEGIN")
            scope = task_runtime_db._scope_id(conn, str(task_runtime_db.workspace_path(workdir)))
            records = conn.execute(f"""
                SELECT r.session_id, r.runtime_id, r.tracker_task_id, r.status, r.updated_at,
                       json_extract(payload,'$.external_id') AS identifier,
                       json_extract(payload,'$.tool_name') AS tool_name,
                       json_extract(payload,'$.phase') AS phase,
                       {fields("payload", "metadata.", *identity, "identifier", "job_id", "target_server",
                               "server_name", "target_tool", "site_execution")} AS metadata,
                       {fields("payload", "metadata.owner.", *identity)} AS owner,
                       {fields("payload", "metadata.submit_input.", *identity)} AS submit,
                       {fields("payload", "metadata.submit_input.workspace.", *identity)} AS workspace,
                       EXISTS(SELECT 1 FROM tracker_tasks t
                              WHERE t.identifier=json_extract(r.payload,'$.external_id')) AS tracked
                FROM json_each(?) s JOIN task_runtime_records r ON r.session_id=s.key AND r.workspace_id=s.value
                WHERE r.scope_id=? AND r.runtime_kind='mcp_job' AND r.tenant_id=? AND r.user_id=?
                  AND payload IS NOT NULL AND json_extract(payload,'$.session_id')=r.session_id
                  AND json_extract(payload,'$.runtime_kind')=r.runtime_kind
                  AND json_extract(payload,'$.runtime_id')=r.runtime_id
                  AND json_extract(payload,'$.tracker_task_id') IS r.tracker_task_id
                """, (ids, scope, tenant_id, user_id)).fetchall()
            tasks = conn.execute(
                f"""SELECT task_id, identifier, session_id, status, tool_server, tool_name, created_at, updated_at,
                           {fields("workspace_json", "", *identity, "tool", "task_type", "job_id")} AS workspace,
                           {fields("workspace_json", "owner.", *identity)} AS owner,
                           {fields("submit_input_json", "workspace.", *identity)} AS submitted,
                           {fields("job_ref_json", "", *identity, "job_id", "id")} AS job_ref
                    FROM tracker_tasks WHERE {_VISIBLE_ISSUE}
                    AND session_id IN (SELECT key FROM json_each(?))
                    AND json_extract(workspace_json, '$.tenant_id')=?
                    AND json_extract(workspace_json, '$.user_id')=?""", (ids, tenant_id, user_id),
            ).fetchall()
            return records, tasks

    @classmethod
    def watcher_recovery_tasks(
        cls, workdir: Optional[str] = None, *, registered: Iterable[str],
    ) -> list[dict[str, Any]]:
        """Load candidates for chat/Run recovery in creation order."""
        with _LOCK, cls._reader(workdir) as conn:
            if conn is None:
                return []
            rows = conn.execute(
                f"""
                SELECT task_id, identifier, status, tool_server, tool_name, session_id, parent_session_id,
                       workspace_json, resume_data_json, metadata_json, job_ref_json
                FROM tracker_tasks INDEXED BY idx_tracker_watcher_recovery
                WHERE {_VISIBLE_ISSUE} AND ({_WATCHER_RECOVERY_CANDIDATE})
                  AND {_ISSUE_IDENTIFIER} NOT IN (SELECT value FROM json_each(?))
                ORDER BY created_at ASC, rowid ASC
                """,
                (_normalize_json_text(tuple(registered)),),
            )
            return [cls._task_row_to_task(_row_to_dict(row)) for row in rows]

    @classmethod
    def remote_recovery_task_leases(
        cls, workdir: Optional[str] = None,
    ) -> list[tuple[str, str]]:
        """List candidate IDs and any execution lease that must expire first."""
        with _LOCK, cls._reader(workdir) as conn:
            if conn is None:
                return []
            rows = conn.execute(
                f"""
                SELECT task_id, CASE WHEN ({_REMOTE_RECOVERY_WITHOUT_LEASE_CHECK})
                    THEN '' ELSE claim_expires_at END
                FROM tracker_tasks INDEXED BY idx_tracker_remote_recovery
                WHERE {_VISIBLE_ISSUE} AND ({_REMOTE_RECOVERY_CANDIDATE})
                ORDER BY created_at ASC, rowid ASC
                """,
            )
            return [(task_id, lease) for task_id, lease in rows]

    @classmethod
    def workflow_termination_candidates(
        cls, workdir: Optional[str] = None, *, refs: set[str], worker_ids: set[str],
    ) -> list[dict[str, Any]]:
        """Read only the task fields needed to match and authorize workflow cleanup."""
        filters = []
        if refs:
            filters.extend((
                "task_id IN (SELECT value FROM refs)",
                "identifier IN (SELECT value FROM refs)",
                _json_reference_candidate("job_ref_json", "$.job_id", "refs"),
            ))
        if worker_ids:
            filters.extend((
                "session_id IN (SELECT value FROM workers)",
                "parent_session_id IN (SELECT value FROM workers)",
                _json_reference_candidate("workspace_json", "$.session_id", "workers"),
            ))
        if not filters:
            return []
        with _LOCK, cls._reader(workdir) as conn:
            if conn is None:
                return []
            rows = conn.execute(
                f"""
                WITH refs AS (SELECT value FROM json_each(?)),
                     workers AS (SELECT value FROM json_each(?))
                SELECT task_id, identifier, status, session_id, parent_session_id,
                       workspace_json, job_ref_json
                FROM tracker_tasks
                WHERE {_VISIBLE_ISSUE} AND ({" OR ".join(filters)})
                ORDER BY created_at ASC, rowid ASC
                """,
                (_normalize_json_text(sorted(refs)), _normalize_json_text(sorted(worker_ids))),
            )
            return [cls._task_row_to_task(_row_to_dict(row)) for row in rows]

    @classmethod
    def find_task_by_job_id(
        cls, job_id: str, workdir: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """Return the newest active record for a workspace or receipt job reference."""
        if not job_id:
            return None
        branches = " UNION ".join(
            f"SELECT rowid FROM tracker_tasks INDEXED BY {index} "
            f"WHERE deleted_at = '' AND ({key}) IS NOT NULL AND ({key}) IN (?, 'legacy')"
            for index, key in _TASK_JOB_INDEXES
        )
        with _LOCK, cls._reader(workdir) as conn:
            if conn is None:
                return None
            rows = conn.execute(
                f"""
                WITH matching_rows AS ({branches})
                SELECT tasks.* FROM matching_rows JOIN tracker_tasks AS tasks
                      ON tasks.rowid = matching_rows.rowid
                ORDER BY tasks.created_at DESC, tasks.rowid DESC
                """,
                tuple(f"job:{job_id}" for _ in _TASK_JOB_INDEXES),
            )
            for row in rows:
                workspace = _parse_json_text(row["workspace_json"], {})
                receipt = _parse_json_text(row["job_ref_json"], {})
                if job_id in {str(workspace.get("job_id") or "").strip(), str(receipt.get("job_id") or "").strip()}:
                    return cls._task_row_to_task(_row_to_dict(row))
        return None

    @classmethod
    def tasks_for_plan(
        cls, plan_id: str, workdir: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        """Read undeleted tasks linked to a plan, in creation order."""
        if not plan_id:
            return []
        # This read runs with the plan file locked. Its dedicated SQLite
        # connection avoids taking the Tracker lock in reverse order.
        with cls._reader(workdir) as conn:
            if conn is None:
                return []
            rows = conn.execute(
                f"""
                SELECT task_id, identifier, session_id, status, workspace_json, metadata_json, job_ref_json,
                       result_summary, error_summary
                FROM tracker_tasks INDEXED BY idx_tracker_task_plan
                WHERE deleted_at = '' AND ({_TASK_PLAN_KEY}) IS NOT NULL
                  AND ({_TASK_PLAN_KEY}) IN (?, 'legacy')
                ORDER BY created_at ASC, rowid ASC
                """,
                (f"plan:{plan_id}",),
            )
            related = []
            for row in rows:
                task = cls._task_row_to_task(_row_to_dict(row))
                if str(task_orchestration(task).get("plan_id") or "").strip() == plan_id:
                    related.append(task)
            return related

    @classmethod
    def get_task(
        cls,
        *,
        task_id: str = "",
        identifier: str = "",
        workdir: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        with _LOCK:
            conn = cls._open_read(workdir)
            if conn is None:
                return None
            try:
                row = cls._get_task_row(conn, task_id, identifier)
                if not row or str(row.get("deleted_at", "") or "").strip():
                    return None
                return cls._task_row_to_task(row)
            finally:
                conn.close()

    @classmethod
    def upsert_issue(
        cls,
        issue: dict[str, Any],
        workdir: Optional[str] = None,
        *,
        source: str = "app",
        append_event: bool = True,
    ) -> dict[str, Any]:
        with _LOCK:
            conn = cls._connect(workdir)
            try:
                conn.execute("BEGIN IMMEDIATE")
                task = cls._upsert_task(conn, issue, source=source, append_event=append_event)
                cls._materialize_issue_store_conn(conn, workdir, kind=str(task.get("kind", "") or "symphony_local_issue"))
                conn.commit()
                row = conn.execute(
                    f"SELECT {_ISSUE_COLUMNS} FROM tracker_tasks WHERE task_id = ?", (task["task_id"],)
                ).fetchone()
                return cls._task_row_to_issue(_row_to_dict(row))
            finally:
                conn.close()

    @classmethod
    def edit_issue(
        cls, task_id: str, *, title: str | None = None, description: str | None = None,
        labels: list[str] | None = None, state: str | None = None, expected_updated_at: str = "",
        workdir: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        with _LOCK, closing(cls._connect(workdir)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = cls._get_task_row(conn, task_id)
            if not row or row["deleted_at"] or row["kind"] != "symphony_local_issue":
                return None
            status = row["status"]
            if state is not None:
                if row["updated_at"] != expected_updated_at:
                    raise TrackerIssueConflict("任务状态已变化，请刷新后重试。")
                requested_status = issue_state_to_tracker_status(state)
                if requested_status != "queued" or state.lower() in {"todo", "queued"}:
                    status = _preserve_terminal_status(status, requested_status, requested_status)

            fields = {
                "title": title if title is not None else row["title"],
                "description": description if description is not None else row["description"],
                "labels_json": _normalize_json_text(labels) if labels is not None else row["labels_json"],
                "submit_input_json": row["submit_input_json"],
                "tool_server": row["tool_server"],
                "tool_name": row["tool_name"],
                "status": status,
                "updated_at": _utc_now_iso(),
            }
            if description is not None:
                submit_input = submit_input_from_description(description)
                server, tool = cls._derive_issue_tools(submit_input, _parse_json_text(row["workspace_json"], {}))
                fields["tool_server"] = row["tool_server"] or server
                fields["tool_name"] = row["tool_name"] or tool
                if submit_input:
                    fields["submit_input_json"] = _normalize_json_text(submit_input)
            conn.execute(
                """
                UPDATE tracker_tasks SET title = :title, description = :description, labels_json = :labels_json,
                    submit_input_json = :submit_input_json, tool_server = :tool_server, tool_name = :tool_name,
                    status = :status, updated_at = :updated_at
                WHERE task_id = :task_id
                """,
                {**fields, "task_id": task_id},
            )
            if status != row["status"]:
                cls._append_event_conn(
                    conn, task_id=task_id, kind={"queued": "queued", "running": "started"}.get(status, status),
                    source="app", payload={
                        "identifier": row["identifier"],
                        "previous_state": tracker_status_to_issue_state(row["status"]),
                        "next_state": tracker_status_to_issue_state(status),
                    },
                )
            cls._materialize_issue_store_conn(conn, workdir)
            conn.commit()
            return cls._task_row_to_issue({**row, **fields})

    @classmethod
    def record_issue_resume(
        cls, issue: dict[str, Any], metadata_patch: dict[str, Any], workdir: Optional[str] = None,
    ) -> bool:
        """Record continuation metadata in SQLite while the observed issue is current."""
        with _LOCK, closing(cls._connect(workdir)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                f"""
                SELECT status, metadata_json FROM tracker_tasks
                WHERE task_id = ? AND {_VISIBLE_ISSUE} AND updated_at = ?
                """,
                (issue["id"], issue["updated_at"]),
            ).fetchone()
            if row is None or row["status"] not in _TASK_TERMINAL_STATUSES:
                return False
            metadata = _parse_json_text(row["metadata_json"], {})
            if any(metadata.get(key) != issue.get(key) for key in _AUTO_RESUME_FIELDS):
                return False
            metadata.update(metadata_patch)
            conn.execute(
                "UPDATE tracker_tasks SET metadata_json = ? WHERE task_id = ?",
                (_normalize_json_text(metadata), issue["id"]),
            )
            conn.commit()
            return True

    @classmethod
    def delete_issue(
        cls,
        *,
        task_id: str = "",
        identifier: str = "",
        workdir: Optional[str] = None,
        forget_unresolved_submission: bool = False,
        require_terminal: bool = False,
    ) -> Optional[dict[str, Any]]:
        with _LOCK:
            conn = cls._connect(workdir)
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = cls._get_task_row(conn, task_id, identifier)
                if not row:
                    return None
                issue = cls._task_row_to_issue(row)
                if str(row["deleted_at"] or "").strip():
                    return issue
                if require_terminal and row["status"] not in _TASK_TERMINAL_STATUSES:
                    raise TrackerIssueConflict("任务已不处于终态，请刷新后重试。")
                if forget_unresolved_submission:
                    workspace = _parse_json_text(row["workspace_json"], {})
                    references = [_parse_json_text(row["job_ref_json"], {}), workspace.get("job_ref") or {}, workspace]
                    if (workspace.get("recovery", {}).get("state") != "submission_unknown"
                            or any(str(ref.get("job_id") or ref.get("process_id") or "").strip() for ref in references)):
                        raise ValueError("任务状态已变化或已有远程编号，请刷新后使用正常停止／删除流程。")
                    expires = str(row["claim_expires_at"] or "").strip()
                    if expires:
                        try:
                            expiry = datetime.fromisoformat(expires.replace("Z", "+00:00"))
                            active = expiry.replace(tzinfo=expiry.tzinfo or timezone.utc) > datetime.now(timezone.utc)
                        except (TypeError, ValueError):
                            active = True
                        if active:
                            raise ValueError("提交执行器仍持有任务，请等待提交结束后再删除本地记录。")
                now_iso = _utc_now_iso()
                conn.execute(
                    """
                    UPDATE tracker_tasks
                    SET status = ?, claim_owner = '', claim_token = '',
                        claim_expires_at = '', claim_heartbeat_at = '',
                        updated_at = ?, deleted_at = ?
                    WHERE task_id = ?
                    """,
                    (row["status"] if forget_unresolved_submission else "cancelled", now_iso, now_iso, issue["id"]),
                )
                cls._append_event_conn(
                    conn,
                    task_id=str(issue["id"] or ""),
                    kind="deleted",
                    source="app",
                    payload={"identifier": str(issue.get("identifier", "") or ""),
                             "local_only": forget_unresolved_submission},
                )
                cls._materialize_issue_store_conn(conn, workdir)
                conn.commit()
                return issue
            finally:
                conn.close()

    @classmethod
    def load_review_store(
        cls,
        workdir: Optional[str] = None,
        *,
        status: Optional[str] = None,
        task_id: str = "",
        tool_server: str = "",
        tool_name: str = "",
    ) -> dict[str, Any]:
        with _LOCK:
            conn = cls._open_read(workdir)
            if conn is None:
                return {"reviews": [], "history": []}
            try:
                where = []
                params: list[Any] = []
                if status:
                    where.append("LOWER(status) = ?")
                    params.append(str(status).strip().lower())
                links = []
                if task_id:
                    links.append("task_id = ?")
                    params.append(task_id)
                if tool_server and tool_name:
                    links.append("(LOWER(trim(tool_server)) = ? AND trim(tool_name) = ?)")
                    params.extend((tool_server.lower(), tool_name))
                if links:
                    where.append(f"({' OR '.join(links)})")
                sql = "SELECT * FROM tracker_reviews"
                if where:
                    sql += " WHERE " + " AND ".join(where)
                sql += " ORDER BY created_at ASC"
                rows = conn.execute(sql, params).fetchall()
                reviews = [cls._review_row_to_review(_row_to_dict(row)) for row in rows]
                return {"reviews": reviews, "history": []}
            finally:
                conn.close()

    @classmethod
    def get_review(
        cls,
        *,
        review_id: str = "",
        identifier: str = "",
        workdir: Optional[str] = None,
        match_all: bool = False,
    ) -> Optional[dict[str, Any]]:
        with _LOCK, cls._reader(workdir) as conn:
            if conn is None:
                return None
            row = cls._get_review_row(conn, review_id, identifier)
            if not row or (match_all and (
                (review_id and row["review_id"] != review_id) or (identifier and row["identifier"] != identifier)
            )):
                return None
            return cls._review_row_to_review(row)

    @classmethod
    def create_review(
        cls, review: dict[str, Any], workdir: Optional[str] = None,
    ) -> tuple[dict[str, Any], bool]:
        """Create a review once, preserving any decision already recorded for its identity."""
        with _LOCK, closing(cls._connect(workdir)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = cls._get_review_row(conn, str(review.get("id") or ""), str(review.get("identifier") or ""))
            if row:
                return cls._review_row_to_review(row), False
            record = cls._upsert_review(conn, review)
            row = cls._get_review_row(conn, record["review_id"])
            conn.commit()
            return cls._review_row_to_review(row), True

    @classmethod
    def patch_review(
        cls, review_id: str, changes: dict[str, Any], *, expected_updated_at: str, workdir: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """Apply a decision or continuation update while the observed review is current."""
        values = {}
        for key, value in changes.items():
            column = _REVIEW_PATCH_COLUMNS[key]
            values[column] = _normalize_json_text(value or {}) if column.endswith("_json") else str(value or "")
        values["updated_at"] = _utc_now_iso()
        assignments = ", ".join(f"{column} = :{column}" for column in values)
        with _LOCK, closing(cls._connect(workdir)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            updated = conn.execute(
                f"UPDATE tracker_reviews SET {assignments} "
                "WHERE review_id = :review_id AND updated_at = :expected_updated_at",
                {**values, "review_id": review_id, "expected_updated_at": expected_updated_at},
            ).rowcount
            row = cls._get_review_row(conn, review_id) if updated else None
            conn.commit()
            return cls._review_row_to_review(row) if row else None

    @classmethod
    def upsert_review(
        cls,
        review: dict[str, Any],
        workdir: Optional[str] = None,
    ) -> dict[str, Any]:
        with _LOCK:
            conn = cls._connect(workdir)
            try:
                conn.execute("BEGIN IMMEDIATE")
                record = cls._upsert_review(conn, review)
                row = cls._get_review_row(conn, record["review_id"])
                conn.commit()
                return cls._review_row_to_review(row)
            finally:
                conn.close()

    @classmethod
    def delete_review(
        cls,
        *,
        review_id: str = "",
        identifier: str = "",
        workdir: Optional[str] = None,
        expected_updated_at: str | None = None,
    ) -> Optional[dict[str, Any]]:
        with _LOCK, closing(cls._connect(workdir)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = cls._get_review_row(conn, review_id, identifier)
            if not row or (expected_updated_at is not None and row["updated_at"] != expected_updated_at):
                return None
            conn.execute("DELETE FROM tracker_reviews WHERE review_id = ?", (row["review_id"],))
            conn.commit()
            return cls._review_row_to_review(row)

    @classmethod
    def list_task_events(cls, task_id: str, workdir: Optional[str] = None) -> list[dict[str, Any]]:
        return cls.list_task_events_by_id([task_id], workdir).get(task_id, [])

    @classmethod
    def list_task_events_by_id(
        cls, task_ids: Iterable[str], workdir: Optional[str] = None,
    ) -> dict[str, list[dict[str, Any]]]:
        ids = tuple(dict.fromkeys(task_ids))
        if not ids:
            return {}
        events: dict[str, list[dict[str, Any]]] = {}
        with _LOCK, cls._reader(workdir) as conn:
            if conn is None:
                return {}
            rows = conn.execute(
                """
                SELECT event.* FROM json_each(?) AS requested
                JOIN tracker_task_events AS event ON event.task_id = requested.value
                ORDER BY event.task_id, event.created_at, event.rowid
                """,
                (_normalize_json_text(ids),),
            )
            for row in rows:
                task_id = str(row["task_id"] or "")
                events.setdefault(task_id, []).append({
                    "event_id": str(row["event_id"] or ""),
                    "task_id": task_id,
                    "kind": str(row["kind"] or ""),
                    "source": str(row["source"] or ""),
                    "payload": _parse_json_text(row["payload_json"], {}),
                    "created_at": str(row["created_at"] or ""),
                })
        return events

    @classmethod
    def append_event(
        cls,
        *,
        task_id: str,
        kind: str,
        source: str,
        payload: Optional[dict[str, Any]] = None,
        workdir: Optional[str] = None,
    ) -> dict[str, Any]:
        with _LOCK:
            conn = cls._connect(workdir)
            try:
                event = cls._append_event_conn(conn, task_id=task_id, kind=kind, source=source, payload=payload)
                conn.commit()
                return event
            finally:
                conn.close()

    @classmethod
    def request_cancellation(
        cls, *, task_id: str, workdir: Optional[str] = None, reject_terminal: bool = False,
        expected_owner: Optional[dict[str, str]] = None,
        expected_task: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """Persist intent before I/O, atomically fencing a never-claimed submission."""
        with _LOCK:
            conn = cls._connect(workdir)
            try:
                conn.execute("BEGIN IMMEDIATE")
                task = cls._get_existing_task(conn, task_id=task_id)
                if not task or task.get("deleted_at"):
                    raise ValueError("task not found")
                workspace = task["workspace"]
                if expected_owner is not None and any(
                    str(workspace.get(key) or "") != expected_owner[key] for key in _WORKSPACE_SCOPE_KEYS
                ):
                    raise TrackerIssueConflict("关联任务所有权尚待核对")
                if expected_task is not None and (
                    any(task.get(k) != expected_task.get(k) for k in
                        ("task_id", "session_id", "identifier", "job_ref", "created_at", "updated_at", "status"))
                    or any(workspace.get(k) != expected_task["workspace"].get(k)
                           for k in ("workspace_generation", "job_id", "attempt", "cancellation"))
                ):
                    raise TrackerIssueConflict("计算任务有更新，请重新核对")
                if task.get("execution_channel") == "research":
                    raise TrackerIssueConflict("请从原研究问题撤回本次批准或申请取消")
                cancellation = dict(workspace.get("cancellation") or {})
                status = task["status"]
                if reject_terminal and status in _TASK_TERMINAL_STATUSES:
                    raise TrackerIssueConflict(
                        f"任务已经处于终态 {tracker_status_to_issue_state(status)}，取消请求未生效。"
                    )
                if status not in _TASK_TERMINAL_STATUSES:
                    cancellation.setdefault("request_id", uuid.uuid4().hex)
                    cancellation.setdefault("requested_at", _utc_now_iso())
                    cancellation["state"] = "pending"
                    if status == "queued" and not task.get("claim_owner") and not task.get("job_ref") and not workspace.get("job_id") and not task["metadata"].get("execution_pid"):
                        status = "cancelled"
                        cancellation["state"] = "confirmed"
                    workspace["cancellation"] = cancellation
                    # Repeated clicks keep an in-flight recovery lease intact.
                    recovery = dict(workspace.get("recovery") or {})
                    recovery["next_retry_at"] = 0
                    workspace["recovery"] = recovery
                    conn.execute("UPDATE tracker_tasks SET status=?, workspace_json=?, updated_at=? WHERE task_id=?", (status, _normalize_json_text(workspace), _utc_now_iso(), task_id))
                    cls._append_event_conn(conn, task_id=task_id, kind="cancel_requested", source="app", payload={"request_id": cancellation["request_id"]})
                    cls._materialize_issue_store_conn(conn, workdir)
                conn.commit()
                row = conn.execute("SELECT * FROM tracker_tasks WHERE task_id=?", (task_id,)).fetchone()
                return cls._task_row_to_task(_row_to_dict(row))
            finally:
                conn.close()

    @classmethod
    def claim_recovery(cls, *, task_id: str, now: float, workdir: Optional[str] = None) -> Optional[dict[str, Any]]:
        """Short SQLite lease shared by HTTP cancellation and background recovery."""
        with _LOCK, closing(cls._connect(workdir)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = cls._get_task_row(conn, task_id=task_id)
            if not row or row.get("deleted_at") or row.get("execution_channel") == "research":
                return None
            workspace = _parse_json_text(row["workspace_json"], {})
            job_ref = _parse_json_text(row["job_ref_json"], {})
            if not isinstance(workspace, dict):
                workspace = {}
            candidate = {
                "workspace": workspace, "job_ref": job_ref if isinstance(job_ref, dict) else {},
                "status": row["status"], "claim_expires_at": row["claim_expires_at"],
            }
            if not remote_task_needs_recovery(candidate, now):
                return None
            recovery = dict(workspace.get("recovery") or {})
            if max(float(recovery.get("lease_until") or 0), float(recovery.get("next_retry_at") or 0)) > now:
                return None
            recovery.update(lease_until=now + 90, attempt=int(recovery.get("attempt") or 0) + 1)
            workspace["recovery"] = recovery
            row["workspace_json"] = _normalize_json_text(workspace)
            conn.execute("UPDATE tracker_tasks SET workspace_json=? WHERE task_id=?", (row["workspace_json"], task_id))
            conn.commit()
            return cls._task_row_to_task(row)

    @classmethod
    def cancel_unclaimed(cls, *, task_id: str, workdir: Optional[str] = None) -> bool:
        """Serialize cancellation with claiming: only never-claimed jobs are safe locally."""
        with _LOCK:
            conn = cls._connect(workdir)
            try:
                conn.execute("BEGIN IMMEDIATE")
                task = cls._get_existing_task(conn, task_id=task_id)
                if (not task or task.get("execution_channel") == "research" or task.get("status") != "queued" or task.get("claim_owner")
                        or task.get("job_ref") or task.get("workspace", {}).get("job_id")
                        or task.get("metadata", {}).get("execution_pid")):
                    conn.commit()
                    return False
                conn.execute("UPDATE tracker_tasks SET status='cancelled', updated_at=? WHERE task_id=?", (_utc_now_iso(), task_id))
                cls._append_event_conn(conn, task_id=task_id, kind="cancelled", source="app", payload={"reason": "cancelled_before_claim"})
                cls._materialize_issue_store_conn(conn, workdir)
                conn.commit()
                return True
            finally:
                conn.close()

    @classmethod
    def patch_task(
        cls,
        *,
        task_id: str = "",
        identifier: str = "",
        status: str = "",
        workspace_patch: Optional[dict[str, Any]] = None,
        metadata_patch: Optional[dict[str, Any]] = None,
        result_summary: str = "",
        error_summary: str = "",
        event_kind: str = "updated",
        source: str = "system",
        workdir: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """Patch task control-plane fields without requiring a worker lease."""

        normalized_status = str(status or "").strip().lower()
        if normalized_status and normalized_status not in _TASK_STATUSES:
            raise ValueError("invalid task status")

        now_iso = _utc_now_iso()
        with _LOCK:
            conn = cls._connect(workdir)
            try:
                conn.execute("BEGIN IMMEDIATE")
                existing = cls._get_existing_task(
                    conn,
                    task_id=str(task_id or "").strip(),
                    identifier=str(identifier or "").strip(),
                )
                if not existing:
                    conn.commit()
                    return None

                current_status = str(existing.get("status", "") or "").strip().lower()
                next_status = normalized_status or current_status
                if current_status in _TASK_TERMINAL_STATUSES and normalized_status not in _TASK_TERMINAL_STATUSES:
                    next_status = current_status

                workspace = (
                    dict(existing.get("workspace"))
                    if isinstance(existing.get("workspace"), dict)
                    else {}
                )
                if isinstance(workspace_patch, dict) and workspace_patch:
                    workspace = _merge_workspace(workspace, workspace_patch)

                metadata = (
                    dict(existing.get("metadata"))
                    if isinstance(existing.get("metadata"), dict)
                    else {}
                )
                if isinstance(metadata_patch, dict) and metadata_patch:
                    metadata.update(metadata_patch)

                conn.execute(
                    """
                    UPDATE tracker_tasks
                    SET status = ?,
                        workspace_json = ?,
                        result_summary = ?,
                        error_summary = ?,
                        metadata_json = ?,
                        updated_at = ?
                    WHERE task_id = ?
                    """,
                    (
                        next_status,
                        _normalize_json_text(workspace),
                        result_summary or str(existing.get("result_summary", "") or ""),
                        error_summary or str(existing.get("error_summary", "") or ""),
                        _normalize_json_text(metadata),
                        now_iso,
                        str(existing.get("task_id", "") or ""),
                    ),
                )
                cls._append_event_conn(
                    conn,
                    task_id=str(existing.get("task_id", "") or ""),
                    kind=str(event_kind or "updated").strip() or "updated",
                    source=source,
                    payload={
                        "identifier": str(existing.get("identifier", "") or identifier or ""),
                        "status": next_status,
                        "workspace_patch": workspace_patch if isinstance(workspace_patch, dict) else {},
                        "metadata_patch": metadata_patch if isinstance(metadata_patch, dict) else {},
                    },
                )
                cls._materialize_issue_store_conn(
                    conn,
                    workdir,
                    kind=str(existing.get("kind", "") or "symphony_local_issue"),
                )
                conn.commit()
                row = conn.execute(
                    "SELECT * FROM tracker_tasks WHERE task_id = ?",
                    (str(existing.get("task_id", "") or ""),),
                ).fetchone()
                updated = cls._task_row_to_task(_row_to_dict(row))
            finally:
                conn.close()
        _reconcile_orchestration_task(updated, workdir)
        return updated

    @classmethod
    def record_result(
        cls,
        *,
        task_id: str = "",
        identifier: str = "",
        status: str,
        source: str = "system",
        result_summary: str = "",
        error_summary: str = "",
        workspace_patch: Optional[dict[str, Any]] = None,
        job_ref: Optional[dict[str, Any]] = None,
        metadata_patch: Optional[dict[str, Any]] = None,
        workdir: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """Record an externally observed task result without requiring a worker lease.

        Bridge/Symphony workers normally finish tasks with a claim token. The
        async watcher is a reconciliation process: it may see final output after
        the worker lease has expired or after process restart, so it needs a
        claim-free, idempotent way to enrich the authoritative tracker record.
        """

        normalized_status = str(status or "").strip().lower()
        if normalized_status not in _TASK_STATUSES:
            raise ValueError("invalid result status")

        now_iso = _utc_now_iso()
        with _LOCK:
            conn = cls._connect(workdir)
            try:
                conn.execute("BEGIN IMMEDIATE")
                existing = cls._get_existing_task(
                    conn,
                    task_id=str(task_id or "").strip(),
                    identifier=str(identifier or "").strip(),
                )
                if not existing:
                    conn.commit()
                    return None

                current_status = str(existing.get("status", "") or "").strip().lower()
                next_status = normalized_status
                if current_status in _TASK_TERMINAL_STATUSES and normalized_status not in _TASK_TERMINAL_STATUSES:
                    next_status = current_status

                workspace = (
                    dict(existing.get("workspace"))
                    if isinstance(existing.get("workspace"), dict)
                    else {}
                )
                existing_job_ref = (
                    dict(existing.get("job_ref"))
                    if isinstance(existing.get("job_ref"), dict)
                    else {}
                )
                previous_id = existing_job_ref.get("job_id") or workspace.get("job_id")
                incoming_id = job_ref.get("job_id") if isinstance(job_ref, dict) else None
                if not incoming_id and isinstance(workspace_patch, dict):
                    incoming_id = workspace_patch.get("job_id")
                same_terminal = (
                    current_status in _TASK_TERMINAL_STATUSES and current_status == next_status
                    and not (previous_id and incoming_id and previous_id != incoming_id)
                )
                if isinstance(workspace_patch, dict) and workspace_patch:
                    # Reopening a desktop can deliver the result minutes after
                    # the worker finished. Enrichment must not retime the job.
                    if same_terminal:
                        workspace_patch = {key: value for key, value in workspace_patch.items()
                                           if key not in ("completed_at", "cancelled_at", "failed_at")
                                           or not workspace.get(key)}
                    workspace = _merge_workspace(workspace, workspace_patch)

                if isinstance(job_ref, dict) and job_ref:
                    next_job_ref = {**existing_job_ref, **job_ref}
                else:
                    next_job_ref = existing_job_ref
                if next_job_ref:
                    workspace["job_ref"] = dict(next_job_ref)

                metadata = (
                    dict(existing.get("metadata"))
                    if isinstance(existing.get("metadata"), dict)
                    else {}
                )
                if isinstance(metadata_patch, dict) and metadata_patch:
                    metadata.update(metadata_patch)

                conn.execute(
                    """
                    UPDATE tracker_tasks
                    SET status = ?,
                        workspace_json = ?,
                        job_ref_json = ?,
                        result_summary = ?,
                        error_summary = ?,
                        metadata_json = ?,
                        claim_owner = CASE
                            WHEN ? IN ('completed', 'failed', 'cancelled', 'duplicate') THEN ''
                            ELSE claim_owner
                        END,
                        claim_token = CASE
                            WHEN ? IN ('completed', 'failed', 'cancelled', 'duplicate') THEN ''
                            ELSE claim_token
                        END,
                        claim_expires_at = CASE
                            WHEN ? IN ('completed', 'failed', 'cancelled', 'duplicate') THEN ''
                            ELSE claim_expires_at
                        END,
                        claim_heartbeat_at = CASE
                            WHEN ? IN ('completed', 'failed', 'cancelled', 'duplicate') THEN ''
                            ELSE claim_heartbeat_at
                        END,
                        updated_at = ?
                    WHERE task_id = ?
                    """,
                    (
                        next_status,
                        _normalize_json_text(workspace),
                        _normalize_json_text(next_job_ref),
                        result_summary or str(existing.get("result_summary", "") or ""),
                        error_summary or str(existing.get("error_summary", "") or ""),
                        _normalize_json_text(metadata),
                        next_status,
                        next_status,
                        next_status,
                        next_status,
                        now_iso,
                        str(existing.get("task_id", "") or ""),
                    ),
                )
                # Preserve reconciliation evidence without generating a
                # second terminal transition, notification or timeline entry.
                event_kind = (
                    next_status if next_status in _TASK_TERMINAL_STATUSES and not same_terminal else "updated"
                )
                cls._append_event_conn(
                    conn,
                    task_id=str(existing.get("task_id", "") or ""),
                    kind=event_kind,
                    source=source,
                    payload={
                        "identifier": str(existing.get("identifier", "") or identifier or ""),
                        "status": next_status,
                        "result_summary": result_summary,
                        "error_summary": error_summary,
                        "job_ref": next_job_ref,
                        "metadata_patch": metadata_patch if isinstance(metadata_patch, dict) else {},
                    },
                )
                cls._materialize_issue_store_conn(
                    conn,
                    workdir,
                    kind=str(existing.get("kind", "") or "symphony_local_issue"),
                )
                conn.commit()
                row = conn.execute(
                    "SELECT * FROM tracker_tasks WHERE task_id = ?",
                    (str(existing.get("task_id", "") or ""),),
                ).fetchone()
                updated = cls._task_row_to_task(_row_to_dict(row))
            finally:
                conn.close()
        _reconcile_orchestration_task(updated, workdir)
        return updated

    @classmethod
    def claim_next(
        cls,
        *,
        worker_id: str,
        channel: str,
        lease_seconds: int,
        allowed_servers: list[str],
        workdir: Optional[str] = None,
        local_job_protocol: bool = False,
    ) -> Optional[dict[str, Any]]:
        normalized_channel = str(channel or "").strip().lower()
        if normalized_channel not in {"bridge", "symphony"}:
            raise ValueError("channel must be bridge or symphony")
        allow_all = not allowed_servers
        allowed = [str(item or "").strip().lower() for item in allowed_servers if str(item or "").strip()]
        now = datetime.now(timezone.utc)
        now_iso = now.isoformat()
        lease_until = (now + timedelta(seconds=max(10, int(lease_seconds or 30)))).isoformat()

        with _LOCK:
            # Workers also poll their default scope before a project exists.
            # Only the producer may create that scope's tracker.
            if not cls.db_path(workdir).is_file():
                return None
            conn = cls._connect(workdir)
            try:
                conn.execute("BEGIN IMMEDIATE")
                sql = (
                    "SELECT * FROM tracker_tasks "
                    "WHERE deleted_at = '' AND kind = 'symphony_local_issue' "
                    "AND COALESCE(json_extract(workspace_json, '$.cancellation.state'), '') != 'pending' "
                    "AND execution_channel = ? "
                    "AND status = 'queued' AND claim_owner = '' "
                    "AND COALESCE(json_extract(job_ref_json, '$.job_id'), '') = '' "
                    "AND COALESCE(json_extract(workspace_json, '$.job_id'), '') = '' "
                    "AND json_extract(workspace_json, '$.local_submission') IS NULL "
                )
                # Expired executions are observed by recovery, never re-submitted.
                params: list[Any] = [normalized_channel]
                if normalized_channel == "bridge":
                    sql += (
                        "AND COALESCE(json_extract(submit_input_json, '$.workspace.job_protocol_backend'), '') "
                        + ("= ? " if local_job_protocol else "<> ? ")
                    )
                    params.append("tcode-local")
                if not allow_all:
                    placeholders = ",".join("?" for _ in allowed)
                    sql += f"AND LOWER(tool_server) IN ({placeholders}) "
                    params.extend(allowed)
                sql += "ORDER BY created_at ASC LIMIT 1"
                row = conn.execute(sql, params).fetchone()
                if row is None:
                    conn.commit()
                    return None
                task = _row_to_dict(row)
                claim_token = uuid.uuid4().hex
                next_status = "claimed"
                conn.execute(
                    """
                    UPDATE tracker_tasks
                    SET status = ?, claim_owner = ?, claim_token = ?, claim_expires_at = ?,
                        claim_heartbeat_at = ?, updated_at = ?
                    WHERE task_id = ?
                    """,
                    (next_status, worker_id, claim_token, lease_until, now_iso, now_iso, task["task_id"]),
                )
                cls._append_event_conn(
                    conn,
                    task_id=str(task["task_id"] or ""),
                    kind="claimed",
                    source=f"worker:{normalized_channel}",
                    payload={"worker_id": worker_id, "channel": normalized_channel},
                )
                cls._materialize_issue_store_conn(conn, workdir)
                conn.commit()
                row = conn.execute("SELECT * FROM tracker_tasks WHERE task_id = ?", (task["task_id"],)).fetchone()
                claimed_task = cls._task_row_to_task(_row_to_dict(row))
                claimed_task["claim_token"] = claim_token
                return claimed_task
            finally:
                conn.close()

    @classmethod
    def heartbeat(
        cls,
        *,
        task_id: str,
        claim_token: str,
        worker_id: str,
        lease_seconds: int,
        status: str = "",
        workspace_patch: Optional[dict[str, Any]] = None,
        result_summary: str = "",
        error_summary: str = "",
        workdir: Optional[str] = None,
    ) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        now_iso = now.isoformat()
        lease_until = (now + timedelta(seconds=max(10, int(lease_seconds or 30)))).isoformat()
        normalized_status = str(status or "").strip().lower()
        if normalized_status and normalized_status not in _TASK_STATUSES:
            normalized_status = ""
        with _LOCK:
            conn = cls._connect(workdir)
            try:
                conn.execute("BEGIN IMMEDIATE")
                task = cls._get_task_row(conn, task_id)
                if not task:
                    raise ValueError(f"task not found: {task_id}")
                if str(task.get("status", "") or "").strip().lower() in _TASK_TERMINAL_STATUSES:
                    conn.commit()
                    return cls._task_row_to_task(task)
                cls._require_matching_claim_token(task, claim_token)
                workspace_json = task["workspace_json"]
                if isinstance(workspace_patch, dict) and workspace_patch:
                    workspace = _parse_json_text(workspace_json, {})
                    workspace_json = _normalize_json_text(_merge_workspace(workspace, workspace_patch))
                issue_fields = {
                    "status": normalized_status or task["status"],
                    "claim_owner": worker_id or task["claim_owner"],
                    "workspace_json": workspace_json,
                    "result_summary": result_summary or task["result_summary"],
                    "error_summary": error_summary or task["error_summary"],
                }
                updates = {
                    **issue_fields,
                    "claim_expires_at": lease_until,
                    "claim_heartbeat_at": now_iso,
                    "updated_at": now_iso,
                }
                conn.execute(
                    """
                    UPDATE tracker_tasks
                    SET status = :status, claim_owner = :claim_owner,
                        claim_expires_at = :claim_expires_at, claim_heartbeat_at = :claim_heartbeat_at,
                        workspace_json = :workspace_json, result_summary = :result_summary,
                        error_summary = :error_summary, updated_at = :updated_at
                    WHERE task_id = :task_id
                    """,
                    {**updates, "task_id": task_id},
                )
                # Lease timestamps stay current in SQLite without rescanning the issue store.
                if any(task[key] != value for key, value in issue_fields.items()):
                    cls._materialize_issue_store_conn(conn, workdir)
                conn.commit()
                task.update(updates)
                return cls._task_row_to_task(task)
            finally:
                conn.close()

    @classmethod
    def attach_job_ref(
        cls,
        *,
        task_id: str,
        claim_token: str,
        job_ref: dict[str, Any],
        workspace_patch: Optional[dict[str, Any]] = None,
        worker_id: str = "",
        workdir: Optional[str] = None,
    ) -> dict[str, Any]:
        now_iso = _utc_now_iso()
        with _LOCK:
            conn = cls._connect(workdir)
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM tracker_tasks WHERE task_id = ? LIMIT 1", (task_id,)).fetchone()
                if row is None:
                    raise ValueError(f"task not found: {task_id}")
                task = _row_to_dict(row)
                if str(task.get("status", "") or "").strip().lower() in _TASK_TERMINAL_STATUSES:
                    conn.commit()
                    issue = cls._task_row_to_issue(task)
                    issue["claim_token"] = ""
                    return issue
                cls._require_matching_claim_token(task, claim_token)
                workspace = _parse_json_text(task.get("workspace_json"), {})
                if isinstance(workspace_patch, dict) and workspace_patch:
                    workspace = _merge_workspace(workspace, workspace_patch)
                if isinstance(job_ref, dict):
                    workspace["job_ref"] = dict(job_ref)
                conn.execute(
                    """
                    UPDATE tracker_tasks
                    SET status = 'running',
                        claim_owner = ?,
                        workspace_json = ?,
                        job_ref_json = ?,
                        updated_at = ?
                    WHERE task_id = ?
                    """,
                    (
                        worker_id or str(task.get("claim_owner", "") or ""),
                        _normalize_json_text(workspace),
                        _normalize_json_text(job_ref if isinstance(job_ref, dict) else {}),
                        now_iso,
                        task_id,
                    ),
                )
                cls._append_event_conn(
                    conn,
                    task_id=task_id,
                    kind="started",
                    source="worker",
                    payload={"job_ref": job_ref if isinstance(job_ref, dict) else {}},
                )
                cls._materialize_issue_store_conn(conn, workdir)
                conn.commit()
                row = conn.execute(
                    f"SELECT {_ISSUE_COLUMNS} FROM tracker_tasks WHERE task_id = ?", (task_id,)
                ).fetchone()
                issue = cls._task_row_to_issue(_row_to_dict(row))
                issue["claim_token"] = claim_token
                return issue
            finally:
                conn.close()

    @classmethod
    def _finish_task(
        cls,
        *,
        task_id: str,
        claim_token: str,
        final_status: str,
        source: str,
        result_summary: str = "",
        error_summary: str = "",
        workspace_patch: Optional[dict[str, Any]] = None,
        job_ref: Optional[dict[str, Any]] = None,
        workdir: Optional[str] = None,
    ) -> dict[str, Any]:
        normalized_status = str(final_status or "").strip().lower()
        if normalized_status not in _TASK_STATUSES:
            raise ValueError("invalid final status")
        now_iso = _utc_now_iso()
        with _LOCK:
            conn = cls._connect(workdir)
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM tracker_tasks WHERE task_id = ? LIMIT 1", (task_id,)).fetchone()
                if row is None:
                    raise ValueError(f"task not found: {task_id}")
                task = _row_to_dict(row)
                cls._require_matching_claim_token(task, claim_token)
                workspace = _parse_json_text(task.get("workspace_json"), {})
                if isinstance(workspace_patch, dict) and workspace_patch:
                    workspace = _merge_workspace(workspace, workspace_patch)
                if isinstance(job_ref, dict) and job_ref:
                    workspace["job_ref"] = dict(job_ref)
                workspace["status"] = normalized_status
                workspace["issue_state"] = normalized_status
                workspace["tracker_status"] = normalized_status
                workspace["lifecycle_status"] = normalized_status
                try:
                    from ..task.orchestration import build_action_policy

                    existing_job_ref = job_ref if isinstance(job_ref, dict) and job_ref else _parse_json_text(task.get("job_ref_json"), {})
                    workspace["action_policy"] = build_action_policy(
                        lifecycle_status=normalized_status,
                        job_id=str((existing_job_ref or {}).get("job_id", "") or ""),
                        has_submit_input=bool(_parse_json_text(task.get("submit_input_json"), {})),
                        resume_supported=bool(workspace.get("resume_supported", False)),
                        resume_command=str(workspace.get("resume_command", "") or ""),
                        review_status=str((workspace.get("review_lineage") or {}).get("status", "") or "")
                        if isinstance(workspace.get("review_lineage"), dict)
                        else "",
                    )
                except Exception:
                    pass
                conn.execute(
                    """
                    UPDATE tracker_tasks
                    SET status = ?, workspace_json = ?, job_ref_json = ?, result_summary = ?, error_summary = ?,
                        claim_owner = '', claim_token = '', claim_expires_at = '',
                        claim_heartbeat_at = '', updated_at = ?
                    WHERE task_id = ?
                    """,
                    (
                        normalized_status,
                        _normalize_json_text(workspace),
                        _normalize_json_text(job_ref if isinstance(job_ref, dict) else _parse_json_text(task.get("job_ref_json"), {})),
                        result_summary or str(task.get("result_summary", "") or ""),
                        error_summary or str(task.get("error_summary", "") or ""),
                        now_iso,
                        task_id,
                    ),
                )
                event_kind = {
                    "completed": "completed",
                    "failed": "failed",
                    "cancelled": "cancelled",
                    "duplicate": "duplicate",
                }.get(normalized_status, normalized_status)
                cls._append_event_conn(
                    conn,
                    task_id=task_id,
                    kind=event_kind,
                    source=source,
                    payload={
                        "result_summary": result_summary,
                        "error_summary": error_summary,
                        "job_ref": job_ref if isinstance(job_ref, dict) else {},
                    },
                )
                cls._materialize_issue_store_conn(conn, workdir)
                conn.commit()
                row = conn.execute("SELECT * FROM tracker_tasks WHERE task_id = ?", (task_id,)).fetchone()
                row_data = _row_to_dict(row)
            finally:
                conn.close()
        _reconcile_orchestration_task(cls._task_row_to_task(row_data), workdir)
        return cls._task_row_to_issue(row_data)

    @classmethod
    def complete_task(
        cls,
        *,
        task_id: str,
        claim_token: str,
        result_summary: str = "",
        workspace_patch: Optional[dict[str, Any]] = None,
        job_ref: Optional[dict[str, Any]] = None,
        workdir: Optional[str] = None,
    ) -> dict[str, Any]:
        return cls._finish_task(
            task_id=task_id,
            claim_token=claim_token,
            final_status="completed",
            source="worker",
            result_summary=result_summary,
            workspace_patch=workspace_patch,
            job_ref=job_ref,
            workdir=workdir,
        )

    @classmethod
    def fail_task(
        cls,
        *,
        task_id: str,
        claim_token: str,
        error_summary: str = "",
        workspace_patch: Optional[dict[str, Any]] = None,
        job_ref: Optional[dict[str, Any]] = None,
        workdir: Optional[str] = None,
    ) -> dict[str, Any]:
        return cls._finish_task(
            task_id=task_id,
            claim_token=claim_token,
            final_status="failed",
            source="worker",
            error_summary=error_summary,
            workspace_patch=workspace_patch,
            job_ref=job_ref,
            workdir=workdir,
        )

    @classmethod
    def cancel_task(
        cls,
        *,
        task_id: str,
        claim_token: str = "",
        result_summary: str = "",
        workspace_patch: Optional[dict[str, Any]] = None,
        source: str = "api",
        workdir: Optional[str] = None,
    ) -> dict[str, Any]:
        return cls._finish_task(
            task_id=task_id,
            claim_token=claim_token,
            final_status="cancelled",
            source=source,
            result_summary=result_summary,
            workspace_patch=workspace_patch,
            workdir=workdir,
        )
