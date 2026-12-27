"""Side-effect-free checks shared by startup, foreground and background access."""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import sqlite3
import stat
import threading
from contextlib import closing
from contextvars import ContextVar
from pathlib import Path

from ..file_lock import StateLockBusy, state_thread_lock
from .events import SessionEventIntegrityError, SessionEventStore, _LOCK

# A detected conflict stays quarantined for this process, even if someone removes
# the journal while it is running. A new instance rechecks the sealed boundary.
_blocked: dict[Path, str] = {}
_checked: dict[Path, tuple] = {}
_deleted: set[Path] = set()
# Rebuilt by the existing startup verification. This is an index of IDs, never authority.
_retired: dict[Path, tuple] = {}
_guard = threading.RLock()
_directory_scans: ContextVar[dict | None] = ContextVar("journal_directory_scans", default=None)


def retirement_scope(events):
    """Recover the retired generation even when the querying projection is gone."""
    owner = next((e.get("owner") or {} for e in reversed(events) if e.get("event_type") == "session.deleted"), {})
    for event in reversed(events):
        payload = event.get("payload") or {}
        if event.get("event_type") == "session.deleted" and payload.get("source") == "workspace.purge":
            generation = payload.get("generation")
        elif event.get("event_type") in {"session.snapshot", "session.baseline"}:
            snapshot = (payload.get("projection") or payload).get("session") or {}
            generation = (snapshot.get("metadata") or {}).get("workspace_generation")
        else:
            continue
        return (*(owner.get(k) for k in ("tenant_id", "user_id", "workspace_id")), generation)
    return ()


def remember_retired(path, events):
    with _guard:
        _retired[path.absolute()] = retirement_scope(events)


def retired_ids(workdir, key):
    root = SessionEventStore._base_dir(workdir, create=False).absolute()
    with _guard:
        return {p.stem for p, value in _retired.items() if value == key and p.parent == root}


def _stamp(path: Path) -> tuple:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise SessionEventIntegrityError("unsafe_session_file")
    return info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns, info.st_mtime_ns


def _digest(path: Path) -> str:
    _stamp(path)
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def _path(sid, workdir):
    return SessionEventStore.path_for(sid, workdir, create=False).absolute()


def isolate(sid: str, reason: str) -> None:
    _blocked[_path(sid, None)] = reason


def _pending_names(directory: Path, scans):
    """Reuse a directory listing only within a single page and until the next change."""
    try:
        if scans is not None:
            st = directory.lstat()
            stamp = (st.st_dev, st.st_ino, st.st_ctime_ns, st.st_mtime_ns, st.st_size)
            known = scans.get(directory)
            if known and known[0] == stamp:
                return known[1]
        with os.scandir(directory) as entries:
            names = tuple(entry.name for entry in entries
                          if entry.name.endswith(".tmp") or ".txn.tmp" in entry.name)
        if scans is not None:
            scans[directory] = (stamp, names)
        return names
    except FileNotFoundError:
        return ()


def sidecars(path: Path) -> None:
    if path in _blocked:
        raise SessionEventIntegrityError(_blocked[path])
    if path.parent.is_symlink() or path.is_symlink():
        raise SessionEventIntegrityError("unsafe_session_file")
    journal = path.with_suffix(".jsonl.txn")
    if (os.path.lexists(journal) or os.path.lexists(path.with_suffix(".jsonl.tmp"))
            or any(n.startswith(journal.name + ".tmp") or (n.startswith(path.name + ".") and n.endswith(".tmp"))
                   for n in _pending_names(path.parent, _directory_scans.get()))):
        _blocked[path] = "session_transaction_pending"
        raise SessionEventIntegrityError(_blocked[path])


