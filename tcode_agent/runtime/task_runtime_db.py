"""Task runtime storage and one-time import of the pre-SQLite files."""

from __future__ import annotations

import json
import math
import os
import sqlite3
import sys
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any


EVENT_PAGE_SQL = """
    SELECT seq, payload FROM task_runtime_events
    WHERE scope_id = ? AND runtime_id = ? AND seq > ?
    ORDER BY seq LIMIT ?
"""


def create_schema(conn: sqlite3.Connection) -> None:
    statements = """
        CREATE TABLE IF NOT EXISTS task_runtime_imports (
            scope_id INTEGER PRIMARY KEY,
            workdir TEXT NOT NULL UNIQUE
        );
        CREATE TABLE IF NOT EXISTS task_runtime_records (
            scope_id INTEGER NOT NULL,
            runtime_id TEXT NOT NULL,
            session_id TEXT NOT NULL DEFAULT '',
            runtime_kind TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT '',
            updated_at REAL NOT NULL DEFAULT 0,
            tenant_id TEXT NOT NULL DEFAULT '',
            user_id TEXT NOT NULL DEFAULT '',
            workspace_id TEXT NOT NULL DEFAULT '',
            tracker_task_id TEXT,
            payload TEXT,
            PRIMARY KEY (scope_id, runtime_id),
            FOREIGN KEY (scope_id) REFERENCES task_runtime_imports
        );
        CREATE INDEX IF NOT EXISTS idx_task_runtime_session
            ON task_runtime_records(scope_id, session_id, updated_at DESC);
        CREATE INDEX IF NOT EXISTS idx_task_runtime_owner
            ON task_runtime_records(tenant_id, user_id, workspace_id);
        CREATE INDEX IF NOT EXISTS idx_task_runtime_tracker
            ON task_runtime_records(tracker_task_id) WHERE tracker_task_id IS NOT NULL;
        CREATE TABLE IF NOT EXISTS task_runtime_references (
            scope_id INTEGER NOT NULL,
            runtime_id TEXT NOT NULL,
            reference TEXT NOT NULL,
            PRIMARY KEY (scope_id, runtime_id, reference),
            FOREIGN KEY (scope_id, runtime_id) REFERENCES task_runtime_records
                ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_task_runtime_reference
            ON task_runtime_references(scope_id, reference);
        CREATE TABLE IF NOT EXISTS task_runtime_events (
            position INTEGER PRIMARY KEY,
            scope_id INTEGER NOT NULL,
            runtime_id TEXT NOT NULL,
            seq INTEGER NOT NULL,
            session_id TEXT NOT NULL,
            created_at REAL NOT NULL,
            payload TEXT NOT NULL,
            FOREIGN KEY (scope_id, runtime_id) REFERENCES task_runtime_records
                ON DELETE CASCADE
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_task_runtime_event_seq
            ON task_runtime_events(scope_id, runtime_id, seq);
        CREATE INDEX IF NOT EXISTS idx_task_runtime_event_order
            ON task_runtime_events(scope_id, position);
        CREATE INDEX IF NOT EXISTS idx_task_runtime_event_session
            ON task_runtime_events(scope_id, session_id, position);
        CREATE INDEX IF NOT EXISTS idx_task_runtime_event_recent
            ON task_runtime_events(scope_id, session_id, created_at DESC, position);
    """
    for statement in statements.split(";"):
        if statement.strip():
            conn.execute(statement)


def workspace_path(workdir: str | None) -> Path:
    return Path(workdir or os.environ.get("TCODE_WORKDIR") or os.getcwd()).resolve()


def owner_from_metadata(metadata: dict[str, Any]) -> dict[str, str]:
    candidates = [metadata]
    submit_input = metadata.get("submit_input")
    if isinstance(submit_input, dict):
        candidates.append(submit_input)
        if isinstance(submit_input.get("workspace"), dict):
            candidates.append(submit_input["workspace"])
    if isinstance(metadata.get("owner"), dict):
        candidates.append(metadata["owner"])
    owner = {"tenant_id": "", "user_id": "", "workspace_id": ""}
    for candidate in candidates:
        for field in owner:
            owner[field] = owner[field] or str(candidate.get(field) or "").strip()
    return owner


