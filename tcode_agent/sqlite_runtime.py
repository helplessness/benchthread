"""SQLite connection lifecycle and journal mode setup."""

from __future__ import annotations

import sqlite3
import stat
import threading
from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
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


@contextmanager
def keep_wal_open(path: Path, *, ready: Callable[[sqlite3.Connection], bool] | None = None) -> Iterator[None]:
    """Keep an existing WAL mapped without retaining a read transaction.

    Repeated last-close checkpoints and rebuilding the shared index can block
    independent request readers. Use rw (never create) so SQLite can perform
    its normal last-close cleanup at shutdown. No request uses this handle.
    """
    try:
        info = path.lstat()
    except OSError:
        info = None
    with ExitStack() as stack:
        if info and stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
            try:
                db = stack.enter_context(closing(connect(
                    path.absolute().as_uri() + "?mode=rw", uri=True, timeout=0, isolation_level=None,
                )))
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA query_only=ON")
                if db.execute("PRAGMA journal_mode").fetchone()[0] != "wal" or (ready is not None and not ready(db)):
                    stack.close()
            except sqlite3.OperationalError:
                # Busy or read-only store. Normal request connections still check it.
                stack.close()
        yield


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