def _archive_check(path: Path, sid: str, first: dict, collect: tuple[str, list] | None = None) -> None:
    folder = path.parent / "archive" / path.stem
    # A verified, terminal purge marker has no history to replay. Cold files
    # can still be awaiting removal after a crash. Never read them as a baseline.
    if first.get("event_type") == "session.deleted" and first.get("payload", {}).get("source") == "workspace.purge":
        if collect is not None:
            raise SessionEventIntegrityError("deleted_session")
        return
    baseline = first.get("event_type") == "session.baseline"
    if not baseline and not folder.exists():
        return
    if not baseline or not folder.is_dir() or folder.is_symlink() or folder.parent.is_symlink():
        raise SessionEventIntegrityError("archive_boundary_missing")
    index = path.parent / "archive_index.sqlite3"
    _stamp(index)
    if any(os.path.lexists(str(index) + ext) for ext in ("-wal", "-shm", "-journal")):
        raise SessionEventIntegrityError("archive_index_recovery_required")
    with closing(sqlite3.connect(index.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        indexed = list(db.execute(
            "SELECT archive_path,line_number,checksum,tenant_id,user_id,workspace_id "
            "FROM events WHERE session_id=? ORDER BY archive_path,line_number", (sid,),
        ))
    actual = []
    latest = first["payload"]["archive"]
    found = False
    for archive in sorted(folder.iterdir()):
        _stamp(archive)
        if not archive.name.endswith(".jsonl.gz"):
            raise SessionEventIntegrityError("archive_pending")
        name = archive.relative_to(path.parent).as_posix()
        with gzip.open(archive, "rb") as stream:
            data = stream.read()
        events = [json.loads(line) for line in data.splitlines()]
        SessionEventStore.verify(events, expected_session_id=sid)
        if collect is not None:
            kind, matches = collect
            matches.extend(event for event in events if event.get("event_type") == kind)
        if name == latest:
            found = True
            key = f"baseline:{len(events)}:{hashlib.sha256(data).hexdigest()}"
            if first.get("idempotency_key") != key:
                raise SessionEventIntegrityError("archive_digest_mismatch")
        for line, event in enumerate(events, 1):
            owner = event.get("owner") or {}
            actual.append((name, line, event["checksum"], *(
                str(owner.get(k) or "") for k in ("tenant_id", "user_id", "workspace_id")
            )))
    if not found or actual != indexed:
        raise SessionEventIntegrityError("archive_index_mismatch")


def validate(sid: str, events: list, workdir=None) -> None:
    _validate_history(sid, events, workdir, 0, None)


def _validate_history(sid: str, events: list, workdir, prefix: int, stamp_before, *, collect=None) -> None:
    path = _path(sid, workdir)
    if not events:
        raise SessionEventIntegrityError("empty_event_log")
    if prefix:
        SessionEventStore._verify_records(events, sid, prefix)
    else:
        SessionEventStore.verify(events, expected_session_id=sid)
    _archive_check(path, sid, events[0], collect)
    owner = {}
    for event in events:
        for key, value in (event.get("owner") or {}).items():
            if key in {"tenant_id", "user_id", "workspace_id"} and value:
                if owner.setdefault(key, value) != value:
                    raise SessionEventIntegrityError("event_owner_conflict")
    projection = SessionEventStore._project_events(sid, events)
    snapshot = projection.get("session") or {}
    if (snapshot.get("id", sid) != sid
            or any(snapshot.get(k) and snapshot[k] != v for k, v in owner.items())):
        raise SessionEventIntegrityError("projection_owner_conflict")
    stamp = _stamp(path)
    if stamp_before is not None and stamp != stamp_before:
        raise SessionEventIntegrityError("session_log_changed_during_read")
    if projection["deleted"]:
        _deleted.add(path)
        remember_retired(path, events)
    _checked[path] = (stamp, events[0].get("event_type") == "session.baseline")


def check(sid: str, workdir=None, *, creating: bool = False) -> None:
    if not sid:
        return
    path = _path(sid, workdir)
    with state_thread_lock(_LOCK), _guard:
        try:
            sidecars(path)
            if path.exists():
                if (_checked.get(path) != (_stamp(path), False)
                        or (path.parent / "archive" / path.stem).exists()):
                    SessionEventStore._read_raw(sid, workdir=workdir, _for_write=creating)
            elif path in _checked or (path.parent / "archive" / path.stem).exists():
                raise SessionEventIntegrityError("session_log_missing")
        except StateLockBusy:
            # Transient contention is not evidence of a damaged journal.
            raise
        except (ValueError, TypeError, KeyError, AttributeError, OSError, EOFError,
                sqlite3.Error, SessionEventIntegrityError) as exc:
            _blocked[path] = "session_recovery_required"
            raise SessionEventIntegrityError(_blocked[path]) from exc
        if creating and path in _deleted:
            raise SessionEventIntegrityError("deleted_session")


def deleted(sid: str, workdir=None) -> bool:
    check(sid, workdir)
    return _path(sid, workdir) in _deleted


def visible(sid: str, workdir=None, *, include_deleted: bool = False) -> bool:
    try:
        return not deleted(sid, workdir) or include_deleted
    except SessionEventIntegrityError:
        return False


def visible_ids(sids, workdir=None) -> list[str]:
    """Check every file and deletion marker. No journal verdict survives the call."""
    token = _directory_scans.set({})
    try:
        if workdir is None:
            return [sid for sid in sids if visible(sid)]
        return [sid for sid in sids if visible(sid, workdir)]
    finally:
        _directory_scans.reset(token)


def candidates(workdir=None) -> set[str]:
    base = SessionEventStore._base_dir(workdir, create=False)
    if not base.is_dir():
        return set()
    if base.is_symlink():
        raise SessionEventIntegrityError("linked_event_directory")
    ids = {p.name.rsplit(".jsonl", 1)[0] for p in base.glob("*.jsonl*")
           if not p.name.endswith(".jsonl.lock")}
    archive = base / "archive"
    if archive.exists():
        if archive.is_symlink():
            raise SessionEventIntegrityError("linked_archive_directory")
        ids.update(p.name for p in archive.iterdir())
    return ids


def scan(workdir=None, *, boundary: dict | None = None) -> dict[str, str]:
    """Return reasons by ID to trusted callers. Never expose IDs in health."""
    ids = candidates(workdir)
    failed = {}
    for sid in ids | set(boundary or {}):
        path = _path(sid, workdir)
        try:
            if (boundary and sid in boundary and (
                    not path.exists() or boundary[sid] != _digest(path))):
                raise SessionEventIntegrityError("session_boundary_mismatch")
            if not path.is_file():
                raise SessionEventIntegrityError("missing_event_log")
            check(sid, workdir)
        except StateLockBusy:
            raise
        except (OSError, SessionEventIntegrityError) as exc:
            failed[sid] = _blocked[path] = str(exc) if isinstance(exc, SessionEventIntegrityError) else "unreadable_session"
    return failed


def seal(workdir, previous: dict) -> dict:
    """Retain older evidence for unresolved IDs instead of blessing current bytes."""
    result = dict(previous)
    failed = scan(workdir)
    for sid in candidates(workdir) | set(failed):
        path = _path(sid, workdir)
        if path not in _blocked and path.is_file():
            result[sid] = _digest(path)
        else:
            result.setdefault(sid, None)
    # Remember orphans even when the offending sidecar disappeared before
    # shutdown. An unproved deletion must not make the identifier reusable.
    folder = SessionEventStore._base_dir(workdir, create=False).absolute()
    for path in tuple(_blocked):
        if path.parent == folder:
            result.setdefault(path.stem, None)
    return result
