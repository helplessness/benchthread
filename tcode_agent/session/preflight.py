"""Side-effect-free checks shared by startup, foreground and background access."""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import sqlite3
import stat
import threading
from collections import OrderedDict
from contextlib import closing, contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import NamedTuple

from ..file_lock import StateLockBusy, state_thread_lock
from .events import SessionEventIntegrityError, SessionEventStore, _LOCK, _OWNER_FIELDS


class _ArchiveBoundary(NamedTuple):
    hot: str
    cold: bytes


class _WritePrefix(NamedTuple):
    sid: str
    version: int
    size: int
    count: int
    digest: bytes


class _CheckedHistory(NamedTuple):
    stamp: tuple
    archived: bool
    boundary: _ArchiveBoundary | None
    prefix: _WritePrefix | None


# A detected conflict stays quarantined for this process, even if someone removes
# the journal while it is running. A new instance rechecks the sealed boundary.
_blocked: dict[Path, str] = {}
_checked: dict[Path, _CheckedHistory] = {}
_deleted: set[Path] = set()
# Rebuilt by the existing startup verification. This is an index of IDs, never authority.
_retired: dict[Path, tuple] = {}
_guard = threading.RLock()
_directory_scans: ContextVar[dict | None] = ContextVar("journal_directory_scans", default=None)

# The protocol journal can contain dozens of full transcripts. Only its
# transaction and ownership fields matter to subsequent, unrelated appends.
# Never retain payloads, messages or metadata. Only a locked scan with the
# same path, session, schema and exact on-disk prefix can use the index.
_RUNTIME_HEADERS: OrderedDict[Path, tuple[_WritePrefix, bytes]] = OrderedDict()
_HEADER_LIMIT = 1024 * 1024
_HEADER_FIELDS = ("sequence", "event_type", "transaction_id", "transaction_size",
                  "transaction_index", "owner", "idempotency_key")


def _transport(event: dict) -> bool:
    kind = event.get("event_type")
    return isinstance(kind, str) and (kind.startswith(("runtime.v2.", "verification.model.")) or kind == "model.call")


def _remember_headers(path: Path, proof: _WritePrefix | None, events: list) -> None:
    _RUNTIME_HEADERS.pop(path, None)
    if not proof or len(events) > 4096 or not all(map(_transport, events)):
        return
    # Project only ordinary store-generated headers. Historical or custom
    # values may have different types or contain additional fields.
    for row in events:
        owner = row.get("owner")
        if (not isinstance(owner, dict)
                or any(k not in _OWNER_FIELDS or type(v) is not str or len(v) > 128 for k, v in owner.items())
                or any(type(row.get(k)) is not str or len(row[k]) > 240
                       for k in ("event_type", "transaction_id", "idempotency_key"))
                or any(type(row.get(k)) is not int for k in ("sequence", "transaction_size", "transaction_index"))):
            return
    headers = [{k: row.get(k) for k in _HEADER_FIELDS} for row in events]
    blob = SessionEventStore._json_bytes(headers)
    if len(blob) <= _HEADER_LIMIT:
        _RUNTIME_HEADERS[path] = (proof, blob)
        while len(_RUNTIME_HEADERS) > 4 or sum(len(v[1]) for v in _RUNTIME_HEADERS.values()) > _HEADER_LIMIT:
            _RUNTIME_HEADERS.popitem(last=False)


