"""Common receipt store for the public remote-job example and typed tools."""
from contextlib import contextmanager
import sqlite3
import time


@contextmanager
def database(directory):
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    db = sqlite3.connect(directory / "jobs.sqlite", timeout=30)
    try:
        db.execute(
            "CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, arguments TEXT, status TEXT, ready_at REAL, result TEXT)"
        )
        db.execute("CREATE TABLE IF NOT EXISTS output_plans (id TEXT PRIMARY KEY, manifest TEXT NOT NULL)")
        db.execute(
            "CREATE TABLE IF NOT EXISTS worker_files (id TEXT PRIMARY KEY, credential TEXT, service_id TEXT)"
        )
        db.execute("""CREATE TABLE IF NOT EXISTS activity (
            id TEXT PRIMARY KEY, request_id TEXT, output TEXT, started_ms INTEGER,
            computed_ms INTEGER, finished_ms INTEGER,
            executions INTEGER NOT NULL DEFAULT 0, stops INTEGER NOT NULL DEFAULT 0)""")
        with db:
            yield db
    finally:
        db.close()


def public_status(status):
    return "running" if status in ("authorizing", "computing") else status


def record(directory, job_id):
    # No CREATE, polling-triggered work, or elapsed-time inference in the read path.
    path = directory / "jobs.sqlite"
    if path.is_file():
        from contextlib import closing

        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute("SELECT status,result FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row:
                activity = db.execute(
                    "SELECT started_ms,computed_ms,executions FROM activity WHERE id=?", (job_id,)
                ).fetchone()
                status = public_status(row[0])
                info = {"job_id": job_id, "status": status}
                if status == "failed" and row[1] in ("invalid_arguments", "file_grant_unavailable"):
                    info["reason_code"] = row[1]
                if activity:
                    info.update(zip(("started_ms", "computed_ms", "executions"), activity))
                return info, row[1]
    raise ValueError("job not found")


def authorization_failed(db, identifier):
    # Only a preflight reservation is proof that no computation began.
    if db.execute("""UPDATE jobs SET status='failed', result='file_grant_unavailable'
                     WHERE id=? AND status='authorizing'""", (identifier,)).rowcount:
        db.execute("UPDATE activity SET finished_ms=? WHERE id=?", (time.time_ns() // 1_000_000, identifier))


def defer_file_access(db, identifier, phase, *, clock=time.time):
    # Persist the budget for this step. A rejected grant must not trigger
    # a new request every two seconds forever, including across a restart.
    db.execute("BEGIN IMMEDIATE")
    if not db.execute("SELECT 1 FROM jobs WHERE id=? AND status=?", (identifier, phase)).fetchone():
        return False  # cancellation won the race
    db.execute("""CREATE TABLE IF NOT EXISTS file_retries (
        id TEXT NOT NULL, phase TEXT NOT NULL, failures INTEGER NOT NULL, PRIMARY KEY(id, phase))""")
    db.execute("""INSERT INTO file_retries VALUES (?,?,1)
        ON CONFLICT(id,phase) DO UPDATE SET failures=failures+1""", (identifier, phase))
    failures, = db.execute("SELECT failures FROM file_retries WHERE id=? AND phase=?", (identifier, phase)).fetchone()
    if failures >= 8:
        if phase == "authorizing":
            authorization_failed(db, identifier)
            return False
        # The worker cannot prove a final outcome from an authorization or
        # transport failure. Preserve the receipt and any prepared output.
        db.execute("UPDATE jobs SET status='unknown' WHERE id=?", (identifier,))
        return False
    db.execute("UPDATE jobs SET ready_at=? WHERE id=?", (clock() + min(60, 2**failures), identifier))
    return True


def finish(db, identifier, output, finished_ms):
    db.execute("UPDATE jobs SET status='completed',result=? WHERE id=?", (output, identifier))
    db.execute("UPDATE activity SET finished_ms=? WHERE id=?", (finished_ms, identifier))
    db.execute("DELETE FROM worker_files WHERE id=?", (identifier,))
