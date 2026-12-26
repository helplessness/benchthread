from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional
from ..sqlite_runtime import connect as sqlite_connect
from ..server.server_discovery import configured as named_site
from .schedule import ScheduleValidationError, compute_next_run, feishu_notification, notification_policy
from .notifications import ResultEvidence, notification_decision


def _dumps(value: Any) -> str:
    return json.dumps(value if value is not None else {}, ensure_ascii=False, separators=(",", ":"))


def _loads(value: Any, default: Any) -> Any:
    if value in (None, ""):
        return default
    try:
        parsed = json.loads(str(value))
    except Exception:
        return default
    return parsed if isinstance(parsed, type(default)) else default


def _grant(conn, key, tenant, user):
    if not named_site():
        return
    from ..server.site_policy import authority, schedules_enabled
    epoch = authority(tenant, user)
    if not schedules_enabled() or not epoch:
        raise RuntimeError("本站计划未启用或授权已失效")
    conn.execute("INSERT OR REPLACE INTO site_schedule_grants VALUES (?,?)", (key, epoch))


def _allowed(conn, key, tenant, user):
    if not named_site():
        return True
    from ..server.site_policy import authority, schedules_enabled
    current = conn.execute("SELECT epoch FROM site_schedule_grants WHERE id=?", (key,)).fetchone()
    return bool(schedules_enabled() and current and current[0] == authority(tenant, user))


