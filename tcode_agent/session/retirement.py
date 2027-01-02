"""Remove already tombstoned workspace history. Never turn a live session into a tombstone."""

import os
import re
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from ..file_lock import state_thread_lock
from . import preflight
from .events import SessionEventIntegrityError, SessionEventStore as Events, _LOCK, _WRITE_HEADS


def _archives(base, sid, owner, *, revisions):
    """Delete exact-owner index rows and their content-linked FTS entries together."""
    table, index, pattern = (
        ("revisions", "index.sqlite3", r"revision-\d+\.json\.gz") if revisions
        else ("events", "archive_index.sqlite3", r"\d+-seq-\d+\.jsonl\.gz")
    )
    folder, path = base / "archive" / sid, base / index
    if folder.resolve() != folder or path.resolve() != path:
        raise SessionEventIntegrityError("linked_session_archive")
    members = list(folder.iterdir()) if folder.exists() else []
    for member in members:
        preflight._stamp(member)
        if not re.fullmatch(pattern, member.name):
            raise SessionEventIntegrityError("unverified_session_archive")
    if path.exists():
        for suffix in ("", "-shm", "-wal", "-journal"):
            side = Path(str(path) + suffix)
            if os.path.lexists(side):
                preflight._stamp(side)
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=5)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                f"SELECT id,archive_path,tenant_id,user_id,workspace_id FROM {table} WHERE session_id=?", (sid,),
            ).fetchall()
            if any(tuple(row[2:]) != owner or Path(row[1]).parent != Path("archive") / sid for row in rows):
                raise SessionEventIntegrityError("session_archive_owner_conflict")
            db.executemany(f"DELETE FROM {table}_fts WHERE rowid=?", [(row[0],) for row in rows])
            db.execute(f"DELETE FROM {table} WHERE session_id=?", (sid,))
    for member in members:
        member.unlink()
    if folder.exists():
        folder.rmdir()
        Events._fsync_directory(folder.parent)


def _replace_history(path, sid, events, generation):
    # Persist the deletion before removing its cold archives. A crash here
    # leaves a terminal marker whose cleanup is re-entered by workspace recovery.
    last = next(e for e in reversed(events) if e["event_type"] == "session.deleted")
    marker = dict(last, sequence=1, transaction_index=1, transaction_size=1, metadata={},
                  payload={"source": "workspace.purge", "generation": generation},
                  idempotency_key="workspace.purge", causation_id="")
    marker["checksum"] = Events._checksum(marker)
    Events.verify([marker], expected_session_id=sid)
    if events == [marker]:
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".purge-", delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(Events._json_bytes(marker) + b"\n")
            handle.flush()
            os.fsync(handle.fileno())
            handle.close()
            os.replace(temporary, path)
            _WRITE_HEADS.pop((path.absolute(), sid), None)
            Events._fsync_directory(path.parent)
        finally:
            temporary.unlink(missing_ok=True)


def erase_deleted_history(workdir, context, generation, session_ids):
    from .. import desktop_scope
    from ..server.workdirs import workspace_state

    state = workspace_state(workdir, context)
    if not state or state["status"] != "purging" or state["generation"] != generation + 1:
        raise SessionEventIntegrityError("workspace_not_fenced")
    owner = (context.tenant_id, context.user_id, context.workspace_id)
    scope = (*owner, generation if desktop_scope.managed() else None)
    for sid in sorted(set(session_ids) | preflight.retired_ids(workdir, scope)):
        _erase_retired(workdir, scope, sid)


def _erase_retired(workdir, scope, sid, *, expected_stamp=None):
    """The same permanent marker survives both individual and workspace cleanup."""
    if not sid or sid in {".", ".."} or Events._safe_session_id(sid) != sid:
        raise SessionEventIntegrityError("unsafe_session_id")
    base = Path(workdir).resolve() / ".tcode"
    path = Events.path_for(sid, workdir=workdir, create=False)
    if path.resolve() != base / "session_events" / (sid + ".jsonl"):
        raise SessionEventIntegrityError("linked_session_history")
    with state_thread_lock(_LOCK), Events._process_lock(sid, workdir=workdir):
        stamp = preflight._stamp(path)
        if expected_stamp is not None and stamp != expected_stamp:
            raise SessionEventIntegrityError("session_changed")
        events = Events._read_raw(sid, workdir=workdir)
        if preflight.retirement_scope(events) != scope or not Events._project_events(sid, events)["deleted"]:
            raise SessionEventIntegrityError("unverified_session_retirement")
        _replace_history(path, sid, events, scope[-1])
        for revision in (False, True):
            root = base / ("session_revisions" if revision else "session_events")
            _archives(root, sid, scope[:3], revisions=revision)
        preflight.check(sid, workdir)
        return preflight._stamp(path)[2]
