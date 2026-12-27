"""UI read receipts, independent of task snapshots and their persistence lock."""

from contextlib import closing

from .store_sqlite import SessionSQLiteStore
from ..sqlite_runtime import connect


def _connect():
    path = SessionSQLiteStore.db_path().with_name("notification-reads.sqlite")
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = connect(str(path), timeout=2)
    connection.execute(
        "CREATE TABLE IF NOT EXISTS reads (session_id TEXT, event_id TEXT, "
        "read_at TEXT NOT NULL, PRIMARY KEY(session_id, event_id))"
    )
    return connection


def read_receipts(session_ids):
    """One live snapshot for the requested sessions. Only the writer initializes storage."""
    receipts = {}
    ids = tuple(dict.fromkeys(session_ids))
    path = SessionSQLiteStore.db_path().with_name("notification-reads.sqlite")
    if not ids or not path.exists():
        return receipts
    with closing(connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        db.execute("BEGIN")
        if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='reads'").fetchone():
            return receipts
        for offset in range(0, len(ids), 400):
            group = ids[offset:offset + 400]
            marks = ",".join("?" for _ in group)
            for sid, event_id, stamp in db.execute(
                f"SELECT session_id, event_id, read_at FROM reads WHERE session_id IN ({marks})", group
            ):
                receipts[(sid, event_id)] = stamp
    return receipts


def apply_reads(session_id, events, *, receipts=None):
    if not events:
        return events
    if receipts is None:
        receipts = read_receipts([session_id])
    return [{**event, "read_at": receipts.get((session_id, str(event.get("id", ""))), event.get("read_at", ""))}
            for event in events]


def record_reads(events):
    if not events:
        return 0
    with closing(_connect()) as connection, connection:
        before = connection.total_changes
        connection.executemany("INSERT OR IGNORE INTO reads VALUES (?, ?, ?)", events)
        return connection.total_changes - before
