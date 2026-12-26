"""Persistent remote-job example. Run on the third-party server, not in plugin.py."""

import hashlib
import json
import os
import re
import sqlite3
import ssl
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from artifact_io import ArtifactIO
from fastmcp import FastMCP

token = os.environ.get("EXAMPLE_MCP_TOKEN", "")
auth = None
if token:
    from fastmcp.server.auth.providers.jwt import StaticTokenVerifier

    auth = StaticTokenVerifier(tokens={token: {"client_id": "example", "scopes": []}})
mcp = FastMCP("Third-party compute example", auth=auth)
root = Path(os.environ.get("EXAMPLE_DATA_ROOT", "./example-compute-data")).resolve()
personal = os.environ.get("EXAMPLE_AUTH_MODE", "shared")
if personal not in {"personal-tokens", "shared", "station"}:
    raise ValueError("unknown EXAMPLE_AUTH_MODE")
if personal == "personal-tokens" and token:
    raise ValueError("shared MCP credential cannot be configured in personal mode")


if personal == "station":
    # Trust only this operator's endpoint, never an address supplied by a job.
    site_files = os.environ["EXAMPLE_SITE_FILES"].rstrip("/")
    parsed = urlsplit(site_files)
    if not (
        token
        and os.environ["TMCP_ARTIFACT_SERVICE_ID"]
        and parsed.hostname
        and (parsed.scheme == "https" or parsed.scheme == "http" and parsed.hostname == "127.0.0.1")
        and not (parsed.query or parsed.fragment or parsed.username or parsed.password)
    ):
        raise ValueError("station mode requires an authenticated instance and a trusted file endpoint")

    @mcp.resource("tcode://async-target/v1", mime_type="application/json")
    def station_declaration() -> dict:
        """Expose the file example only on its dedicated station transport."""
        manifest = Path(__file__).parent / "async-plugin/async-targets.json"
        target, = json.loads(manifest.read_text(encoding="utf-8"))["targets"]
        return dict(version=1, server="report", label="文件核对报告",
                    execution=target["execution"], tools=target["tools"])


def job_root():
    if personal == "personal-tokens":
        from tcode_artifacts.personal_tokens import current_owner

        return root / "personal-jobs" / current_owner()
    return root


@contextmanager
def database(directory=None):
    directory = directory or job_root()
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


@mcp.tool
def lookup(text: str) -> dict:
    """Short direct-call tool. This is not an asynchronous computation."""
    return {"text": text, "source": "community-lookup"}


def identifier_for(request_id):
    key = (job_root().name + ":" if personal == "personal-tokens" else "") + request_id
    return "remote-" + hashlib.sha256(key.encode()).hexdigest()[:32]


def now():
    return time.time_ns() // 1_000_000


@mcp.tool
def submit_prediction(request_id: str, tool: str, arguments: dict) -> dict:
    """Idempotent remote-job v1 submission. Only the worker performs the computation."""
    if tool != "predict" or not (arguments.get("input_file") or arguments.get("input_directory")):
        raise ValueError("predict requires input_file or input_directory")
    identifier = identifier_for(request_id)
    output = identifier
    if personal == "station":
        from fastmcp.server.dependencies import get_http_headers

        headers = get_http_headers()
        output = headers.get("x-tcode-output", "")
        if not re.fullmatch("exec-[a-f0-9]{32}", output):
            raise ValueError("missing site authorization")
    encoded = json.dumps(arguments, sort_keys=True)
    delay = max(0, min(int(arguments.get("delay_seconds", 2)), 300))
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        existing = db.execute("SELECT arguments,status FROM jobs WHERE id=?", (identifier,)).fetchone()
        if existing and existing[0] != encoded:
            raise ValueError("request_id was reused for different arguments")
        if existing:
            prior = db.execute("SELECT output FROM activity WHERE id=?", (identifier,)).fetchone()
            if prior and prior[0] != output:
                raise ValueError("request_id was reused for a different publication")
            return {"job_id": identifier, "status": existing[1]}
        if personal == "personal-tokens":
            io = ArtifactIO()
            inputs = [arguments[k] for k in ("input_file", "input_directory") if arguments.get(k)]
            grant = io.delegate_job(
                inputs,
                execution=identifier,
                output={"kind": "artifact_bundle", "name": identifier, "version": "1"},
            )
            if "credential" not in grant:
                raise ValueError("Existing task authorization needs reconciliation")
            db.execute(
                "INSERT INTO worker_files VALUES (?,?,?)", (identifier, grant["credential"], io.service_id)
            )
        elif personal == "station":
            db.execute(
                "INSERT INTO worker_files VALUES (?,?,?)",
                (identifier, None, os.environ["TMCP_ARTIFACT_SERVICE_ID"]),
            )
        db.execute(
            "INSERT INTO jobs VALUES (?, ?, ?, ?, ?)", (identifier, encoded, "running", time.time() + delay, "")
        )
        db.execute(
            "INSERT INTO activity(id,request_id,output,started_ms) VALUES (?,?,?,?)",
            (identifier, request_id, output, now()),
        )
    return {"job_id": identifier, "status": "running"}


