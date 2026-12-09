"""SQLite connection lifecycle and journal mode setup."""

from __future__ import annotations

import sqlite3
import threading
from time import monotonic, sleep
from typing import Any


SQLITE_CONNECTION_LOCK = threading.RLock()
SQLITE_LIFECYCLE_LOCK = threading.RLock()


class SQLiteConnection(sqlite3.Connection):
    """Serialize native connection teardown across the process."""

    def close(self) -> None:
        with SQLITE_LIFECYCLE_LOCK:
            super().close()

    def __del__(self) -> None:
        # Some callers still rely on collection instead of an explicit close.
        try:
            self.close()
        except Exception:
            pass


def connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
    """Serialize SQLite's Unix VFS open/close lifecycle across stores."""
    kwargs.setdefault("factory", SQLiteConnection)
    with SQLITE_LIFECYCLE_LOCK:
        return sqlite3.connect(*args, **kwargs)


def enable_wal(connection: sqlite3.Connection, *, timeout: float) -> None:
    """Enable WAL, retrying concurrent mode changes that bypass SQLite's busy handler."""
    deadline = monotonic() + timeout
    while True:
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            return
        except sqlite3.OperationalError as exc:
            if (getattr(exc, "sqlite_errorcode", 0) & 0xFF) != sqlite3.SQLITE_BUSY:
                raise
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise
            sleep(min(0.05, remaining))
