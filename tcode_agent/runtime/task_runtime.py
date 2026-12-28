"""Unified runtime lifecycle records for tools, jobs, workflows, and reviews."""

from __future__ import annotations

import json
import re
import sys
import time
import uuid
from contextlib import nullcontext
from datetime import datetime
from itertools import islice
from typing import Any, Optional

from ..types import ToolResult
from . import task_runtime_db as storage


TASK_RUNTIME_TERMINAL_STATUSES = {"completed", "failed", "cancelled", "blocked"}
TERMINAL_TURN_STATES = frozenset({
    "completed", "partial", "blocked", "failed", "interrupted", "cancelled",
})
TASK_RUNTIME_INSIGHT_STATUSES = (
    "waiting_user",
    "waiting_review",
    "waiting_external",
    "blocked",
    "running",
)
TASK_RUNTIME_KNOWN_STATUSES = (
    "queued",
    "running",
    "waiting_user",
    "waiting_review",
    "waiting_external",
    "collecting",
    "blocked",
    "completed",
    "failed",
    "cancelled",
)
TASK_RUNTIME_LINKED_OPEN_STATUSES = {
    "queued",
    "running",
    "waiting_user",
    "waiting_review",
    "waiting_external",
    "collecting",
}


def task_runtime_id(kind: str, primary_id: str, *, session_id: str = "") -> str:
    normalized_kind = str(kind or "runtime").strip().lower() or "runtime"
    normalized_primary = str(primary_id or "").strip() or f"generated-{uuid.uuid4()}"
    normalized_session = str(session_id or "").strip()
    if normalized_session:
        return f"{normalized_kind}:{normalized_session}:{normalized_primary}"
    return f"{normalized_kind}:{normalized_primary}"


def task_runtime_id_for_tool_call(session_id: str, call_id: str) -> str:
    return task_runtime_id("tool", call_id, session_id=session_id)


def task_runtime_id_for_external_job(identifier: str) -> str:
    return task_runtime_id("mcp_job", identifier)


def task_runtime_id_for_human_review(identifier: str) -> str:
    return task_runtime_id("human_review", identifier)


def task_runtime_id_for_workflow(run_id: str) -> str:
    return task_runtime_id("workflow", run_id)


def compact_runtime_text(
    value: Any,
    *,
    result_budget_tokens: int = 0,
    default_chars: int = 2000,
) -> str:
    text = str(value or "")
    try:
        budget_chars = int(result_budget_tokens or 0) * 4
    except Exception:
        budget_chars = 0
    limit = max(240, min(budget_chars or default_chars, 48_000))
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 24)] + " ...[runtime-truncated]"


def task_runtime_status_for_tool_result(result: ToolResult) -> str:
    metadata = dict(getattr(result, "metadata", {}) or {})
    tool_error = str(getattr(result, "error", "") or "").strip()
    workflow_status = str(metadata.get("status", "") or "").strip().lower()

    if bool(metadata.get("awaiting_input")) or bool(metadata.get("waiting_for_user")):
        return "waiting_user"
    if workflow_status in {
        "awaiting_input",
        "waiting_for_user",
        "needs_parent_input",
        "needs_user_input",
    }:
        return "waiting_user"
    if bool(metadata.get("human_review_required")) or (str(metadata.get("tracker", "")) == "human_review" and not (metadata.get('auto_approved') is True and workflow_status == 'approved')):
        return "waiting_review"
    if workflow_status == "review_pending":
        return "waiting_review"
    # Queries of an existing async job retain accepted_async as provenance.
    # Its explicit terminal result must not remain an open execution forever.
    if workflow_status in {"completed", "failed", "cancelled", "canceled", "terminated"}:
        if workflow_status in {"cancelled", "canceled", "terminated"}:
            return "cancelled"
        return "failed" if tool_error or workflow_status == "failed" else "completed"
    if bool(metadata.get("accepted_async")) or bool(metadata.get("async_stage_refs")):
        return "waiting_external"
    if workflow_status in {"waiting_external_job", "collecting"}:
        return "waiting_external"
    if workflow_status in {"blocked"}:
        return "blocked"
    if tool_error:
        if bool(metadata.get("sandbox_policy_blocked")) or bool(metadata.get("mcp_sandbox_blocked")):
            return "blocked"
        return "failed"
    return "completed"