def reference_values(record: dict[str, Any]) -> set[str]:
    metadata = record.get("metadata")
    values = [record.get("external_id")]
    keys = ("id", "identifier", "job_id", "process_id", "review_id")

    if isinstance(metadata, dict):
        values.extend(metadata.get(key) for key in keys)
        for field in ("external_refs", "result_metadata"):
            nested = metadata.get(field)
            if isinstance(nested, dict):
                values.extend(nested.get(key) for key in (*keys, "sandbox_job_id"))
    return {text for value in values if (text := str(value or "").strip())}


def _encode(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def get_record(conn: sqlite3.Connection, scope_id: int, key: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT payload FROM task_runtime_records WHERE scope_id = ? AND runtime_id = ?",
        (scope_id, key),
    ).fetchone()
    return json.loads(row["payload"]) if row and row["payload"] is not None else None


def save_record(
    conn: sqlite3.Connection, scope_id: int, key: str, record: dict[str, Any],
    previous: dict[str, Any] | None = None,
) -> None:
    metadata = record.get("metadata")
    owner = owner_from_metadata(metadata if isinstance(metadata, dict) else {})
    conn.execute(
        """
        INSERT INTO task_runtime_records (
            scope_id, runtime_id, session_id, runtime_kind, status, updated_at,
            tenant_id, user_id, workspace_id, tracker_task_id, payload
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (scope_id, runtime_id) DO UPDATE SET
            session_id = excluded.session_id, runtime_kind = excluded.runtime_kind,
            status = excluded.status, updated_at = excluded.updated_at, tenant_id = excluded.tenant_id,
            user_id = excluded.user_id, workspace_id = excluded.workspace_id,
            tracker_task_id = excluded.tracker_task_id, payload = excluded.payload
        """,
        (scope_id, key, str(record.get("session_id") or ""),
         str(record.get("runtime_kind") or ""), str(record.get("status") or "").strip().lower(),
         _timestamp(record.get("updated_at")), owner["tenant_id"], owner["user_id"], owner["workspace_id"],
         str(record.get("tracker_task_id") or "") or None, _encode(record)),
    )
    old_refs = reference_values(previous) if previous is not None else set()
    new_refs = reference_values(record)
    conn.executemany(
        "DELETE FROM task_runtime_references WHERE scope_id = ? AND runtime_id = ? AND reference = ?",
        ((scope_id, key, reference) for reference in old_refs - new_refs),
    )
    conn.executemany(
        "INSERT INTO task_runtime_references (scope_id, runtime_id, reference) VALUES (?, ?, ?)",
        ((scope_id, key, reference) for reference in new_refs - old_refs),
    )


def _timestamp(value: Any) -> float:
    try:
        number = float(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return number if math.isfinite(number) else 0.0


def append_event(
    conn: sqlite3.Connection, scope_id: int, key: str, seq: int, event: dict[str, Any],
) -> None:
    conn.execute(
        """
        INSERT INTO task_runtime_events (scope_id, runtime_id, seq, session_id, created_at, payload)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (scope_id, key, seq, str(event.get("session_id") or ""),
         _timestamp(event.get("created_at")), _encode(event)),
    )


def publish_event(
    conn: sqlite3.Connection, scope_id: int, key: str, record: dict[str, Any],
    event: dict[str, Any], previous: dict[str, Any] | None,
) -> None:
    last = conn.execute(
        "SELECT max(seq) FROM task_runtime_events WHERE scope_id = ? AND runtime_id = ?",
        (scope_id, key),
    ).fetchone()[0]
    previous_count = int((previous or {}).get("event_count") or 0)
    # Older versions could publish the counter without successfully appending the event.
    seq = max(last or 0, previous_count, 0) + 1
    record["event_count"] = seq
    save_record(conn, scope_id, key, record, previous)
    append_event(conn, scope_id, key, seq, event)


def _legacy_events(path: Path) -> Iterator[dict[str, Any]]:
    try:
        handle = path.open("rb")
    except FileNotFoundError:
        return
    with handle:
        for line in handle:
            try:
                event = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if isinstance(event, dict):
                yield event


def _scope_id(conn: sqlite3.Connection, workdir: str) -> int | None:
    row = conn.execute(
        "SELECT scope_id FROM task_runtime_imports WHERE workdir = ?", (workdir,),
    ).fetchone()
    return row["scope_id"] if row else None


def _link_legacy_task(conn: sqlite3.Connection, record: dict[str, Any]) -> None:
    if record.get("runtime_kind") != "mcp_job" or record.get("tracker_task_id"):
        return
    metadata = record.get("metadata")
    identifier = str(record.get("external_id") or "")
    if not identifier or not isinstance(metadata, dict):
        return
    row = conn.execute(
        "SELECT task_id, workspace_json FROM tracker_tasks WHERE identifier = ?", (identifier,),
    ).fetchone()
    if row:
        owner = owner_from_metadata(metadata)
        workspace = json.loads(row["workspace_json"])
        if isinstance(workspace, dict) and all(
            value and value == workspace.get(field) for field, value in owner.items()
        ):
            record["tracker_task_id"] = row["task_id"]


def import_legacy(conn: sqlite3.Connection, root: Path) -> int:
    """Import under the caller's write transaction, retaining legacy cursor ordinals."""
    scope_id = _scope_id(conn, str(root))
    if scope_id is not None:
        return scope_id
    scope_id = conn.execute("INSERT INTO task_runtime_imports (workdir) VALUES (?)", (str(root),)).lastrowid
    legacy = root / ".tcode" / "runtime" / "task_runtime"
    try:
        records = json.loads((legacy / "runtimes.json").read_bytes())
    except (FileNotFoundError, ValueError, RecursionError):
        records = {}
    if isinstance(records, dict):
        for key, record in records.items():
            if isinstance(record, dict):
                _link_legacy_task(conn, record)
                save_record(conn, scope_id, key, record)

    sequences: dict[str, int] = {}
    for event in _legacy_events(legacy / "events.jsonl"):
        key = str(event.get("runtime_id") or "")
        if key not in sequences:
            conn.execute(
                "INSERT OR IGNORE INTO task_runtime_records (scope_id, runtime_id) VALUES (?, ?)",
                (scope_id, key),
            )
        seq = sequences.get(key, 0) + 1
        append_event(conn, scope_id, key, seq, event)
        sequences[key] = seq
    return scope_id


@contextmanager
def connection(
    workdir: str, *, write: bool = False, create: bool = True,
) -> Iterator[tuple[sqlite3.Connection, int] | None]:
    from .shared_tracker import SharedTracker

    root = Path(workdir)
    legacy = root / ".tcode" / "runtime" / "task_runtime"
    if not write:
        with SharedTracker._reader(workdir) as conn:
            scope_id = _scope_id(conn, workdir) if conn is not None else None
            if scope_id is not None:
                yield conn, scope_id
                return
            if any((legacy / name).is_file() for name in ("runtimes.json", "events.jsonl")):
                raise RuntimeError("task_import_required")
            if conn is not None and conn.execute(
                "SELECT 1 FROM task_runtime_imports LIMIT 1"
            ).fetchone():
                raise RuntimeError("task_partition_unmapped")
            yield None
        return
    if not create and not SharedTracker.db_path(workdir).is_file():
        yield None
        return
    with closing(SharedTracker._connect(workdir)) as conn:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            scope_id = import_legacy(conn, root) if create else _scope_id(conn, workdir)
            yield (conn, scope_id) if scope_id is not None else None


def event_page(
    conn: sqlite3.Connection, scope_id: int, key: str, after: int, limit: int,
) -> list[tuple[int, dict[str, Any]]]:
    if after > sys.maxsize:
        return []
    return [
        (seq, json.loads(payload))
        for seq, payload in conn.execute(EVENT_PAGE_SQL, (scope_id, key, after, limit))
    ]


def recent_events(conn: sqlite3.Connection, scope_id: int, session_id: str, limit: int) -> list[dict[str, Any]]:
    query = "SELECT payload FROM task_runtime_events WHERE scope_id = ?"
    params: list[str | int] = [scope_id]
    if session_id:
        query += " AND session_id = ?"
        params.append(session_id)
    query += " ORDER BY created_at DESC, position LIMIT ?"
    params.append(min(limit, sys.maxsize))
    events = [json.loads(row["payload"]) for row in conn.execute(query, params)]
    # Earlier event payloads omitted display fields. Read their current records on demand.
    fields = ("title", "external_id", "tool_name")
    records: dict[str, dict[str, Any]] = {}
    for event in events:
        missing = [field for field in fields if field not in event]
        if not missing:
            continue
        key = str(event.get("runtime_id") or "")
        if key not in records:
            row = conn.execute(
                """
                SELECT payload FROM task_runtime_records
                WHERE scope_id = ? AND runtime_id = ? AND session_id = ?
                """,
                (scope_id, key, session_id),
            ).fetchone() if session_id else None
            records[key] = json.loads(row["payload"]) if row and row["payload"] is not None else {}
        event.update({field: records[key].get(field, "") for field in missing})
    return events