def record(job_id):
    # No CREATE, polling-triggered work, or elapsed-time inference in the read path.
    path = job_root() / "jobs.sqlite"
    if path.is_file():
        from contextlib import closing

        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute("SELECT status,result FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row:
                activity = db.execute(
                    "SELECT started_ms,computed_ms,executions FROM activity WHERE id=?", (job_id,)
                ).fetchone()
                status = "running" if row[0] == "computing" else row[0]
                info = {"job_id": job_id, "status": status}
                if activity:
                    info.update(zip(("started_ms", "computed_ms", "executions"), activity))
                return info, row[1]
    raise ValueError("job not found")


@mcp.tool
def lookup_prediction(request_id: str) -> dict:
    """Read the original submission without submitting anything."""
    return dict(record(identifier_for(request_id))[0], request_id=request_id)


@mcp.tool
def get_prediction_status(job_id: str) -> dict:
    return record(job_id)[0]


@mcp.tool
def cancel_prediction(job_id: str) -> dict:
    record(job_id)
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()[0] == "running":
            if personal == "personal-tokens":
                with ArtifactIO().space() as client:
                    from tcode_artifacts.space import fingerprint

                    client.call("revoke", id=fingerprint(client.scope, job_id, 1))
            db.execute("DELETE FROM worker_files WHERE id=?", (job_id,))
            db.execute("UPDATE jobs SET status='cancelled' WHERE id=?", (job_id,))
            db.execute("UPDATE activity SET finished_ms=?, stops=stops+1 WHERE id=?", (now(), job_id))
    return record(job_id)[0]


@mcp.tool
def get_prediction_result(job_id: str) -> dict:
    info, saved = record(job_id)
    if info["status"] != "completed" or not saved:
        raise ValueError("job output is not ready")
    return json.loads(saved)


def materialize(arguments, output, io):
    if arguments.get("input_file"):
        io.materialize(arguments["input_file"], output / "inputs/input.dat")
    if arguments.get("input_directory"):
        io.materialize(arguments["input_directory"], output / "inputs/directory")


def prepare_result(job_id, output):
    report = output / "reports/summary.json"
    report.parent.mkdir()
    report.write_text(
        json.dumps(
            {
                "job_id": job_id,
                "message": "第三方计算完成",
                "files": [p.relative_to(output).as_posix() for p in output.rglob("*") if p.is_file()],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def ready_result(ref):
    return {"status": "completed", "summary": "示例计算完成，已上传输入副本和报告", "output_bundle": ref}


def _defer_file_access(db, identifier, phase):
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
        # The worker cannot prove a final outcome from an authorization or
        # transport failure. Preserve the receipt and any prepared output.
        db.execute("UPDATE jobs SET status='unknown' WHERE id=?", (identifier,))
        return False
    db.execute("UPDATE jobs SET ready_at=? WHERE id=?", (time.time() + min(60, 2**failures), identifier))
    return True


def _process(directory, base, startup, tickets):
    from contextlib import nullcontext

    import httpx
    from tcode_artifacts.space import Problem
    from tcode_artifacts.transfers import describe

    with database(directory) as db:
        db.execute("BEGIN IMMEDIATE")
        if startup:
            # Without a durable plan after a crash the effect is uncertain. Never recompute.
            db.execute("UPDATE jobs SET status='unknown' WHERE status='computing'")
        row = db.execute(
            """SELECT j.id,j.arguments,f.credential,f.service_id,j.status,p.manifest,
                                 coalesce(a.output,j.id),a.request_id
                         FROM jobs j LEFT JOIN worker_files f USING(id)
                         LEFT JOIN output_plans p USING(id) LEFT JOIN activity a USING(id)
                         WHERE j.status IN ('running','publishing') AND j.ready_at<=?
                         ORDER BY j.ready_at LIMIT 1""",
            (time.time(),),
        ).fetchone()
        if not row:
            return
        identifier, args, credential, service, phase, saved, name, request = row

    target = directory / name
    ticket = None
    legacy = personal == "shared"
    try:
        if legacy:
            context = nullcontext(ArtifactIO())
        else:

            def transport():
                if personal == "station" and os.environ.get("EXAMPLE_SITE_CA"):
                    return httpx.HTTPTransport(
                        verify=ssl.create_default_context(cafile=os.environ["EXAMPLE_SITE_CA"]), trust_env=False
                    )
                return None

            if personal == "station":
                from tcode_artifacts.station import obtain

                # Only the same in-process worker reuses an unexpired grant on a
                # transient failure. Restart, expiry or denial requires a new check.
                ticket = tickets.pop((name, request), None)
                if not ticket or ticket["expires"] <= time.time():
                    ticket = obtain(base, token, name, request, transport=transport())
                if ticket["state"] == "published":
                    with database(directory) as db:
                        _finish(db, identifier, json.dumps(ready_result(ticket["ref"])))
                    return
                credential = ticket["credential"]
            if not credential:
                raise ValueError("no authorization")
            context = ArtifactIO(
                base, token=credential, service_id=service, services={}, transport=transport()
            ).space()
        with context as files:
            if phase == "running":
                # Fetching immutable inputs can be retried. Only a durable claim permits computation.
                with tempfile.TemporaryDirectory(dir=directory) as staging:
                    source = Path(staging) / "input"
                    source.mkdir(mode=0o700)
                    materialize(json.loads(args), source, files)
                    with database(directory) as db:
                        if not db.execute(
                            "UPDATE jobs SET status='computing' WHERE id=? AND status='running'", (identifier,)
                        ).rowcount:
                            return
                        db.execute("UPDATE activity SET executions=executions+1 WHERE id=?", (identifier,))
                    phase = "computing"
                    source.rename(target)
                prepare_result(identifier, target)
                plan = describe(target)
                with database(directory) as db:
                    db.execute("UPDATE activity SET computed_ms=? WHERE id=?", (now(), identifier))
                    db.execute("INSERT INTO output_plans VALUES (?,?)", (identifier, json.dumps(plan)))
                    if not legacy:
                        db.execute("UPDATE jobs SET status='publishing' WHERE id=?", (identifier,))
                phase = "publishing"
            else:
                plan = json.loads(saved)
            ref = files.upload_directory(target) if legacy else files.publish(target, plan)["ref"]
            output = json.dumps(ready_result(ref))
    except (Problem, httpx.HTTPError, OSError, ValueError, TypeError, KeyError) as error:
        transient = isinstance(error, httpx.HTTPError) or isinstance(error, Problem) and error.status >= 500
        with database(directory) as db:
            if (
                phase in ("running", "publishing")
                and not legacy
                and (transient or personal == "station" and isinstance(error, Problem) and error.status == 403)
            ):
                if personal == "station":
                    if not _defer_file_access(db, identifier, phase):
                        return
                else:
                    db.execute("UPDATE jobs SET ready_at=? WHERE id=?", (time.time() + 2, identifier))
                if transient and ticket and ticket.get("expires", 0) > time.time() + 2:
                    tickets[(name, request)] = ticket
            else:
                status = "unknown" if phase == "publishing" else "failed"
                db.execute("UPDATE jobs SET status=? WHERE id=? AND status<>'cancelled'", (status, identifier))
                db.execute("DELETE FROM worker_files WHERE id=?", (identifier,))
        return
    with database(directory) as db:
        _finish(db, identifier, output)


def _finish(db, identifier, output):
    db.execute("UPDATE jobs SET status='completed',result=? WHERE id=?", (output, identifier))
    db.execute("UPDATE activity SET finished_ms=? WHERE id=?", (now(), identifier))
    db.execute("DELETE FROM worker_files WHERE id=?", (identifier,))


def _worker(base):
    if personal == "personal-tokens":
        import httpx

        while True:
            try:
                if httpx.get(base + "/health", trust_env=False, timeout=1).status_code == 401:
                    break
            except httpx.TransportError:
                pass
            time.sleep(0.1)
    startup = True
    tickets = {}
    while True:
        if tickets:
            tickets = {key: ticket for key, ticket in tickets.items() if ticket["expires"] > time.time()}
        paths = (
            (root / "personal-jobs").glob("*/jobs.sqlite")
            if personal == "personal-tokens"
            else (root / "jobs.sqlite",)
        )
        for path in paths:
            try:
                _process(path.parent, base, startup, tickets)
            except (OSError, sqlite3.Error):
                # One temporarily unavailable owner must not stop all other owners.
                continue
        startup = False
        time.sleep(0.15)


if __name__ == "__main__":
    address = dict(
        host=os.environ.get("EXAMPLE_HOST", "127.0.0.1"), port=int(os.environ.get("EXAMPLE_PORT", "10230"))
    )
    if personal == "personal-tokens":
        from tcode_artifacts.server import run_personal_mcp

        host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(address["host"], address["host"])
        base = f"http://{'[' + host + ']' if ':' in host else host}:{address['port']}/artifact"
        threading.Thread(target=_worker, args=(base,), daemon=True).start()
        run_personal_mcp(
            mcp, data_dir=root, files=True, service_id=os.environ.get("TMCP_ARTIFACT_SERVICE_ID"), **address
        )
    else:
        base = site_files if personal == "station" else None
        threading.Thread(target=_worker, args=(base,), daemon=True).start()
        mcp.run(transport="streamable-http", **address)