class TaskRuntimeStore:
    """Runtime lifecycle records stored in the workspace Tracker database."""

    @staticmethod
    def _safe_key(value: str) -> str:
        text = re.sub(r"[^A-Za-z0-9_.:-]+", "_", str(value or "").strip())
        return text[:240] or f"runtime:{uuid.uuid4()}"

    @classmethod
    def _jsonable(cls, value: Any, *, depth: int = 0) -> Any:
        if value is None or isinstance(value, (bool, int, float)):
            return value
        if isinstance(value, str):
            return compact_runtime_text(value, default_chars=4000)
        if depth >= 5:
            return compact_runtime_text(repr(value), default_chars=1000)
        if isinstance(value, dict):
            payload: dict[str, Any] = {}
            for index, (key, item) in enumerate(value.items()):
                if index >= 80:
                    payload["__truncated_keys__"] = len(value) - index
                    break
                payload[compact_runtime_text(key, default_chars=160)] = cls._jsonable(
                    item,
                    depth=depth + 1,
                )
            return payload
        if isinstance(value, (list, tuple, set)):
            payload = [cls._jsonable(item, depth=depth + 1) for item in islice(value, 80)]
            if len(value) > 80:
                payload.append(f"...[{len(value) - 80} more items]")
            return payload
        return compact_runtime_text(repr(value), default_chars=1000)

    @classmethod
    def record_event(
        cls,
        *,
        runtime_id: str,
        runtime_kind: str,
        status: str,
        phase: str = "",
        source: str = "",
        session_id: str = "",
        title: str = "",
        parent_runtime_id: str = "",
        external_id: str = "",
        tool_name: str = "",
        tracker_task_id: str = "",
        metadata: Optional[dict[str, Any]] = None,
        workdir: Optional[str] = None,
        only_if_missing: bool = False,
    ) -> dict[str, Any]:
        key = cls._safe_key(runtime_id)
        workdir = str(storage.workspace_path(workdir))
        with storage.connection(workdir, write=True) as (conn, scope_id):
            existing = storage.get_record(conn, scope_id, key)
            if only_if_missing and existing is not None:
                return existing
            record, event = cls._build_event(
                existing, key=key, runtime_kind=runtime_kind, status=status, phase=phase,
                source=source, metadata=metadata,
                context={
                    "session_id": session_id, "title": title, "parent_runtime_id": parent_runtime_id,
                    "external_id": external_id, "tool_name": tool_name, "tracker_task_id": tracker_task_id,
                },
            )
            storage.publish_event(conn, scope_id, key, record, event, existing)
            return record

    @classmethod
    def _build_event(
        cls,
        existing: dict[str, Any] | None,
        *,
        key: str,
        runtime_kind: str,
        status: str,
        phase: str,
        source: str,
        metadata: dict[str, Any] | None,
        context: dict[str, Any],
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        now = time.time()
        normalized_status = str(status or "running").strip().lower() or "running"
        normalized_phase = str(phase or normalized_status).strip().lower() or normalized_status
        safe_metadata = cls._jsonable(metadata or {})

        record = dict(existing or {"runtime_id": key, "created_at": now, "event_count": 0})
        previous_status = str(record.get("status", "") or "")
        record.update(
            runtime_kind=str(runtime_kind or record.get("runtime_kind") or "").strip(),
            status=normalized_status,
            phase=normalized_phase,
            source=str(source or record.get("source") or "").strip(),
            updated_at=now,
        )
        for field, value in context.items():
            text = str(value or "").strip()
            if text:
                record[field] = text
        if normalized_status in TASK_RUNTIME_TERMINAL_STATUSES:
            record["completed_at"] = now
        record["metadata"] = {
            **dict(record.get("metadata") or {}),
            **(safe_metadata if isinstance(safe_metadata, dict) else {}),
        }

        event = {
            "event_id": f"rt-{uuid.uuid4()}",
            "runtime_id": key,
            "runtime_kind": record.get("runtime_kind", ""),
            "session_id": record.get("session_id", ""),
            "title": record.get("title", ""),
            "external_id": record.get("external_id", ""),
            "tool_name": record.get("tool_name", ""),
            "status": normalized_status,
            "phase": normalized_phase,
            "source": record.get("source", ""),
            "previous_status": previous_status,
            "created_at": now,
            "metadata": safe_metadata,
        }
        record["last_event_id"] = event["event_id"]
        return record, event

    @classmethod
    def get(cls, runtime_id: str, *, workdir: Optional[str] = None) -> Optional[dict[str, Any]]:
        workdir = str(storage.workspace_path(workdir))
        with storage.connection(workdir) as db:
            if db is None:
                return None
            conn, scope_id = db
            return storage.get_record(conn, scope_id, cls._safe_key(runtime_id))

    @classmethod
    def find_by_reference(
        cls, reference: str, *, workdir: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        """Prefer an exact runtime key. Otherwise return up to two alias matches."""
        workdir = str(storage.workspace_path(workdir))
        with storage.connection(workdir) as db:
            if db is None:
                return []
            conn, scope_id = db
            direct = storage.get_record(conn, scope_id, cls._safe_key(reference))
            if direct is not None:
                return [direct]
            rows = conn.execute(
                """
                SELECT r.payload FROM task_runtime_references a
                JOIN task_runtime_records r USING (scope_id, runtime_id)
                WHERE a.scope_id = ? AND a.reference = ? LIMIT 2
                """,
                (scope_id, reference),
            )
            return [json.loads(row["payload"]) for row in rows]

    @classmethod
    def list(
        cls,
        *,
        session_id: str = "",
        runtime_kind: str = "",
        workdir: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        workdir = str(storage.workspace_path(workdir))
        where = ["scope_id = ?", "payload IS NOT NULL"]
        params: list[str | int] = []
        for field, value in (("session_id", session_id), ("runtime_kind", runtime_kind)):
            if value:
                where.append(f"{field} = ?")
                params.append(str(value))
        with storage.connection(workdir) as db:
            if db is None:
                return []
            conn, scope_id = db
            rows = conn.execute(
                "SELECT payload FROM task_runtime_records WHERE "
                + " AND ".join(where) + " ORDER BY updated_at DESC, rowid",
                [scope_id, *params],
            )
            return [json.loads(row["payload"]) for row in rows]

    @classmethod
    def transition_linked_open(
        cls,
        references: Any,
        *,
        status: str,
        phase: str = "",
        source: str = "runtime_reconcile",
        session_id: str = "",
        workdir: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> list[dict[str, Any]]:
        """Transition open runtime rows linked to the same external task/review."""

        raw_references = (
            references
            if isinstance(references, (list, tuple, set))
            else [references]
        )
        wanted = {
            str(value or "").strip()
            for value in raw_references
            if str(value or "").strip()
        }
        if not wanted:
            return []

        workdir = str(storage.workspace_path(workdir))
        normalized_status = str(status or "completed").strip().lower() or "completed"
        normalized_session_id = str(session_id or "").strip()
        transition_metadata = {
            "linked_transition_references": sorted(wanted),
            **dict(metadata or {}),
        }
        references_json = json.dumps(sorted(wanted))
        statuses_json = json.dumps(sorted(TASK_RUNTIME_LINKED_OPEN_STATUSES))
        transitioned = []
        with storage.connection(workdir, write=True, create=False) as db:
            if db is None:
                return []
            conn, scope_id = db
            sql = """
                SELECT runtime_id, payload FROM task_runtime_records
                WHERE scope_id = ? AND status IN (SELECT value FROM json_each(?))
                  AND status != ? AND runtime_id IN (
                    SELECT runtime_id FROM task_runtime_references
                    WHERE scope_id = ? AND reference IN (SELECT value FROM json_each(?))
                  )
            """
            params = [scope_id, statuses_json, normalized_status, scope_id, references_json]
            if normalized_session_id:
                sql += " AND session_id = ?"
                params.append(normalized_session_id)
            rows = conn.execute(sql + " ORDER BY rowid", params).fetchall()
            for key, payload in rows:
                record = json.loads(payload)
                updated, event = cls._build_event(
                    record, key=key,
                    runtime_kind=str(record.get("runtime_kind", "") or "runtime"),
                    status=normalized_status,
                    phase=phase or normalized_status,
                    source=source,
                    context={},
                    metadata=transition_metadata,
                )
                storage.publish_event(conn, scope_id, key, updated, event, record)
                transitioned.append(updated)
        return transitioned

    @classmethod
    def events(
        cls,
        *,
        runtime_id: str = "",
        session_id: str = "",
        workdir: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        workdir = str(storage.workspace_path(workdir))
        where = ["scope_id = ?"]
        params: list[str | int] = []
        if runtime_id:
            where.append("runtime_id = ?")
            params.append(cls._safe_key(runtime_id))
        if session_id:
            where.append("session_id = ?")
            params.append(str(session_id))
        order = "seq" if runtime_id else "position"
        query = (
            "SELECT payload FROM task_runtime_events WHERE "
            + " AND ".join(where) + f" ORDER BY {order}"
        )
        if limit is not None:
            safe_limit = max(0, min(int(limit), sys.maxsize))
            if not safe_limit:
                return []
            query += " DESC LIMIT ?"
            params.append(safe_limit)

        with storage.connection(workdir) as db:
            if db is None:
                return []
            conn, scope_id = db
            events = [json.loads(row["payload"]) for row in conn.execute(query, [scope_id, *params])]
        if limit is not None:
            events.reverse()
        return events

    @classmethod
    def event_page(
        cls, runtime_id: str, start: int, limit: int, *, workdir: Optional[str] = None,
    ) -> list[tuple[int, dict[str, Any]]]:
        workdir = str(storage.workspace_path(workdir))
        with storage.connection(workdir) as db:
            if db is None:
                return []
            conn, scope_id = db
            return storage.event_page(conn, scope_id, cls._safe_key(runtime_id), start, limit)

    @staticmethod
    def _timestamp_seconds(value: Any) -> float:
        """Normalize persisted second/millisecond timestamps for comparisons."""

        try:
            timestamp = float(value or 0.0)
        except (TypeError, ValueError):
            return 0.0
        if timestamp > 10_000_000_000:
            timestamp /= 1000.0
        return max(0.0, timestamp)

    @classmethod
    def _session_outcome_context(
        cls,
        session_metadata: Optional[dict[str, Any]],
    ) -> tuple[str, float]:
        metadata = session_metadata if isinstance(session_metadata, dict) else {}
        last_turn = metadata.get("last_turn")
        delivery = dict(metadata.get("delivery_acceptance") or {})
        if delivery.get("state") == "accepted" and (
            not isinstance(last_turn, dict) or not last_turn.get("final_message_id")
            or last_turn.get("final_message_id") == delivery.get("message_id")
        ):
            return "completed", cls._timestamp_seconds(delivery.get("decided_at"))
        if not isinstance(last_turn, dict):
            return "", 0.0

        extra = last_turn.get("extra")
        extra = extra if isinstance(extra, dict) else {}
        outcome_status = str(
            extra.get("outcome_status") or last_turn.get("state") or ""
        ).strip().lower()
        outcome_at = cls._timestamp_seconds(last_turn.get("updated_at"))
        if outcome_status == "blocked":
            turn_id = str(last_turn.get("turn_id") or "").strip()
            for event in metadata.get("async_completion_events") or []:
                if not isinstance(event, dict) or not turn_id or event.get("origin_turn_id") != turn_id:
                    continue
                if (
                    str(event.get("status") or "").lower() != "completed"
                    or not event.get("output_path")
                ):
                    continue
                try:
                    completed_at = datetime.fromisoformat(str(event.get("updated_at") or "").replace("Z", "+00:00")).timestamp()
                except ValueError:
                    continue
                if completed_at > outcome_at:
                    outcome_status, outcome_at = "completed", completed_at
        return outcome_status, outcome_at

    @classmethod
    def summary_for_session(
        cls,
        session_id: str,
        *,
        workdir: Optional[str] = None,
        item_limit: int = 50,
        event_limit: int = 20,
        session_metadata: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """Return the canonical runtime-insight payload for one session.

        The item feed intentionally focuses on actionable lifecycle states. Terminal
        records remain represented in ``total``/``counts`` and in the event feed.
        """

        normalized_session_id = str(session_id or "").strip()
        workdir = str(storage.workspace_path(workdir))
        connection = storage.connection(workdir) if normalized_session_id or event_limit else nullcontext()
        return cls._summary(normalized_session_id, session_metadata, item_limit, event_limit, connection)

    @classmethod
    def list_summaries(cls, sessions, *, default_workdir: str) -> dict[str, dict[str, Any]]:
        """Read one workspace at a time, closing its snapshot before opening the next."""
        groups = {}
        for session in sessions:
            groups.setdefault(session.workdir or default_workdir, []).append(session)
        result = {}
        for workdir, rows in groups.items():
            with storage.connection(str(storage.workspace_path(workdir))) as snapshot:
                for row in rows:
                    result[row.id] = cls._summary(row.id.strip(), row.metadata, 0, 0, nullcontext(snapshot))
        return result

    @classmethod
    def _summary(cls, normalized_session_id, session_metadata, item_limit, event_limit, connection):
        # The station owns the live job. Its local index is an immutable link,
        # so resolve the queued link and the waiting tool from the same receipt
        # used by the conversation. Never mutate runtime history on a read.
        station_results = {
            event["identifier"]: event["status"]
            for event in ((session_metadata or {}).get("async_completion_events") or [])
            if isinstance(event, dict) and event.get("session_id") == normalized_session_id
            and isinstance(event.get("identifier"), str) and event["identifier"].startswith("exec-")
            and event.get("status") in TASK_RUNTIME_TERMINAL_STATUSES and event.get("delivery_status") == "delivered"
        } if (session_metadata or {}).get("private_site") else {}
        session_outcome_status, session_outcome_updated_at = (
            cls._session_outcome_context(session_metadata)
        )
        finished_turn = session_outcome_status in {"completed", "failed", "interrupted", "cancelled"}
        item_limit = max(0, int(item_limit or 0))
        event_limit = max(0, int(event_limit or 0))
        counts = {status: 0 for status in TASK_RUNTIME_KNOWN_STATUSES}
        active_counts = {status: 0 for status in TASK_RUNTIME_INSIGHT_STATUSES}
        insight_items: list[dict[str, Any]] = []
        resolved_items: list[dict[str, Any]] = []
        recent_events: list[dict[str, Any]] = []
        total = resolved_total = 0
        updated_at = 0.0
        with connection as db:
            if db is not None:
                conn, scope_id = db
                # Keep counts, visible payloads and event hydration on the same snapshot.
                if not conn.in_transaction:
                    conn.execute("BEGIN")
                if normalized_session_id:
                    rows = conn.execute(
                        """
                        SELECT runtime_id, runtime_kind, status, updated_at
                        FROM task_runtime_records
                        WHERE scope_id = ? AND session_id = ? AND payload IS NOT NULL
                        ORDER BY updated_at DESC, rowid
                        """,
                        (scope_id, normalized_session_id),
                    )
                    for key, runtime_kind, status, row_updated_at in rows:
                        if total == 0:
                            updated_at = row_updated_at
                        total += 1
                        if station_results and status in {"queued", "waiting_external"} and runtime_kind in {"mcp_job", "agent_tool"}:
                            info = (storage.get_record(conn, scope_id, key) or {}).get("metadata") or {}
                            if runtime_kind == "mcp_job":
                                status = station_results.get(str(info.get("site_execution") or ""), status)
                            else:
                                tool = info.get("result_metadata") or {}
                                if (isinstance(tool, dict) and tool.get("accepted_async")
                                        and str(tool.get("execution_id") or "") in station_results):
                                    status = "completed"
                        if status:
                            counts[status] = counts.get(status, 0) + 1
                        resolved = finished_turn and (
                            (status == "blocked" and session_outcome_status == "completed")
                            # After a turn ends, only its synchronous tool can be treated as closed.
                            or (status in {"queued", "running"}
                                and runtime_kind.strip().lower() == "agent_tool")
                        ) and 0 < cls._timestamp_seconds(row_updated_at) <= session_outcome_updated_at
                        if resolved:
                            resolved_total += 1
                            target = resolved_items
                        elif status in active_counts:
                            active_counts[status] += 1
                            target = insight_items
                        else:
                            continue
                        if len(target) < item_limit:
                            record = storage.get_record(conn, scope_id, key)
                            if record is not None:
                                target.append(record)
                if event_limit:
                    recent_events = storage.recent_events(conn, scope_id, normalized_session_id, event_limit)

        return {
            "session_id": normalized_session_id,
            "session_outcome_status": session_outcome_status,
            "session_outcome_updated_at": session_outcome_updated_at,
            "total": total,
            "active_total": sum(active_counts.values()),
            "counts": counts,
            "active_counts": active_counts,
            "resolved_counts": {"blocked": resolved_total},
            "items": insight_items,
            "resolved_items": resolved_items,
            "recent_events": recent_events,
            "updated_at": updated_at,
        }
