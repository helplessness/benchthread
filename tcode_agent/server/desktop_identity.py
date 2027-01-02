"""A single OS owner and a single local principal per enrolled desktop.

The external P0 record remembers whether the atomic rename has happened.
An unmarked installation, or a missing identity after that point, is never
interpreted as a new desktop. No application or model imports in this module.
"""
from __future__ import annotations

import os
import sqlite3
import stat
from contextlib import closing
from pathlib import Path

from ..maintenance.guard import Control
from ..maintenance.paths import Blocked, sync_dir, uid
from ..sqlite_runtime import connect as sqlite_connect

FORMAT = 1
_DATABASES = ('auth.sqlite', 'workspaces.sqlite3')


def _record(owner: Control) -> tuple:
    instance = owner.state["instance_id"]
    if not owner.lease or owner.scope.get("initialization") != instance:
        raise Blocked("desktop_owner_required")
    return FORMAT, instance, uid(), "local", f"local-{instance}"


def _private(path: Path, *, directory: bool = False) -> None:
    info = path.lstat()
    valid = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if not valid or (os.name != "nt" and (info.st_uid != uid() or info.st_mode & 0o022)):
        raise Blocked("desktop_unsafe_identity")


def _verify(path: Path, expected: tuple, *, live=False) -> None:
    try:
        _private(path.parent, directory=True)
        _private(path)
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = path.with_name(path.name + suffix)
            if sidecar.is_symlink() or sidecar.exists():
                _private(sidecar)
                if not live and suffix != "-shm" and sidecar.stat().st_size:
                    raise Blocked("desktop_unsealed_identity")
        # Active writers can have committed tenant status in WAL. Immutable
        # reads are reserved for the sealed pre-start / offline checks.
        query = "?mode=ro" if live else "?mode=ro&immutable=1"
        # Account checks race WAL teardown in the research scheduler and other
        # workspace requests. Share the application-wide SQLite lifecycle lock.
        with closing(sqlite_connect(path.as_uri() + query, uri=True)) as db:
            if db.execute("SELECT * FROM desktop_identity").fetchmany(2) != [expected]:
                raise Blocked("desktop_identity_mismatch")
            if db.execute("SELECT 1 FROM sqlite_schema WHERE name='users'").fetchone():
                if db.execute("SELECT 1 FROM users LIMIT 1").fetchone():
                    raise Blocked("desktop_unexpected_accounts")
                if live and not db.execute("SELECT 1 FROM tenants WHERE id=? AND status='active'",
                                           (expected[-2],)).fetchone():
                    raise Blocked("desktop_inactive_owner")
    except (OSError, sqlite3.Error) as exc:
        raise Blocked("desktop_identity_unavailable") from exc


def verify(owner: Control, *, live=False) -> tuple[str, str]:
    owner.read()
    if owner.scope.get("desktop") != "committed":
        raise Blocked("desktop_identity_uncommitted")
    expected = _record(owner)
    for name in _DATABASES:
        _verify(owner.root / ".tcode" / name, expected, live=live)
    return expected[-2:]


def prepare(owner: Control) -> None:
    """Under the P0 owner lock. An interrupted first launch retains its ID."""
    owner.require_normal()
    from ..workspace_lifecycle import workspace_state_db_path
    if workspace_state_db_path(owner.root) != owner.root / ".tcode/workspaces.sqlite3":
        raise Blocked("desktop_foreign_workspace_store")
    _private(owner.root, directory=True)
    if owner.scope.get("desktop") == "initializing":
        row = _record(owner)
        stage = owner.root / (".creating-" + row[1])
        control = owner.root / ".tcode"
        entries = set(owner.root.iterdir())
        if entries - {stage, control} or len(entries) > 1:
            raise Blocked("desktop_empty_root_required")
        if control not in entries:
            stage.mkdir(mode=0o700, exist_ok=True)
            _private(stage, directory=True)
            if set(stage.iterdir()) - {stage / name for name in _DATABASES}:
                raise Blocked("desktop_unexpected_staging_data")
            for name in _DATABASES:
                path = stage / name
                if not path.exists():
                    with closing(sqlite_connect(path)) as db, db:
                        path.chmod(0o600)
                        db.execute("PRAGMA synchronous=FULL")
                        db.execute("BEGIN IMMEDIATE")
                        db.execute("CREATE TABLE desktop_identity (format INTEGER, instance TEXT PRIMARY KEY,"
                                   " uid INTEGER, tenant_id TEXT, user_id TEXT)")
                        db.execute("INSERT INTO desktop_identity VALUES (?,?,?,?,?)", row)
                _verify(path, row)
            sync_dir(stage)
            stage.rename(control)
            sync_dir(owner.root)
        _private(control, directory=True)
        if set(control.iterdir()) != {control / name for name in _DATABASES}:
            raise Blocked("desktop_unexpected_initial_state")
        for name in _DATABASES:
            _verify(control / name, row)
        owner.change(scope={"desktop": "committed"})
    verify(owner)
