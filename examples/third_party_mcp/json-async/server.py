"""Loopback-only remote-job demo. Requires FastMCP, not BenchThread or Artifact."""

import asyncio
import json
import os
import sqlite3
import time
from contextlib import asynccontextmanager, closing, contextmanager, suppress
from pathlib import Path
from uuid import uuid4

from fastmcp import FastMCP

STATE = Path(os.environ.get("JSON_ASYNC_DB", "json-async-jobs.sqlite")).expanduser()
# Optional demonstration window for the *real* cancellation path. Keep the
# original job schema and immediate execution default for existing installs.
DELAY = min(300, max(0, int(os.environ.get("JSON_ASYNC_DELAY_SECONDS", "0"))))


@contextmanager
def database():
    STATE.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(STATE, timeout=5)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS jobs (
            request_id TEXT PRIMARY KEY, job_id TEXT UNIQUE NOT NULL,
            numbers TEXT NOT NULL, result INTEGER)""")
        db.execute("""CREATE TABLE IF NOT EXISTS executions(
            job_id TEXT PRIMARY KEY, started_ms INTEGER NOT NULL, finished_ms INTEGER NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS schedule(
            job_id TEXT PRIMARY KEY, ready_at INTEGER NOT NULL, cancelled INTEGER NOT NULL DEFAULT 0)""")
        yield db


def complete_one():
    # ponytail: one short SQLite transaction suffices for this tiny pure calculation;
    # real long calculations need a separate executor, outside the DB transaction.
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            """SELECT j.job_id, j.numbers FROM jobs j LEFT JOIN schedule s USING(job_id)
               WHERE j.result IS NULL AND COALESCE(s.cancelled,0)=0
               AND COALESCE(s.ready_at,0)<=? ORDER BY j.rowid LIMIT 1""", (time.time(),)
        ).fetchone()
        if row:
            began = time.time_ns() // 1_000_000
            db.execute("UPDATE jobs SET result=? WHERE job_id=?", (sum(json.loads(row[1])), row[0]))
            db.execute("INSERT INTO executions VALUES(?,?,?)", (row[0], began, time.time_ns() // 1_000_000))


@asynccontextmanager
async def lifespan(_server):
    # Initialize the durable queue before requests can arrive, including read-only queries.
    with database():
        pass

    async def worker():
        while True:
            await asyncio.sleep(1)
            await asyncio.to_thread(complete_one)

    task = asyncio.create_task(worker())
    try:
        yield {}
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


auth = None
if token := os.environ.get("JSON_ASYNC_TOKEN"):
    from fastmcp.server.auth.providers.jwt import StaticTokenVerifier

    auth = StaticTokenVerifier(tokens={token: {"client_id": "site", "scopes": []}})
mcp = FastMCP("JSON async sum", lifespan=lifespan, auth=auth)


if token:
    @mcp.resource("tcode://async-target/v1", mime_type="application/json")
    def station_declaration() -> dict:
        """Publish the same tool schema as the bundled, preconfigured target."""
        manifest = Path(__file__).parent / "plugin/async-targets.json"
        target, = json.loads(manifest.read_text(encoding="utf-8"))["targets"]
        return dict(version=1, server="numbers", label="整数求和",
                    execution=target["execution"], tools=target["tools"])


@mcp.tool
def submit_sum(request_id: str, tool: str, arguments: dict) -> dict:
    """Persist the request and return its job ID without waiting for computation."""
    numbers = arguments.get("numbers")
    if (
        tool != "sum_numbers"
        or set(arguments) != {"numbers"}
        or not isinstance(numbers, list)
        or not 1 <= len(numbers) <= 100
        or any(type(n) is not int or abs(n) > 1_000_000 for n in numbers)
        or not 1 <= len(request_id) <= 128
    ):
        raise ValueError("sum_numbers requires 1–100 integers in [-1000000, 1000000]")
    payload = json.dumps(numbers)
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            """SELECT job_id, numbers, result, cancelled FROM jobs LEFT JOIN schedule USING(job_id)
               WHERE request_id=?""", (request_id,)
        ).fetchone()
        if row:
            if row[1] != payload:
                raise ValueError("request_id already used with different numbers")
            return {"job_id": row[0], "status": _status(row[2], row[3])}
        job_id = uuid4().hex
        db.execute("INSERT INTO jobs VALUES (?, ?, ?, NULL)", (request_id, job_id, payload))
        db.execute("INSERT INTO schedule(job_id,ready_at) VALUES(?,?)", (job_id, time.time() + DELAY))
    return {"job_id": job_id, "status": "queued"}


def _status(result, cancelled):
    return "completed" if result is not None else "cancelled" if cancelled else "queued"


@mcp.tool
def cancel_sum(job_id: str) -> dict:
    """Cancel a queued calculation, or report its already committed outcome."""
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT result FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        if not row:
            raise ValueError("job not found")
        if row[0] is None:
            db.execute("""INSERT INTO schedule VALUES(?,0,1)
                       ON CONFLICT(job_id) DO UPDATE SET cancelled=1""", (job_id,))
        return {"job_id": job_id, "status": _status(row[0], True)}


def record(*, job_id=None, request_id=None):
    column, value = ("request_id", request_id) if request_id else ("job_id", job_id)
    with closing(sqlite3.connect(STATE.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute(
            f"""SELECT j.job_id,j.result,e.started_ms,e.finished_ms,s.cancelled
                 FROM jobs j LEFT JOIN executions e USING(job_id)
                 LEFT JOIN schedule s USING(job_id) WHERE j.{column}=?""",
            (value,),
        ).fetchone()
    if not row:
        raise ValueError("job not found")
    return row


@mcp.tool
def lookup_sum(request_id: str) -> dict:
    """Recover the receipt for an already recorded request. Never create a job."""
    job_id, result, _, _, cancelled = record(request_id=request_id)
    return {"request_id": request_id, "job_id": job_id, "status": _status(result, cancelled)}


@mcp.tool
def get_sum_status(job_id: str) -> dict:
    _, result, started, finished, cancelled = record(job_id=job_id)
    return {
        "job_id": job_id,
        "status": _status(result, cancelled),
        **({"started_ms": started, "computed_ms": finished, "executions": 1} if started is not None else {}),
    }


RESULT_URI = "ui://numbers/sum.html"


@mcp.resource(RESULT_URI, mime_type="text/html;profile=mcp-app")
def sum_app() -> str:
    return Path(__file__).with_name("result.html").read_text(encoding="utf-8")


@mcp.tool(meta={"ui": {"resourceUri": RESULT_URI}},
          annotations={"readOnlyHint": True, "destructiveHint": False})
def sum_inputs(job_id: str) -> dict:
    """Read the original integer list for the already completed result."""
    _, total, _, _, _ = record(job_id=job_id)
    if total is None:
        raise ValueError("job not completed")
    with closing(sqlite3.connect(STATE.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute("SELECT numbers FROM jobs WHERE job_id=?", (job_id,)).fetchone()
    return {"values": json.loads(row[0])}


@mcp.tool(meta={"ui": {"resourceUri": RESULT_URI}})
def get_sum_result(job_id: str) -> dict:
    _, result, _, _, _ = record(job_id=job_id)
    if result is None:
        raise ValueError("job not completed")
    return {"sum": result}


if __name__ == "__main__":
    mcp.run(transport="streamable-http", host="127.0.0.1", port=int(os.environ.get("JSON_ASYNC_PORT", "10231")))