class _WriteScan:
    """Hash the same JSONL bytes being decoded, retaining no messages."""

    def __init__(self, path: Path, sid: str, version: int):
        self.path = path
        self.previous = _checked.get(path)
        self.sid = sid
        self.version = version
        self.size = self.matched = 0
        self.complete = False
        self.digest = hashlib.sha256()

    def resume_transport(self, handle, keys: frozenset[str]) -> list:
        prior = self.previous.prefix if self.previous else None
        cached = _RUNTIME_HEADERS.get(self.path)
        if not (prior and cached and prior == cached[0]
                and prior.sid == self.sid and prior.version == self.version):
            return []
        headers = json.loads(cached[1])
        # A duplicate must return the original, complete event to the caller.
        if keys and any(row["idempotency_key"] in keys for row in headers):
            return []
        digest = hashlib.sha256()
        remaining = prior.size
        while remaining and (chunk := handle.read(min(remaining, 1024 * 1024))):
            digest.update(chunk)
            remaining -= len(chunk)
        if remaining or digest.digest() != prior.digest:
            handle.seek(0)
            return []
        self.digest, self.size, self.matched, self.complete = digest, prior.size, prior.count, True
        return headers

    def update(self, raw: bytes) -> None:
        self.digest.update(raw)
        self.size += len(raw)
        self.complete = raw.endswith(b"\n")
        prior = self.previous.prefix if self.previous else None
        if (prior and self.complete and self.size == prior.size and self.sid == prior.sid
                and prior.version == self.version and self.digest.digest() == prior.digest):
            self.matched = prior.count

    def prefix(self, count: int) -> _WritePrefix | None:
        if self.complete:
            return _WritePrefix(self.sid, self.version, self.size, count, self.digest.digest())
        return None


def write_base_changed(path: Path, digest: bytes) -> bool:
    checked = _checked.get(path)
    return bool(checked and checked.prefix and checked.prefix.digest != digest)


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


def _index_stamp(index: Path) -> tuple:
    stamp = _stamp(index)
    wal, shm, journal = (Path(str(index) + ext) for ext in ("-wal", "-shm", "-journal"))
    if os.path.lexists(journal):
        raise SessionEventIntegrityError("archive_index_recovery_required")
    if not os.path.lexists(wal) and not os.path.lexists(shm):
        return stamp
    # An ordinary read-only SQLite client can leave a zero-byte WAL and
    # its initial 32 KiB shared-memory region. There are no frames to replay.
    # Both files must be regular, unlinked elsewhere and present as a pair.
    if (not os.path.lexists(wal) or not os.path.lexists(shm)
            or _stamp(wal)[2] != 0 or _stamp(shm)[2] != 32 * 1024):
        raise SessionEventIntegrityError("archive_index_recovery_required")
    return stamp


