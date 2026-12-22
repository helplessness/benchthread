"""Check session history before reusing a verified GUI checkpoint."""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import sqlite3
import stat
from contextlib import closing
from pathlib import Path

from .events import SessionEventIntegrityError, SessionEventStore


def _stamp(path: Path) -> tuple:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise SessionEventIntegrityError("unsafe_session_file")
    return info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns, info.st_mtime_ns


def _path(sid, workdir):
    return SessionEventStore.path_for(sid, workdir, create=False).absolute()


def _archive_check(path: Path, sid: str, first: dict, collect: tuple[str, list] | None = None) -> None:
    folder = path.parent / "archive" / path.stem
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


def check(sid: str, workdir=None, *, creating: bool = False) -> None:
    """Read-only checks never populate the writer cache."""
    if creating:
        SessionEventStore._read_raw(sid, workdir=workdir, _for_write=True)
    else:
        SessionEventStore.list(sid, workdir=workdir)
