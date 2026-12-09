"""Fail-open facade for writing ResearchEvents from runtime hooks."""

from __future__ import annotations

import json
import os
import threading
from collections import Counter
from contextlib import contextmanager
from dataclasses import fields
from itertools import batched, islice
from pathlib import Path
from typing import BinaryIO, Iterable

from ..atomic_storage import atomic_output
from ..file_lock import lock_file, unlock_file
from ..sqlite_runtime import connect as sqlite_connect
from .config import ResearchSettings, load_research_settings
from .models import ResearchEvent, ResearchEventInput, sanitize_value, utc_now_iso
from .store import ResearchEventStore


_ROUTING_RETRY_LOCK = threading.RLock()
_ROUTING_RETRY_WORKDIRS: dict[str, int] = {}
_APPEND_BATCH_SIZE = 64
_DEAD_LETTER_CHUNK_BYTES = 64 * 1024
_EVENT_INPUT_FIELDS = {item.name for item in fields(ResearchEventInput)}


@contextmanager
def _dead_letter_transaction(path: Path):
    """Serialize appends with maintenance that may stream a large file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(path.suffix + ".lock").open("a+b") as guard:
        lock_file(guard)
        try:
            yield
        finally:
            unlock_file(guard)


def _copy_and_count_lines(source: BinaryIO, target: BinaryIO | None = None) -> int:
    count = 0
    last_byte = b""
    for chunk in iter(lambda: source.read(_DEAD_LETTER_CHUNK_BYTES), b""):
        if target is not None:
            target.write(chunk)
        count += chunk.count(b"\n")
        last_byte = chunk[-1:]
    return count + int(last_byte not in (b"", b"\n"))


def _dead_letter_input(line: bytes) -> dict | None:
    try:
        envelope = json.loads(line.decode("utf-8"))
    except (ValueError, RecursionError):
        return None
    data = envelope.get("event_input") if isinstance(envelope, dict) else None
    return data if isinstance(data, dict) else None


class ResearchEventSink:
    @classmethod
    def append(
        cls,
        event_input: ResearchEventInput,
        *,
        workdir: str | None = None,
        settings: ResearchSettings | None = None,
    ) -> ResearchEvent | None:
        persisted, _created = cls.append_with_status(
            event_input,
            workdir=workdir,
            settings=settings,
        )
        return persisted

    @classmethod
    def append_with_status(
        cls,
        event_input: ResearchEventInput,
        *,
        workdir: str | None = None,
        settings: ResearchSettings | None = None,
    ) -> tuple[ResearchEvent | None, bool]:
        """Append one event and avoid replaying projections for duplicates."""

        resolved = settings or load_research_settings()
        if not resolved.journal_active:
            return None, False
        try:
            event = event_input.build(resolved)
            persisted, created = ResearchEventStore.append(
                event,
                workdir=workdir,
                settings=resolved,
                return_status=True,
            )
            if created:
                cls._dispatch_attribution(persisted, workdir=workdir, settings=resolved)
            if resolved.routing_active:
                cls._retry_routing_after_append(
                    (persisted.tenant_id, persisted.user_id, persisted.workspace_id),
                    workdir=workdir, settings=resolved,
                )
            return persisted, created
        except Exception as exc:
            cls._write_dead_letter(
                event_input,
                exc,
                workdir=workdir,
                settings=resolved,
            )
            if not resolved.write_fail_open:
                raise
            return None, False

    @staticmethod
    def _dispatch_attribution(event: ResearchEvent, *, workdir: str | None, settings: ResearchSettings) -> None:
        if not (settings.attribution_shadow_active and settings.attribution_auto_dispatch):
            return
        try:
            from .attribution import AttributionShadowDispatcher

            AttributionShadowDispatcher.submit(event, workdir=workdir, settings=settings)
        except Exception:
            pass

    @classmethod
    def _retry_routing_after_append(cls, owner, *, workdir, settings, limit=20) -> None:
        cls._remember_routing_workdir(workdir)
        try:
            cls.retry_pending_routing(workdir=workdir, settings=settings, owner=owner, limit=limit)
        except Exception:
            # The event and its outbox row were committed together.
            import logging
            logging.getLogger(__name__).exception("Research routing retry deferred")

    @classmethod
    def _remember_routing_workdir(cls, workdir):
        root = os.path.abspath(workdir or os.getcwd())
        with _ROUTING_RETRY_LOCK:
            _ROUTING_RETRY_WORKDIRS[root] = _ROUTING_RETRY_WORKDIRS.get(root, 0) + 1
        return root

    @classmethod
    def discover_routing_workspaces(cls, workdirs, *, settings=None) -> int:
        """Restore the retry registry from durable outboxes without creating stores."""
        import sqlite3
        resolved = settings or load_research_settings()
        if not resolved.routing_active:
            return 0
        found = 0
        for root in dict.fromkeys(str(path) for path in workdirs if path):
            path = resolved.database_path(root)
            if not path.is_file():
                continue
            try:
                conn = sqlite_connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)
                try:
                    exists = conn.execute("SELECT 1 FROM sqlite_master WHERE name='research_routing_outbox'").fetchone()
                    pending = exists and conn.execute("SELECT 1 FROM research_routing_outbox LIMIT 1").fetchone()
                finally:
                    conn.close()
                if pending:
                    cls._remember_routing_workdir(root)
                    found += 1
            except sqlite3.Error:
                # Retain this existing database for a later retry after a lock
                # or transient read failure, rather than silently forgetting it.
                cls._remember_routing_workdir(root)
        return found

    @classmethod
    def retry_routing_workspaces(cls, *, settings=None):
        """Bounded background pass over workspaces with durable pending work."""
        from pathlib import Path
        resolved = settings or load_research_settings()
        with _ROUTING_RETRY_LOCK:
            roots = list(_ROUTING_RETRY_WORKDIRS)[:100]
            # Rotate a bounded pass so persistent failures cannot starve later workspaces.
            for root in roots:
                _ROUTING_RETRY_WORKDIRS[root] = _ROUTING_RETRY_WORKDIRS.pop(root)
        for root in roots:
            try:
                if not Path(resolved.database_path(root)).is_file():
                    with _ROUTING_RETRY_LOCK:
                        _ROUTING_RETRY_WORKDIRS.pop(root, None)
                    continue
                cls.retry_pending_routing(workdir=root, settings=resolved)
            except Exception:
                import logging
                logging.getLogger(__name__).exception("Research routing retry failed for workspace")

    @classmethod
    def retry_pending_routing(cls, *, workdir=None, settings=None, owner=None, limit=20) -> int:
        """Retry durable projection work; duplicate Journal delivery is harmless."""
        resolved = settings or load_research_settings()
        if not resolved.routing_active:
            return 0
        root = cls._remember_routing_workdir(workdir)
        with _ROUTING_RETRY_LOCK:
            generation = _ROUTING_RETRY_WORKDIRS[root]
        from .routing_store import ResearchRoutingStore
        ResearchEventStore.ensure_initialized(workdir, settings=resolved)
        conn = ResearchEventStore._connect(workdir, settings=resolved)
        completed = 0
        try:
            where = "WHERE e.tenant_id=? AND e.user_id=? AND e.workspace_id=?" if owner else ""
            rows = conn.execute(
                "SELECT e.* FROM research_routing_outbox o JOIN research_events e USING(event_id) "
                + where + " ORDER BY o.attempts, e.ingested_at LIMIT ?",
                (*tuple(owner or ()), max(1, min(limit, 100))),
            ).fetchall()
            for row in rows:
                event = ResearchEvent.from_row(row)
                try:
                    ResearchRoutingStore.inherit_event(event, workdir=workdir, settings=resolved)
                except Exception as exc:
                    conn.execute("UPDATE research_routing_outbox SET attempts=attempts+1, last_error=? WHERE event_id=?", (str(exc)[:1000], event.event_id))
                else:
                    conn.execute("DELETE FROM research_routing_outbox WHERE event_id=?", (event.event_id,))
                    completed += 1
            remaining = conn.execute("SELECT 1 FROM research_routing_outbox LIMIT 1").fetchone()
            if remaining is None:
                with _ROUTING_RETRY_LOCK:
                    if _ROUTING_RETRY_WORKDIRS.get(root) == generation:
                        _ROUTING_RETRY_WORKDIRS.pop(root, None)
        finally:
            conn.close()
        return completed

    @classmethod
    def append_many(
        cls,
        event_inputs: Iterable[ResearchEventInput],
        *,
        workdir: str | None = None,
        settings: ResearchSettings | None = None,
    ) -> list[ResearchEvent]:
        resolved = settings or load_research_settings()
        if not resolved.journal_active:
            return []
        result: list[ResearchEvent] = []
        for chunk in batched(event_inputs, _APPEND_BATCH_SIZE):
            try:
                persisted = ResearchEventStore.append_many(
                    [event_input.build(resolved) for event_input in chunk],
                    workdir=workdir, settings=resolved,
                )
            except Exception:
                # A failed batch was rolled back. Keep per-event dead letters and
                # let good events through even when a later input is invalid.
                for event_input in chunk:
                    event = cls.append(event_input, workdir=workdir, settings=resolved)
                    if event is not None:
                        result.append(event)
                continue
            owners: Counter[tuple[str, str, str]] = Counter()
            for event, created in persisted:
                result.append(event)
                if created:
                    cls._dispatch_attribution(event, workdir=workdir, settings=resolved)
                if resolved.routing_active:
                    owners[(event.tenant_id, event.user_id, event.workspace_id)] += 1
            for owner, count in owners.items():
                cls._retry_routing_after_append(owner, workdir=workdir, settings=resolved, limit=max(20, count))
        return result

    @classmethod
    def _write_dead_letter(
        cls,
        event_input: ResearchEventInput,
        error: BaseException,
        *,
        workdir: str | None,
        settings: ResearchSettings,
    ) -> None:
        try:
            path = settings.dead_letter_path(workdir)
            payload = sanitize_value(
                {
                    "failed_at": utc_now_iso(),
                    "error_type": type(error).__name__,
                    "error": str(error),
                    "event_input": event_input.__dict__,
                },
                max_string_chars=settings.content_preview_chars,
                store_content_preview=settings.store_content_preview,
            )
            record = (json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
            with _dead_letter_transaction(path):
                descriptor = os.open(path, os.O_CREAT | os.O_RDWR | os.O_APPEND, 0o600)
                with os.fdopen(descriptor, "a+b") as handle:
                    if handle.seek(0, os.SEEK_END):
                        handle.seek(-1, os.SEEK_END)
                        if handle.read(1) != b"\n":
                            handle.write(b"\n")
                    handle.write(record)
                try:
                    path.chmod(0o600)
                except OSError:
                    pass
        except Exception:
            pass


class ResearchDeadLetterReplayer:
    """Replay only sanitized, owner-scoped facts; never execute stored content."""

    @classmethod
    def health(
        cls,
        *,
        workdir: str | None = None,
        settings: ResearchSettings | None = None,
    ) -> dict[str, int | bool]:
        resolved = settings or load_research_settings()
        path = resolved.dead_letter_path(workdir)
        try:
            with path.open("rb") as source:
                return {
                    "exists": True,
                    "line_count": _copy_and_count_lines(source),
                    "size_bytes": os.fstat(source.fileno()).st_size,
                }
        except FileNotFoundError:
            return {"exists": False, "line_count": 0, "size_bytes": 0}
        except OSError:
            return {"exists": True, "line_count": -1, "size_bytes": -1}

    @classmethod
    def delete_workspace_data(
        cls,
        *,
        tenant_id: str,
        user_id: str,
        workspace_id: str,
        workdir: str | None = None,
        settings: ResearchSettings | None = None,
    ) -> int:
        """Remove dead-letter entries belonging to one exact workspace owner."""

        resolved = settings or load_research_settings()
        path = resolved.dead_letter_path(workdir)
        if not path.exists():
            return 0
        owner = {
            "tenant_id": str(tenant_id or "").strip(),
            "user_id": str(user_id or "").strip(),
            "workspace_id": str(workspace_id or "").strip(),
        }
        if any(not value for value in owner.values()):
            raise ValueError("tenant_id, user_id and workspace_id are required")
        removed = 0
        with _dead_letter_transaction(path):
            if not path.exists():
                return 0
            with atomic_output(path, binary=True, mode=0o600) as retained:
                with path.open("rb") as source:
                    for line in source:
                        event_input = _dead_letter_input(line)
                        if event_input is not None and all(
                            str(event_input.get(key) or "").strip() == value
                            for key, value in owner.items()
                        ):
                            removed += 1
                        else:
                            retained.write(line)
        return removed

    @classmethod
    def replay(
        cls,
        *,
        tenant_id: str,
        user_id: str,
        workspace_id: str,
        workdir: str | None = None,
        limit: int = 100,
        settings: ResearchSettings | None = None,
    ) -> dict[str, int]:
        resolved = settings or load_research_settings()
        path = resolved.dead_letter_path(workdir)
        report = {
            "scanned": 0,
            "replayed": 0,
            "retained": 0,
            "invalid": 0,
            "foreign_owner": 0,
            "failed": 0,
        }
        if not path.exists():
            return report
        bounded_limit = max(1, min(int(limit or 100), 5000))
        owner = (tenant_id, user_id, workspace_id)
        with _dead_letter_transaction(path):
            if not path.exists():
                return report
            with atomic_output(path, binary=True, mode=0o600) as retained:
                with path.open("rb") as source:
                    for line in islice(source, bounded_limit):
                        report["scanned"] += 1
                        outcome = cls._replay_line(line, owner, workdir=workdir, settings=resolved)
                        report[outcome] += 1
                        if outcome != "replayed":
                            retained.write(line)
                            report["retained"] += 1
                    report["retained"] += _copy_and_count_lines(source, retained)
        return report

    @staticmethod
    def _replay_line(line: bytes, owner: tuple[str, str, str], *, workdir, settings) -> str:
        data = _dead_letter_input(line)
        if data is None:
            return "invalid"
        try:
            event_input = ResearchEventInput(**{key: value for key, value in data.items() if key in _EVENT_INPUT_FIELDS})
            built_event = event_input.build(settings)
        except Exception:
            return "invalid"
        if (built_event.tenant_id, built_event.user_id, built_event.workspace_id) != owner:
            return "foreign_owner"
        try:
            event = ResearchEventStore.append(built_event, workdir=workdir, settings=settings)
        except Exception:
            return "failed"
        if settings.attribution_shadow_active:
            try:
                from .attribution import AttributionShadowDispatcher

                AttributionShadowDispatcher.submit(event, workdir=workdir, settings=settings)
            except Exception:
                pass
        return "replayed"