@contextmanager
def read_archive_index(index: Path):
    """Inspect only a stable main database without creating or repairing sidecars."""
    index = index.absolute()
    before = _index_stamp(index)
    with closing(sqlite3.connect(index.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        yield db
    if _index_stamp(index) != before:
        raise SessionEventIntegrityError("session_archive_changed_during_read")


def _archive_index(path: Path, sid: str) -> list[tuple]:
    folder = path.parent / "archive" / path.stem
    if not folder.is_dir() or folder.is_symlink() or folder.parent.is_symlink():
        raise SessionEventIntegrityError("archive_boundary_missing")
    with read_archive_index(path.parent / "archive_index.sqlite3") as db:
        return list(db.execute(
            "SELECT archive_path,line_number,checksum,tenant_id,user_id,workspace_id "
            "FROM events WHERE session_id=? ORDER BY archive_path,line_number", (sid,),
        ))


def _archive_check(path: Path, sid: str, first: dict, collect: tuple[frozenset[str], list] | None = None) -> None:
    folder = path.parent / "archive" / path.stem
    # A verified, terminal purge marker has no history to replay. Cold files
    # can still be awaiting removal after a crash. Never read them as a baseline.
    if first.get("event_type") == "session.deleted" and first.get("payload", {}).get("source") == "workspace.purge":
        if collect is not None:
            raise SessionEventIntegrityError("deleted_session")
        return
    if first.get("event_type") != "session.baseline":
        if folder.exists():
            raise SessionEventIntegrityError("archive_boundary_missing")
        return
    indexed = _archive_index(path, sid)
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
            kinds, matches = collect
            matches.extend(event for event in events if event.get("event_type") in kinds)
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


def _validate_history(sid: str, events: list, workdir, prefix: int, stamp_before, *,
                      collect=None, scan: _WriteScan | None = None) -> None:
    path = _path(sid, workdir)
    if not events:
        raise SessionEventIntegrityError("empty_event_log")
    if prefix:
        SessionEventStore._verify_records(events, sid, prefix)
    else:
        SessionEventStore.verify(events, expected_session_id=sid)
    archived = events[0].get("event_type") == "session.baseline"
    # Only a locked disk read can establish the boundary. Callers of
    # validate() can supply records other than the ones currently on disk.
    boundary = _archive_boundary(path, sid) if archived and stamp_before is not None else None
    if boundary and scan and boundary.hot != scan.digest.hexdigest():
        raise SessionEventIntegrityError("session_log_changed_during_read")
    # Only a writer with the identical verified baseline and all previous
    # bytes may reuse archive verification. Reads/exports always replay it.
    if not (boundary and scan and scan.matched and scan.previous and scan.previous.boundary
            and scan.previous.boundary.cold == boundary.cold and collect is None):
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
    if boundary is not None and _archive_boundary(path, sid) != boundary:
        raise SessionEventIntegrityError("session_archive_changed_during_read")
    stamp = _stamp(path)
    if stamp_before is not None and stamp != stamp_before:
        raise SessionEventIntegrityError("session_log_changed_during_read")
    if projection["deleted"]:
        _deleted.add(path)
        remember_retired(path, events)
    proof = scan.prefix(len(events)) if scan and not projection["deleted"] else None
    if scan:
        _remember_headers(path, proof, events)
    _checked[path] = _CheckedHistory(stamp, archived, boundary, proof)


def _archive_boundary(path: Path, sid: str) -> _ArchiveBoundary:
    # Retain no messages. Check the actual bytes even on filesystems with
    # coarse timestamps, and only this session's rows in the shared index.
    indexed = _archive_index(path, sid)
    folder = path.parent / "archive" / path.stem
    archives = []
    for entry in sorted(folder.iterdir()):
        if not entry.name.endswith(".jsonl.gz"):
            raise SessionEventIntegrityError("archive_pending")
        archives.append((entry.name, _digest(entry)))
    cold = hashlib.sha256(SessionEventStore._json_bytes([sid, archives, indexed])).digest()
    return _ArchiveBoundary(_digest(path), cold)


def check(sid: str, workdir=None, *, creating: bool = False) -> None:
    if not sid:
        return
    path = _path(sid, workdir)
    with state_thread_lock(_LOCK), _guard:
        try:
            sidecars(path)
            if path.exists():
                stamp = _stamp(path)
                checked = _checked.get(path)
                if not creating and checked and checked.stamp == stamp and checked.boundary is not None:
                    # Still take the process lock and observe transaction sidecars.
                    with SessionEventStore._process_lock(sid, workdir=workdir, reading=True):
                        if _archive_boundary(path, sid) != checked.boundary or _stamp(path) != stamp:
                            SessionEventStore._read_raw(sid, workdir=workdir)
                elif (not checked or checked.stamp != stamp or checked.archived
                      or (path.parent / "archive" / path.stem).exists()):
                    # A status lookup between writes used to discard the verified
                    # prefix and replay the archive twice. Continue the same
                    # byte-checked scan on growth. Public reads still replay
                    # everything, and an edit to either prefix forces full checks.
                    grew = bool(checked and checked.prefix and stamp[2] > checked.prefix.size)
                    SessionEventStore._read_raw(sid, workdir=workdir, _for_write=creating or grew,
                                                _append_keys=frozenset())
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


def projectable(sid: str, workdir=None) -> bool:
    """Admit only already verified logs. A history read cannot replay private neighbours."""
    path = _path(sid, workdir)
    try:
        with _guard:
            if path in _blocked or path in _deleted:
                return False
            sidecars(path)
            checked = _checked.get(path)
            if not path.exists():
                return not checked and not (path.parent / "archive" / path.stem).exists()
            return bool(checked and checked.stamp == _stamp(path) and
                        (not checked.boundary or checked.boundary == _archive_boundary(path, sid)))
    except (OSError, ValueError, SessionEventIntegrityError):
        return False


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