class ScheduledTaskStore:
    def __init__(self, db_path: str | Path | None = None):
        self._explicit_path = Path(db_path) if db_path else None
        self._lock = threading.RLock()
        self.ensure_initialized()

    @property
    def db_path(self) -> Path:
        if self._explicit_path is not None:
            return self._explicit_path
        base = Path(str(os.environ.get("TCODE_WORKDIR") or os.getcwd()).strip())
        return base / ".tcode" / "scheduled_tasks.sqlite"

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        path = self.db_path
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite_connect(path.as_posix(), timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            yield conn
        finally:
            conn.close()

    def ensure_initialized(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS scheduled_tasks (
                    id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    workspace_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    instruction TEXT NOT NULL,
                    schedule_type TEXT NOT NULL,
                    schedule_json TEXT NOT NULL,
                    timezone TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'active',
                    next_run_at REAL,
                    last_run_at REAL,
                    last_status TEXT,
                    last_error TEXT,
                    source_session_id TEXT,
                    execution_session_id TEXT,
                    agent_name TEXT NOT NULL DEFAULT 'build',
                    workdir TEXT,
                    created_via TEXT NOT NULL DEFAULT 'api',
                    claimed_at REAL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    deleted_at REAL
                );
                CREATE INDEX IF NOT EXISTS idx_scheduled_tasks_due
                ON scheduled_tasks(status, next_run_at, claimed_at);
                CREATE INDEX IF NOT EXISTS idx_scheduled_tasks_owner
                ON scheduled_tasks(tenant_id, user_id, created_at DESC);

                CREATE TABLE IF NOT EXISTS scheduled_task_runs (
                    id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    tenant_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    scheduled_for REAL NOT NULL,
                    trigger TEXT NOT NULL,
                    status TEXT NOT NULL,
                    output TEXT,
                    error TEXT,
                    started_at REAL NOT NULL,
                    finished_at REAL,
                    FOREIGN KEY(task_id) REFERENCES scheduled_tasks(id)
                );
                CREATE INDEX IF NOT EXISTS idx_scheduled_runs_task
                ON scheduled_task_runs(task_id, started_at DESC);

                CREATE TABLE IF NOT EXISTS scheduled_notifications (
                    id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    task_id TEXT,
                    run_id TEXT,
                    kind TEXT NOT NULL,
                    title TEXT NOT NULL,
                    content TEXT NOT NULL,
                    is_read INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_scheduled_notifications_owner
                ON scheduled_notifications(tenant_id, user_id, is_read, created_at DESC);

                CREATE TABLE IF NOT EXISTS scheduled_task_drafts (
                    token TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    workspace_id TEXT NOT NULL,
                    spec_json TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS scheduled_task_preferences (
                    tenant_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    timezone TEXT NOT NULL DEFAULT 'Asia/Shanghai',
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (tenant_id, user_id)
                );
                """
            )
            conn.execute("BEGIN IMMEDIATE")
            # Old tasks continue to deliver every run. Leave legacy history unclassified.
            for table, columns in (
                ("scheduled_tasks", {"notification_policy": "TEXT NOT NULL DEFAULT 'always'",
                                     "last_observation": "TEXT", "feishu_scope": "TEXT NOT NULL DEFAULT ''"}),
                ("scheduled_task_runs", {"notification_sent": "INTEGER", "notification_reason": "TEXT",
                                         "feishu_status": "TEXT", "feishu_attempt_scope": "TEXT"}),
            ):
                existing = {column["name"] for column in conn.execute(f"PRAGMA table_info({table})")}
                for name, kind in columns.items():
                    if name not in existing:
                        conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_scheduled_feishu_pending ON scheduled_task_runs"
                         "(tenant_id,user_id,started_at) WHERE feishu_status='pending'")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_scheduled_notifications_run ON scheduled_notifications(run_id)")
            if named_site():
                conn.execute("CREATE TABLE IF NOT EXISTS site_schedule_grants(id TEXT PRIMARY KEY, epoch TEXT NOT NULL)")
            conn.commit()

    @staticmethod
    def _task_from_row(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        item = dict(row)
        item.pop("last_observation", None)
        item["notify_feishu"] = bool(item.pop("feishu_scope", ""))
        item["schedule"] = _loads(item.pop("schedule_json", "{}"), {})
        item["claimed"] = bool(item.get("claimed_at"))
        return item

    @staticmethod
    def _notification_from_row(row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        item["is_read"] = bool(item.get("is_read"))
        return item

    def create_draft(
        self,
        spec: dict[str, Any],
        *,
        tenant_id: str,
        user_id: str,
        workspace_id: str,
        ttl_seconds: float = 900,
    ) -> dict[str, Any]:
        token = uuid.uuid4().hex
        now = time.time()
        expires_at = now + max(60, float(ttl_seconds))
        # Only a server-resolved binding can be confirmed, even if the client
        # submits a recipient, or the user switches robots after the preview.
        scope = self._new_feishu_scope(spec, tenant_id, user_id, workspace_id)
        with self._lock, self._connect() as conn:
            if named_site():
                conn.execute("DELETE FROM site_schedule_grants WHERE id IN "
                             "(SELECT 'draft:'||token FROM scheduled_task_drafts WHERE expires_at<=?)", (now,))
                _grant(conn, "draft:" + token, tenant_id, user_id)
            conn.execute("DELETE FROM scheduled_task_drafts WHERE expires_at <= ?", (now,))
            conn.execute(
                """
                INSERT INTO scheduled_task_drafts
                (token, tenant_id, user_id, workspace_id, spec_json, expires_at, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (token, tenant_id, user_id, workspace_id, _dumps(dict(spec, _feishu_scope=scope)), expires_at, now),
            )
            conn.commit()
        return {"token": token, "expires_at": expires_at, "spec": dict(spec)}

    def get_preferences(self, *, tenant_id: str, user_id: str) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT timezone, updated_at FROM scheduled_task_preferences
                WHERE tenant_id = ? AND user_id = ?
                """,
                (tenant_id, user_id),
            ).fetchone()
        if row is None:
            return {"timezone": "Asia/Shanghai", "updated_at": None}
        return {"timezone": str(row["timezone"]), "updated_at": row["updated_at"]}

    def set_preferences(
        self,
        *,
        tenant_id: str,
        user_id: str,
        timezone_name: str,
    ) -> dict[str, Any]:
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO scheduled_task_preferences
                (tenant_id, user_id, timezone, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(tenant_id, user_id) DO UPDATE SET
                    timezone = excluded.timezone,
                    updated_at = excluded.updated_at
                """,
                (tenant_id, user_id, timezone_name, now),
            )
            conn.commit()
        return {"timezone": timezone_name, "updated_at": now}

    def confirm_draft(
        self,
        token: str,
        *,
        tenant_id: str,
        user_id: str,
    ) -> dict[str, Any]:
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """
                SELECT * FROM scheduled_task_drafts
                WHERE token = ? AND tenant_id = ? AND user_id = ?
                """,
                (str(token or "").strip(), tenant_id, user_id),
            ).fetchone()
            if row is None:
                conn.rollback()
                raise KeyError("确认信息不存在或不属于当前用户")
            if float(row["expires_at"] or 0) <= now:
                conn.execute("DELETE FROM scheduled_task_drafts WHERE token = ?", (token,))
                conn.commit()
                raise ValueError("确认信息已过期，请重新创建预览")
            if not _allowed(conn, "draft:" + token, tenant_id, user_id):
                raise RuntimeError("旧确认授权已失效，请重新创建预览")
            if named_site():
                conn.execute("DELETE FROM site_schedule_grants WHERE id=?", ("draft:" + token,))
            spec = _loads(row["spec_json"], {})
            # Confirmation is the creation boundary. Relative delays and the
            # next occurrence of recurring schedules are recalculated here.
            from .schedule import normalize_task_spec

            preview_scope = spec.pop("_feishu_scope", "")
            spec = normalize_task_spec(spec, now_ts=now)
            task = self._insert_task(
                conn,
                spec,
                tenant_id=str(row["tenant_id"]),
                user_id=str(row["user_id"]),
                workspace_id=str(row["workspace_id"]),
                now=now,
                preview_scope=preview_scope,
            )
            conn.execute("DELETE FROM scheduled_task_drafts WHERE token = ?", (token,))
            conn.commit()
            return task

    @staticmethod
    def _new_feishu_scope(spec: dict, tenant: str, user: str, workspace: str) -> str:
        if not feishu_notification(spec.get("notify_feishu", False), spec.get("schedule_type", "")):
            return ""
        from ..server.feishu_schedules import require_scope
        return require_scope(tenant, user, workspace, spec.get("workdir") or "")

    def _insert_task(
        self,
        conn: sqlite3.Connection,
        spec: dict[str, Any],
        *,
        tenant_id: str,
        user_id: str,
        workspace_id: str,
        now: float,
        preview_scope: str | None = None,
    ) -> dict[str, Any]:
        scope = self._new_feishu_scope(spec, tenant_id, user_id, workspace_id)
        if preview_scope is not None and preview_scope != scope:
            raise ScheduleValidationError("飞书绑定已变更，请重新预览并确认接收人")
        task_id = str(spec.get("id") or uuid.uuid4())
        execution_session_id = str(
            spec.get("execution_session_id") or f"scheduled-{task_id}"
        )
        values = (
            task_id,
            tenant_id,
            user_id,
            workspace_id,
            str(spec.get("name") or "定时任务"),
            str(spec.get("instruction") or ""),
            str(spec.get("schedule_type") or ""),
            _dumps(spec.get("schedule") or {}),
            str(spec.get("timezone") or "Asia/Shanghai"),
            float(spec["next_run_at"]) if spec.get("next_run_at") is not None else None,
            str(spec.get("source_session_id") or ""),
            execution_session_id,
            str(spec.get("agent_name") or "build"),
            str(spec.get("workdir") or ""),
            str(spec.get("created_via") or "api"),
            notification_policy(spec.get("notification_policy"), spec.get("schedule_type")),
            scope,
            now,
            now,
        )
        conn.execute(
            """
            INSERT INTO scheduled_tasks (
                id, tenant_id, user_id, workspace_id, name, instruction,
                schedule_type, schedule_json, timezone, status, next_run_at,
                source_session_id, execution_session_id, agent_name, workdir,
                created_via, notification_policy, feishu_scope, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            values,
        )
        _grant(conn, task_id, tenant_id, user_id)
        row = conn.execute("SELECT * FROM scheduled_tasks WHERE id = ?", (task_id,)).fetchone()
        return self._task_from_row(row) or {}

    def create_task(
        self,
        spec: dict[str, Any],
        *,
        tenant_id: str,
        user_id: str,
        workspace_id: str,
    ) -> dict[str, Any]:
        now = time.time()
        with self._lock, self._connect() as conn:
            task = self._insert_task(
                conn,
                spec,
                tenant_id=tenant_id,
                user_id=user_id,
                workspace_id=workspace_id,
                now=now,
            )
            conn.commit()
            return task

    def get_task(
        self,
        task_id: str,
        *,
        tenant_id: str,
        user_id: Optional[str] = None,
        include_deleted: bool = False,
    ) -> dict[str, Any] | None:
        clauses = ["id = ?", "tenant_id = ?"]
        params: list[Any] = [task_id, tenant_id]
        if user_id is not None:
            clauses.append("user_id = ?")
            params.append(user_id)
        if not include_deleted:
            clauses.append("deleted_at IS NULL")
        with self._lock, self._connect() as conn:
            row = conn.execute(
                f"SELECT * FROM scheduled_tasks WHERE {' AND '.join(clauses)}",
                params,
            ).fetchone()
        return self._task_from_row(row)

    def list_tasks(
        self,
        *,
        tenant_id: str,
        user_id: Optional[str] = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        clauses = ["tenant_id = ?", "deleted_at IS NULL"]
        params: list[Any] = [tenant_id]
        if user_id is not None:
            clauses.append("user_id = ?")
            params.append(user_id)
        params.append(max(1, min(int(limit), 1000)))
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT *, (
                    SELECT r.notification_reason FROM scheduled_task_runs AS r
                    WHERE r.task_id = scheduled_tasks.id AND r.finished_at IS NOT NULL
                    ORDER BY r.started_at DESC LIMIT 1
                ) AS last_notification_reason
                FROM scheduled_tasks
                WHERE {' AND '.join(clauses)}
                ORDER BY CASE status WHEN 'active' THEN 0 WHEN 'paused' THEN 1 ELSE 2 END,
                         COALESCE(next_run_at, 99999999999), created_at DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
        return [self._task_from_row(row) or {} for row in rows]

    def update_task(
        self,
        task_id: str,
        spec: dict[str, Any],
        *,
        tenant_id: str,
        user_id: Optional[str] = None,
    ) -> dict[str, Any]:
        task = self.get_task(task_id, tenant_id=tenant_id, user_id=user_id)
        if task is None:
            raise KeyError("任务不存在")
        if task.get("claimed_at"):
            raise RuntimeError("任务正在执行，暂时不能修改")
        policy = notification_policy(spec.get("notification_policy", task["notification_policy"]),
                                     spec.get("schedule_type", task["schedule_type"]))
        only_policy = task["schedule_type"] not in {"at", "delay"} and all(
            (spec.get(key) or task[key]) == task[key] for key in (
                "name", "instruction", "schedule_type", "schedule", "timezone", "source_session_id",
                "agent_name", "workdir",
            )
        )
        kind = spec.get("schedule_type", task["schedule_type"])
        current = task["notify_feishu"]
        wanted = feishu_notification(spec.get("notify_feishu", current and kind not in {"at", "delay"}), kind)
        scope = None
        if wanted and not current:
            scope = self._new_feishu_scope(
                dict(spec, schedule_type=kind, workdir=spec.get("workdir") or task["workdir"]),
                tenant_id, task["user_id"], task["workspace_id"],
            )
        elif current and not wanted:
            scope = ""
        elif wanted and spec.get("workdir") and spec["workdir"] != task["workdir"]:
            from ..server.feishu_schedules import workspace_path
            workspace_path(tenant_id, task["user_id"], task["workspace_id"], spec["workdir"])
        if only_policy and policy == task["notification_policy"] and scope is None:
            return task
        name = str(spec.get("name") or task["name"])
        instruction = str(spec.get("instruction") or task["instruction"])
        # Older tasks have no name provenance. Do not turn a previous auto-title
        # into a custom (and externally visible) name by changing the instruction.
        if instruction != task["instruction"] and name.strip() == task["instruction"][:60].strip():
            name = "定时任务" if wanted else instruction[:60]
        now = time.time()
        with self._lock, self._connect() as conn:
            changed = conn.execute(
                """
                UPDATE scheduled_tasks SET
                    name = ?, instruction = ?, schedule_type = ?, schedule_json = ?,
                    notification_policy = ?, feishu_scope = COALESCE(?, feishu_scope),
                    last_observation = CASE WHEN ? THEN last_observation ELSE NULL END,
                    timezone = ?, status = ?, next_run_at = ?, last_error = ?,
                    source_session_id = ?, agent_name = ?, workdir = ?,
                    updated_at = ?
                WHERE id = ? AND updated_at = ? AND claimed_at IS NULL AND deleted_at IS NULL
                """,
                (
                    name, instruction,
                    str(spec.get("schedule_type") or task["schedule_type"]),
                    _dumps(spec.get("schedule") or task["schedule"]),
                    policy, scope, only_policy and policy == task["notification_policy"],
                    str(spec.get("timezone") or task["timezone"]),
                    task["status"] if only_policy else "active",
                    task["next_run_at"] if only_policy else spec.get("next_run_at"),
                    task["last_error"] if only_policy else None,
                    str(spec.get("source_session_id") or task.get("source_session_id") or ""),
                    str(spec.get("agent_name") or task.get("agent_name") or "build"),
                    str(spec.get("workdir") or task.get("workdir") or ""),
                    now,
                    task_id,
                    task["updated_at"],
                ),
            )
            if changed.rowcount != 1:
                raise RuntimeError("任务已变更或正在执行，请刷新后重试")
            if scope == "":
                self._cancel_feishu(conn, task_id)
            if named_site() and task["status"] != "active":
                raise RuntimeError("请逐项确认未来的计划，已终结的计划不能重开")
            if not _allowed(conn, task_id, tenant_id, task["user_id"]):
                raise RuntimeError("计划授权已失效")
            conn.commit()
        updated = self.get_task(task_id, tenant_id=tenant_id, user_id=user_id)
        if updated is None:
            raise KeyError("任务不存在")
        return updated

    def set_status(
        self,
        task_id: str,
        status: str,
        *,
        tenant_id: str,
        user_id: Optional[str] = None,
        next_run_at: float | None = None,
    ) -> dict[str, Any]:
        if status not in {"active", "paused"}:
            raise ValueError("状态只允许 active 或 paused")
        task = self.get_task(task_id, tenant_id=tenant_id, user_id=user_id)
        if task is None:
            raise KeyError("任务不存在")
        if task.get("claimed_at"):
            raise RuntimeError("任务正在执行，暂时不能切换状态")
        current_status = str(task.get("status") or "")
        if status == "paused" and current_status != "active":
            raise ValueError("只有运行中的任务可以暂停")
        if status == "active" and current_status != "paused" and not (
                named_site() and current_status == "tenant_suspended"):
            raise ValueError("只有已暂停的任务可以恢复")
        resolved_next = next_run_at if status == "active" else task.get("next_run_at")
        with self._lock, self._connect() as conn:
            changed = conn.execute(
                """
                UPDATE scheduled_tasks
                SET status = ?, next_run_at = ?, updated_at = ?
                WHERE id = ? AND updated_at = ? AND claimed_at IS NULL AND deleted_at IS NULL
                """,
                (status, resolved_next, time.time(), task_id, task["updated_at"]),
            )
            if changed.rowcount != 1:
                raise RuntimeError("任务已变更或正在执行，请刷新后重试")
            if named_site() and status == "active":
                if (not next_run_at or next_run_at <= time.time() or
                        (task["schedule_type"] in ("at", "delay") and
                         (task.get("next_run_at") or 0) <= time.time())):
                    raise ValueError("只能逐项授权尚未到期的计划")
                _grant(conn, task_id, tenant_id, task["user_id"])
            conn.commit()
        return self.get_task(task_id, tenant_id=tenant_id, user_id=user_id) or {}

    def delete_task(
        self,
        task_id: str,
        *,
        tenant_id: str,
        user_id: Optional[str] = None,
    ) -> bool:
        task = self.get_task(task_id, tenant_id=tenant_id, user_id=user_id)
        if task is None:
            return False
        if task.get("claimed_at"):
            raise RuntimeError("任务正在执行，暂时不能删除")
        now = time.time()
        with self._lock, self._connect() as conn:
            changed = conn.execute(
                """
                UPDATE scheduled_tasks
                SET status = 'deleted', deleted_at = ?, updated_at = ?
                WHERE id = ? AND updated_at = ? AND claimed_at IS NULL AND deleted_at IS NULL
                """,
                (now, now, task_id, task["updated_at"]),
            )
            if changed.rowcount != 1:
                raise RuntimeError("任务已变更或正在执行，请刷新后重试")
            self._cancel_feishu(conn, task_id)
            conn.commit()
        return True

    def recover_interrupted(self, *, completions: list | None = None) -> int:
        now = time.time()
        reason = "服务重启时执行尚未确认结束；请先核对原会话或远程任务，本次不会自动重跑。"
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            running = conn.execute(
                "SELECT id, task_id, trigger FROM scheduled_task_runs WHERE status = 'running'"
            ).fetchall()
            scheduled_ids = {row["task_id"] for row in running if row["trigger"] == "scheduled"}
            for task_id in {row["task_id"] for row in running}:
                task = conn.execute("SELECT * FROM scheduled_tasks WHERE id = ?", (task_id,)).fetchone()
                if not task or task["deleted_at"] is not None:
                    continue
                if not _allowed(conn, task_id, task["tenant_id"], task["user_id"]):
                    conn.execute("UPDATE scheduled_tasks SET status='tenant_suspended',claimed_at=NULL,"
                                 "updated_at=? WHERE id=?", (now, task_id))
                    continue
                status = task["status"]
                next_run = task["next_run_at"]
                if task["schedule_type"] in {"at", "delay"}:
                    # An early manual run does not consume an independent future schedule.
                    if task_id in scheduled_ids or next_run is None or next_run <= now:
                        status, next_run = "interrupted", None
                elif status == "active" and (next_run is None or next_run <= now):
                    try:
                        next_run = compute_next_run(
                            task["schedule_type"], _loads(task["schedule_json"], {}),
                            task["timezone"], after_ts=now,
                        )
                    except (ScheduleValidationError, ValueError, TypeError):
                        status, next_run = "interrupted", None
                conn.execute(
                    """UPDATE scheduled_tasks SET status = ?, next_run_at = ?, last_status = 'interrupted',
                       last_error = ?, last_run_at = ?, last_observation = NULL,
                       claimed_at = NULL, updated_at = ? WHERE id = ?""",
                    (status, next_run, reason, now, now, task_id),
                )
                for run in running:
                    if run["task_id"] != task_id:
                        continue
                    notification_id = self._insert_notification(
                        conn, task, run["id"], "task_interrupted", f"任务中断：{task['name']}", reason, now,
                    )
                    conn.execute(
                        """UPDATE scheduled_task_runs SET notification_sent = 1,
                           notification_reason = 'exception' WHERE id = ?""", (run["id"],),
                    )
                    if completions is not None:
                        completions.append((self._task_from_row(task), {
                            "run_id": run["id"], "trigger": run["trigger"], "status": "interrupted",
                            "success": False, "error": reason, "notification_id": notification_id,
                            "notification_sent": True, "notification_reason": "exception",
                        }))
            conn.execute(
                """
                UPDATE scheduled_task_runs
                SET status = 'interrupted', error = ?, finished_at = ?
                WHERE status = 'running'
                """,
                (reason, now),
            )
            conn.commit()
            return len(running)

    def _claim_row(
        self,
        conn: sqlite3.Connection,
        task: sqlite3.Row,
        *,
        scheduled_for: float,
        trigger: str,
    ) -> dict[str, Any] | None:
        now = time.time()
        if named_site() and (task["status"] != "active" or
                not _allowed(conn, task["id"], task["tenant_id"], task["user_id"])):
            conn.execute("UPDATE scheduled_tasks SET status='tenant_suspended',updated_at=? "
                         "WHERE id=? AND status='active' AND claimed_at IS NULL", (now, task["id"]))
            return None
        updated = conn.execute(
            """
            UPDATE scheduled_tasks SET claimed_at = ?, updated_at = ?
            WHERE id = ? AND claimed_at IS NULL AND deleted_at IS NULL
            """,
            (now, now, task["id"]),
        )
        if updated.rowcount != 1:
            return None
        run_id = str(uuid.uuid4())
        conn.execute(
            """
            INSERT INTO scheduled_task_runs
            (id, task_id, tenant_id, user_id, scheduled_for, trigger, status, started_at)
            VALUES (?, ?, ?, ?, ?, ?, 'running', ?)
            """,
            (
                run_id,
                task["id"],
                task["tenant_id"],
                task["user_id"],
                float(scheduled_for),
                trigger,
                now,
            ),
        )
        if named_site():
            # A new grant for the same task must never authorize an old notification.
            conn.execute("INSERT INTO site_schedule_grants SELECT ?,epoch FROM site_schedule_grants WHERE id=?",
                         ("run:" + run_id, task["id"]))
        task_data = self._task_from_row(task) or {}
        return {"run_id": run_id, "task": task_data, "trigger": trigger}

    def claim_due(self, *, now_ts: float | None = None, limit: int = 10) -> list[dict[str, Any]]:
        now = float(time.time() if now_ts is None else now_ts)
        claims: list[dict[str, Any]] = []
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                """
                SELECT * FROM scheduled_tasks
                WHERE status = 'active' AND deleted_at IS NULL AND claimed_at IS NULL
                  AND next_run_at IS NOT NULL AND next_run_at <= ?
                ORDER BY next_run_at ASC LIMIT ?
                """,
                (now, max(1, min(int(limit), 100))),
            ).fetchall()
            for row in rows:
                claim = self._claim_row(
                    conn,
                    row,
                    scheduled_for=float(row["next_run_at"]),
                    trigger="scheduled",
                )
                if claim:
                    claims.append(claim)
            conn.commit()
        return claims

    def claim_now(
        self,
        task_id: str,
        *,
        tenant_id: str,
        user_id: Optional[str] = None,
        trigger: str = "manual",
    ) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            clauses = ["id = ?", "tenant_id = ?", "deleted_at IS NULL"]
            params: list[Any] = [task_id, tenant_id]
            if user_id is not None:
                clauses.append("user_id = ?")
                params.append(user_id)
            row = conn.execute(
                f"SELECT * FROM scheduled_tasks WHERE {' AND '.join(clauses)}", params
            ).fetchone()
            if row is None:
                conn.rollback()
                raise KeyError("任务不存在")
            claim = self._claim_row(
                conn,
                row,
                scheduled_for=time.time(),
                trigger=trigger,
            )
            if claim is None:
                conn.rollback()
                raise RuntimeError("任务正在执行，请稍后再试")
            conn.commit()
            return claim

    def finish_run(
        self,
        run_id: str,
        *,
        run_status: str,
        output: str = "",
        error: str = "",
        next_run_at: float | None = None,
        preserve_schedule: bool = False,
        evidence: ResultEvidence | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            run = conn.execute(
                "SELECT * FROM scheduled_task_runs WHERE id = ?", (run_id,)
            ).fetchone()
            if run is None:
                conn.rollback()
                raise KeyError("执行记录不存在")
            if run["status"] != "running":
                raise RuntimeError("执行记录已结束，不能写入迟到的执行结果")
            task = conn.execute(
                "SELECT * FROM scheduled_tasks WHERE id = ?", (run["task_id"],)
            ).fetchone()
            if task is None:
                conn.rollback()
                raise KeyError("任务不存在")
            if not _allowed(conn, task["id"], task["tenant_id"], task["user_id"]):
                raise RuntimeError("计划授权已撤销")
            success = run_status == "succeeded"
            terminal_status = "completed" if success else run_status
            safe_output = str(output or "")[:100_000]
            safe_error = str(error or "")[:20_000]
            notify, reason, baseline = notification_decision(
                task["notification_policy"], run_status,
                evidence if safe_output.strip() and not safe_error else None,
                task["last_observation"],
            )
            conn.execute(
                """
                UPDATE scheduled_task_runs
                SET status = ?, output = ?, error = ?, finished_at = ?,
                    notification_sent = ?, notification_reason = ?
                WHERE id = ?
                """,
                (run_status, safe_output, safe_error, now, notify, reason, run_id),
            )

            recurring = str(task["schedule_type"]) not in {"at", "delay"}
            current_status = str(task["status"])
            if preserve_schedule:
                next_value = task["next_run_at"]
                if recurring:
                    status = current_status
                else:
                    status = terminal_status
            else:
                next_value = next_run_at if recurring else None
                status = "active" if recurring else terminal_status
                if current_status == "deleted":
                    status = "deleted"
            conn.execute(
                """
                UPDATE scheduled_tasks SET
                    status = ?, next_run_at = ?, last_run_at = ?, last_status = ?,
                    last_error = ?, last_observation = ?, claimed_at = NULL, updated_at = ?
                WHERE id = ?
                """,
                (
                    status,
                    next_value,
                    now,
                    run_status,
                    safe_error if not success else None,
                    baseline,
                    now,
                    task["id"],
                ),
            )
            notification_id = None
            if reason == "uncertain":
                title = f"任务结果待核对：{task['name']}"
                content = safe_output or "本次执行结果尚未确认，请查看执行记录。"
                kind = "task_uncertain"
            elif success:
                title = f"任务完成：{task['name']}"
                content = safe_output or "任务已执行完成。"
                kind = "task_succeeded"
            elif run_status in {"partial", "blocked"}:
                label = "部分完成" if run_status == "partial" else "受阻"
                title = f"任务{label}：{task['name']}"
                content = safe_output or f"本次任务{label}，未提供详细说明。"
                kind = f"task_{run_status}"
            else:
                title = f"任务失败：{task['name']}"
                content = safe_error or "任务执行失败，可在任务中心手动重试。"
                kind = "task_failed"
            if notify:
                notification_id = self._insert_notification(conn, task, run_id, kind, title, content, now)
            conn.commit()
        updated = self.get_task(
            str(task["id"]),
            tenant_id=str(task["tenant_id"]),
            user_id=str(task["user_id"]),
            include_deleted=True,
        ) or {}
        return {
            "task": updated,
            "run_id": run_id,
            "notification_id": notification_id,
            "notification_sent": notify,
            "notification_reason": reason,
            "status": run_status,
        }

    @staticmethod
    def _insert_notification(conn, task, run_id, kind, title, content, now) -> str:
        notification_id = str(uuid.uuid4())
        conn.execute(
            """
            INSERT INTO scheduled_notifications
            (id, tenant_id, user_id, task_id, run_id, kind, title, content, is_read, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
            """,
            (notification_id, task["tenant_id"], task["user_id"], task["id"],
             run_id, kind, title, content, now),
        )
        if task["feishu_scope"]:
            # The in-app decision and the intent to deliver commit together,
            # including recovery of runs interrupted by a desktop restart.
            conn.execute("UPDATE scheduled_task_runs SET feishu_status='pending' WHERE id=?", (run_id,))
        return notification_id

    @staticmethod
    def _cancel_feishu(conn: sqlite3.Connection, task_id: str) -> None:
        # Stop queued deliveries. A POST that may already have reached Feishu
        # cannot be recalled. Keep its scope for a late acknowledgement only.
        conn.execute("""UPDATE scheduled_task_runs
                        SET feishu_status=CASE WHEN feishu_attempt_scope IS NULL
                            THEN 'cancelled' ELSE 'uncertain' END
                        WHERE task_id=? AND feishu_status='pending'""", (task_id,))

    def revoke_feishu(self, tenant: str, user: str, scope: str) -> None:
        """A different binding must explicitly opt in, including after switching workspaces."""
        if not scope:
            return
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            args = (tenant, user, scope)
            match = "tenant_id=? AND user_id=? AND feishu_scope=?"
            for row in conn.execute("SELECT id FROM scheduled_tasks WHERE " + match, args):
                self._cancel_feishu(conn, row["id"])
            conn.execute("UPDATE scheduled_tasks SET feishu_scope='',updated_at=? WHERE " + match,
                         (time.time(), *args))
            conn.commit()

    def pending_feishu(self, tenant: str, user: str, workspace: str, scope: str,
                       run_id: str = "") -> list[dict[str, Any]]:
        if not scope or named_site():
            return []
        with self._lock, self._connect() as conn:
            rows = conn.execute("""
                SELECT r.id AS run_id, r.notification_reason, n.kind, n.title,
                       t.name, substr(t.instruction, 1, 60) AS default_name,
                       CASE WHEN ? <> '' THEN n.content END AS content
                FROM scheduled_task_runs r
                JOIN scheduled_tasks t ON t.id=r.task_id AND t.tenant_id=r.tenant_id AND t.user_id=r.user_id
                JOIN scheduled_notifications n ON n.run_id=r.id AND n.task_id=t.id
                    AND n.tenant_id=t.tenant_id AND n.user_id=t.user_id
                WHERE r.tenant_id=? AND r.user_id=? AND r.feishu_status='pending'
                    AND t.workspace_id=? AND t.feishu_scope=? AND t.deleted_at IS NULL
                    AND r.notification_sent=1 AND (?='' OR r.id=?)
                    AND NOT EXISTS (
                        SELECT 1 FROM scheduled_task_runs earlier WHERE earlier.task_id=r.task_id
                            AND earlier.feishu_status='pending' AND earlier.rowid < r.rowid
                    )
                ORDER BY r.started_at LIMIT 25
                """, (run_id, tenant, user, workspace, scope, run_id, run_id)).fetchall()
        deliveries = []
        for row in rows:
            item = dict(row)
            name, default = item.pop("name"), item.pop("default_name")
            # Only forward a matching custom name. An old queued title may
            # still contain the instruction even after a rename.
            prefix, _, original = item["title"].partition("：")
            if name.strip() == default.strip() or original != name:
                item["title"] = f"{prefix}：定时任务"
            deliveries.append(item)
        return deliveries

    def begin_feishu_attempt(self, run_id: str, scope: str) -> bool:
        """Record a possible external side effect before the first POST."""
        with self._lock, self._connect() as conn:
            changed = conn.execute("""
                UPDATE scheduled_task_runs SET feishu_attempt_scope=? WHERE id=? AND feishu_status='pending'
                AND task_id IN (SELECT id FROM scheduled_tasks WHERE feishu_scope=? AND deleted_at IS NULL)
                """, (scope, run_id, scope))
            conn.commit()
            return changed.rowcount == 1

    def settle_feishu(self, run_id: str, scope: str, status: str) -> None:
        if status not in {"sent", "cancelled", "uncertain", "failed"}:
            raise ValueError("无效的飞书投递状态")
        with self._lock, self._connect() as conn:
            conn.execute("""
                UPDATE scheduled_task_runs SET feishu_status=?,feishu_attempt_scope=NULL WHERE id=? AND (
                    (feishu_status='pending' AND task_id IN (
                        SELECT id FROM scheduled_tasks WHERE feishu_scope=? AND deleted_at IS NULL
                    )) OR (feishu_status='uncertain' AND feishu_attempt_scope=? AND ?='sent')
                )
                """, (status, run_id, scope, scope, status))
            conn.commit()

    def list_runs(
        self,
        task_id: str,
        *,
        tenant_id: str,
        user_id: Optional[str] = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        task = self.get_task(
            task_id,
            tenant_id=tenant_id,
            user_id=user_id,
            include_deleted=True,
        )
        if task is None:
            raise KeyError("任务不存在")
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM scheduled_task_runs
                WHERE task_id = ? ORDER BY started_at DESC LIMIT ?
                """,
                (task_id, max(1, min(int(limit), 1000))),
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item.pop("feishu_attempt_scope", None)
            if item["notification_sent"] is not None:
                item["notification_sent"] = bool(item["notification_sent"])
            result.append(item)
        return result

    def list_notifications(
        self,
        *,
        tenant_id: str,
        user_id: str,
        unread_only: bool = False,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        clauses = ["tenant_id = ?", "user_id = ?"]
        params: list[Any] = [tenant_id, user_id]
        if unread_only:
            clauses.append("is_read = 0")
        params.append(max(1, min(int(limit), 1000)))
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT
                    n.*,
                    t.source_session_id AS source_session_id,
                    t.execution_session_id AS execution_session_id
                FROM scheduled_notifications AS n
                LEFT JOIN scheduled_tasks AS t ON t.id = n.task_id
                WHERE {' AND '.join(f'n.{clause}' for clause in clauses)}
                ORDER BY n.created_at DESC LIMIT ?
                """,
                params,
            ).fetchall()
        return [self._notification_from_row(row) for row in rows]

    def unread_count(self, *, tenant_id: str, user_id: str) -> int:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS count FROM scheduled_notifications
                WHERE tenant_id = ? AND user_id = ? AND is_read = 0
                """,
                (tenant_id, user_id),
            ).fetchone()
        return int(row["count"] or 0) if row else 0

    def mark_notification_read(
        self,
        notification_id: str,
        *,
        tenant_id: str,
        user_id: str,
    ) -> bool:
        with self._lock, self._connect() as conn:
            cursor = conn.execute(
                """
                UPDATE scheduled_notifications SET is_read = 1
                WHERE id = ? AND tenant_id = ? AND user_id = ?
                """,
                (notification_id, tenant_id, user_id),
            )
            conn.commit()
            return cursor.rowcount == 1

    def mark_all_notifications_read(self, *, tenant_id: str, user_id: str) -> int:
        with self._lock, self._connect() as conn:
            cursor = conn.execute(
                """
                UPDATE scheduled_notifications SET is_read = 1
                WHERE tenant_id = ? AND user_id = ? AND is_read = 0
                """,
                (tenant_id, user_id),
            )
            conn.commit()
            return int(cursor.rowcount or 0)

    def delete_tenant_data(self, *, tenant_id: str) -> dict[str, int]:
        """Permanently remove all scheduled-task records owned by one tenant."""

        normalized_tenant = str(tenant_id or "").strip()
        if not normalized_tenant:
            raise ValueError("tenant_id is required")
        deleted: dict[str, int] = {}
        with self._lock, self._connect() as conn:
            for table in (
                "scheduled_notifications",
                "scheduled_task_drafts",
                "scheduled_task_preferences",
                "scheduled_task_runs",
                "scheduled_tasks",
            ):
                cursor = conn.execute(
                    f"DELETE FROM {table} WHERE tenant_id = ?",
                    (normalized_tenant,),
                )
                deleted[table] = int(cursor.rowcount or 0)
            conn.commit()
        return deleted

    def has_running_workspace_task(self, tenant: str, user: str, workspace: str) -> bool:
        with self._lock, self._connect() as conn:
            return conn.execute(
                """SELECT 1 FROM scheduled_tasks t JOIN scheduled_task_runs r ON r.task_id=t.id
                   WHERE t.tenant_id=? AND t.user_id=? AND t.workspace_id=? AND r.status='running' LIMIT 1""",
                (tenant, user, workspace),
            ).fetchone() is not None

    def delete_workspace_data(
        self,
        *,
        tenant_id: str,
        user_id: str,
        workspace_id: str,
    ) -> dict[str, int]:
        """Permanently remove scheduled records for one exact workspace owner."""

        owner = tuple(str(value or "").strip() for value in (tenant_id, user_id, workspace_id))
        if any(not value for value in owner):
            raise ValueError("tenant_id, user_id and workspace_id are required")
        deleted = {
            "scheduled_notifications": 0,
            "scheduled_task_drafts": 0,
            "scheduled_task_runs": 0,
            "scheduled_tasks": 0,
        }
        with self._lock, self._connect() as conn:
            task_rows = conn.execute(
                """
                SELECT id FROM scheduled_tasks
                WHERE tenant_id = ? AND user_id = ? AND workspace_id = ?
                """,
                owner,
            ).fetchall()
            task_ids = [str(row["id"] or "") for row in task_rows if str(row["id"] or "")]
            if task_ids:
                placeholders = ",".join("?" for _ in task_ids)
                cursor = conn.execute(
                    f"DELETE FROM scheduled_notifications WHERE task_id IN ({placeholders})",
                    tuple(task_ids),
                )
                deleted["scheduled_notifications"] = int(cursor.rowcount or 0)
                cursor = conn.execute(
                    f"DELETE FROM scheduled_task_runs WHERE task_id IN ({placeholders})",
                    tuple(task_ids),
                )
                deleted["scheduled_task_runs"] = int(cursor.rowcount or 0)
            cursor = conn.execute(
                """
                DELETE FROM scheduled_task_drafts
                WHERE tenant_id = ? AND user_id = ? AND workspace_id = ?
                """,
                owner,
            )
            deleted["scheduled_task_drafts"] = int(cursor.rowcount or 0)
            cursor = conn.execute(
                """
                DELETE FROM scheduled_tasks
                WHERE tenant_id = ? AND user_id = ? AND workspace_id = ?
                """,
                owner,
            )
            deleted["scheduled_tasks"] = int(cursor.rowcount or 0)
            conn.commit()
        return deleted

    def tenant_has_inflight_runs(self, *, tenant_id: str) -> bool:
        normalized_tenant = str(tenant_id or "").strip()
        if not normalized_tenant:
            raise ValueError("tenant_id is required")
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT 1
                FROM scheduled_tasks tasks
                LEFT JOIN scheduled_task_runs runs
                  ON runs.task_id = tasks.id AND runs.status = 'running'
                WHERE tasks.tenant_id = ?
                  AND (tasks.claimed_at IS NOT NULL OR runs.id IS NOT NULL)
                LIMIT 1
                """,
                (normalized_tenant,),
            ).fetchone()
        return row is not None

    def suspend_scope(self, tenant: str = "", user: str = "") -> int:
        """Revoke claims, late results and confirmation tokens in one SQLite transaction."""
        if not named_site():
            raise RuntimeError("not a managed site")
        match = "(?='' OR tenant_id=?) AND (?='' OR user_id=?)"
        args = (tenant, tenant, user, user)
        at = time.time()
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE scheduled_task_runs SET status='interrupted',finished_at=? "
                         "WHERE status='running' AND " + match, (at, *args))
            count = conn.execute("UPDATE scheduled_tasks SET status='tenant_suspended',claimed_at=NULL,"
                                 "updated_at=? WHERE status='active' AND " + match, (at, *args)).rowcount
            conn.execute("DELETE FROM site_schedule_grants WHERE id IN "
                         "(SELECT id FROM scheduled_tasks WHERE " + match +
                         " UNION SELECT 'draft:'||token FROM scheduled_task_drafts WHERE " + match +
                         " UNION SELECT 'run:'||id FROM scheduled_task_runs WHERE " + match + ")",
                         (*args, *args, *args))
            conn.execute("DELETE FROM scheduled_task_drafts WHERE " + match, args)
            conn.commit()
            return count

    def notification_epoch(self, task: dict, run_id: str) -> str:
        """Deliver only the original run to its still-authorized owner and source."""
        from ..server.site_policy import authority
        tenant, user = task["tenant_id"], task["user_id"]
        with self._lock, self._connect() as conn:
            row = conn.execute("""
                SELECT g.epoch FROM site_schedule_grants g
                JOIN scheduled_tasks t ON g.id=t.id JOIN scheduled_task_runs r ON r.task_id=t.id
                JOIN site_schedule_grants original ON original.id='run:'||r.id AND original.epoch=g.epoch
                WHERE r.id=? AND r.notification_sent=1 AND t.id=? AND t.tenant_id=? AND t.user_id=?
                AND t.workspace_id=? AND COALESCE(t.source_session_id,'')=? AND t.deleted_at IS NULL
                """, (run_id, task["id"], tenant, user, task["workspace_id"],
                      task.get("source_session_id") or "")).fetchone()
            return row[0] if row and row[0] == authority(tenant, user) else ""

    def authorized_claim(self, run_id: str, task: dict) -> bool:
        if not named_site():
            return True
        with self._lock, self._connect() as conn:
            current = conn.execute(
                "SELECT t.* FROM scheduled_tasks t JOIN scheduled_task_runs r ON r.task_id=t.id "
                "WHERE r.id=? AND r.status='running' AND t.status='active' AND t.id=?",
                (run_id, task["id"])).fetchone()
            if not current:
                return False
            actual = self._task_from_row(current)
            return all(actual[k] == task.get(k) for k in actual if k not in {"updated_at", "claimed_at", "claimed"}) and (
                _allowed(conn, current["id"], current["tenant_id"], current["user_id"]))

    def set_tenant_suspended(self, *, tenant_id: str, suspended: bool) -> int:
        """Pause or resume only tasks whose state was changed by tenant suspension."""

        normalized_tenant = str(tenant_id or "").strip()
        if not normalized_tenant:
            raise ValueError("tenant_id is required")
        if named_site():
            return self.suspend_scope(normalized_tenant) if suspended else 0
        source, target = (
            ("active", "tenant_suspended")
            if suspended
            else ("tenant_suspended", "active")
        )
        with self._lock, self._connect() as conn:
            cursor = conn.execute(
                """
                UPDATE scheduled_tasks
                SET status = ?, claimed_at = NULL, updated_at = ?
                WHERE tenant_id = ? AND status = ? AND deleted_at IS NULL
                """,
                (target, time.time(), normalized_tenant, source),
            )
            conn.commit()
            return int(cursor.rowcount or 0)


_STORE: ScheduledTaskStore | None = None
_STORE_KEY = ""


def get_scheduled_task_store() -> ScheduledTaskStore:
    global _STORE, _STORE_KEY
    key = str(os.environ.get("TCODE_WORKDIR") or os.getcwd()).strip()
    if _STORE is None or _STORE_KEY != key:
        _STORE = ScheduledTaskStore()
        _STORE_KEY = key
    return _STORE
