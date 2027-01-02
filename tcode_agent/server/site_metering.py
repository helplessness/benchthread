"""Optional test-unit reservations, written alongside the owning site's receipts.

The site retains identifiers and verified measurements, never a wallet or price
table. Only an acknowledged acceptance can start a metered execution. Every
outbound message has a durable, stable key and contains no model or task inputs.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from hashlib import sha256
import json
import os
import sqlite3

from fastapi import HTTPException

from .external_provider import provider
from .server_discovery import site
from .site_identity import now, require, transaction


def enabled():
    return os.getenv("TCODE_SITE_TEST_CREDITS") == "1" and bool(os.getenv("TCODE_SITE_RESOURCE_POLICY"))


def reserve(grant, term, request, payload, payer):
    parts = (grant.audience, grant.tenant_id, grant.user_id, payload["kind"], payload["request_key"])
    expected = "res-" + sha256("\0".join(parts).encode()).hexdigest()
    fields = dict(payload, quote_id=term.quote_id, price_version=term.price_version, payer_ref=payer)
    if term.selection:
        fields["selection_ref"] = term.selection.ref
    # The only replay is an identical, idempotent hold. Never retry execution.
    try:
        result = request(grant, "reservations", **fields)
    except HTTPException as error:
        if error.status_code != 503:
            raise
        result = request(grant, "reservations", **fields)
    require(result.get("reservation_id") == expected and result.get("state") == "held"
            and all(result.get(k) == fields[k] for k in ("quote_id", "price_version", "request_digest", "request_key"))
            and result.get("unit") == "test_unit" and result.get("reserved_units") == term.ceiling
            and type(result.get("expires_at")) is int and now() < result["expires_at"] <= term.expires_at,
            409, "预留状态已变化，请按原请求核对")
    return result


def exists(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='site_credit_links'").fetchone()


def ensure(db):
    # No executescript: DDL must remain inside the existing admission transaction.
    db.execute("""CREATE TABLE IF NOT EXISTS site_credit_links(
        reservation TEXT PRIMARY KEY,issuer TEXT NOT NULL,station TEXT NOT NULL,
        execution TEXT UNIQUE,digest TEXT NOT NULL,kind TEXT NOT NULL,run TEXT,approved INTEGER DEFAULT 0,
        started INTEGER DEFAULT 0,terminal INTEGER DEFAULT 0)""")
    db.execute("""CREATE TABLE IF NOT EXISTS site_credit_outbox(
        seq INTEGER PRIMARY KEY,reservation TEXT NOT NULL REFERENCES site_credit_links,
        operation TEXT NOT NULL,body TEXT NOT NULL,sent INTEGER DEFAULT 0,retry_at INTEGER DEFAULT 0,
        UNIQUE(reservation,operation))""")
    db.execute("CREATE INDEX IF NOT EXISTS credit_ready ON site_credit_outbox(sent,retry_at,seq)")


def enqueue(db, reservation, op, **body):
    db.execute("""INSERT INTO site_credit_outbox(reservation,operation,body)
        VALUES(?,?,?) ON CONFLICT DO NOTHING""",
        (reservation, op, json.dumps(body, sort_keys=True, separators=(",", ":"))))


def model_execution(key):
    # Inference IDs are user scoped. Two tenants may choose the same one.
    return "infer-" + sha256("\0".join(key).encode()).hexdigest()


def bind(db, decision, execution, *, run=None):
    if not decision or not decision.reservation:
        return
    ensure(db)
    hold = decision.reservation
    reservation, digest = hold["reservation_id"], hold["request_digest"]
    require(db.execute("""INSERT INTO site_credit_links(reservation,issuer,station,execution,digest,kind,run)
        VALUES(?,?,?,?,?,?,?) ON CONFLICT DO NOTHING""",
        (reservation, decision.grant.issuer, decision.grant.audience, execution, digest,
         "model" if run else "compute", run)).rowcount == 1, 409, "reservation_conflict")
    enqueue(db, reservation, "commit", execution_id=execution, request_digest=digest)


def rejected(open_db, decision):
    """Record proven pre-admission failure under the same exclusion as bind.

    An ambiguous local commit already has a link. A competing acceptance must
    never race a release for that reservation, even across a restart.
    """
    if not decision or not decision.reservation:
        return
    hold = decision.reservation
    key, digest = hold["reservation_id"], hold["request_digest"]
    with open_db(write=True) as db:
        ensure(db)
        inserted = db.execute("""INSERT INTO site_credit_links(reservation,issuer,station,digest,kind,terminal)
             VALUES(?,?,?,?,'refused',1) ON CONFLICT DO NOTHING""",
             (key, decision.grant.issuer, decision.grant.audience, digest)).rowcount
        if inserted:
            enqueue(db, key, "release", request_digest=digest, reason="rejected_before_accept")


def event(db, row, kind, status, **metrics):
    key = row["reservation"]
    event_id = sha256((key + "/" + kind + "/1").encode()).hexdigest()
    enqueue(db, key, kind, reservation_id=key, execution_id=row["execution"], event_id=event_id,
            kind=kind, schema_version=1, revision=1, observed_at=int(now()), resource_usage_status=status,
            metrics=metrics)


def release(db, row):
    enqueue(db, row["reservation"], "release", request_digest=row["digest"],
            execution_id=row["execution"], reason="confirmed_unstarted")


def link(db, execution):
    if exists(db):
        return db.execute("SELECT * FROM site_credit_links WHERE execution=?", (execution,)).fetchone()


def finished(db, row):
    db.execute("UPDATE site_credit_links SET terminal=1 WHERE reservation=?", (row["reservation"],))


def verified_counts(usage):
    counts = {k: usage.get(k) for k in ("prompt_tokens", "completion_tokens", "total_tokens")}
    if (all(type(n) is int and 0 <= n < 2**53 for n in counts.values())
            and 0 < counts["total_tokens"] == counts["prompt_tokens"] + counts["completion_tokens"]):
        return counts


def model_finish(db, execution, status, usage):
    row = link(db, execution)
    if row and not row["terminal"]:
        if not row["started"]:
            release(db, row)
        else:
            counts = verified_counts(usage)
            known = status == "completed" and counts is not None
            event(db, row, "model.completed", "verified" if known else "unknown",
                  executions=1 if known else None, **(counts if known else {}))
        finished(db, row)


def meter(fact, job, execution):
    # Report queue timestamps from the authenticated worker only. A station
    # timeout, elapsed wall clock or user-provided JSON is not node usage.
    data = fact.get("meter")
    if (not isinstance(data, dict) or type(data.get("schema_version")) is not int or data["schema_version"] != 1
            or type(fact.get("executions")) is not int or data.get("job_id") != job["remote_id"]
            or data.get("execution_id") != execution or data.get("executions") != fact.get("executions")
            or type(data.get("executions")) is not int):
        return None
    if data.get("status") == "unstarted" and data["executions"] == 0:
        return {"executions": 0}
    if data.get("status") != "verified" or data["executions"] != 1 or any(
            type(data.get(k)) is not int or not 0 <= data[k] < 2**53 for k in ("elapsed_ms", "wait_ms")):
        return None
    result = {k: data[k] for k in ("executions", "wait_ms", "elapsed_ms")}
    # The authenticated node's adapter reports each resource independently.
    # Neither queue time nor wall-clock duration can stand in for CPU or GPU.
    for name in ("quantity", "cpu_ms", "gpu_ms"):
        if type(data.get(name)) is int and 0 < data[name] < 2**53:
            result[name] = data[name]
    return result


def compute_finish(db, final, job, *, pending, output):
    row = link(db, final["execution_id"])
    if not row or row["terminal"]:
        return
    measurement = job.get("meter") if job else None
    if ((not job and not final["downstream_ref"]) or (job and job.get("send_phase") == "not_sent")
            or (measurement and measurement["executions"] == 0 and final["execution_state"] in ("cancelled", "failed"))):
        release(db, row)
    elif not measurement or measurement["executions"] != 1 or final["execution_state"] != "succeeded":
        event(db, row, "compute.execution", "unknown", executions=None)
    else:
        event(db, row, "compute.execution", "verified", **measurement)
        if pending:
            return
        event(db, row, "compute.published", "verified", executions=1, output_bytes=output)
    finished(db, row)


@contextmanager
def model_store(*, write=False):
    from . import auth
    with (transaction() if write else auth._connect()) as db:
        yield db


def deliver(open_db, *, execution=None, compute=False):
    """Send one event after closing SQLite. Ack and retry are separate writes."""
    with open_db() as db:
        if not exists(db):
            return False
        item = db.execute("""SELECT o.*,l.issuer,l.station,l.execution,l.digest FROM site_credit_outbox o
            JOIN site_credit_links l USING(reservation) WHERE o.sent=0 AND o.retry_at<=?
            AND (? IS NULL OR l.execution=?) AND NOT EXISTS (SELECT 1 FROM site_credit_outbox before_it
               WHERE before_it.reservation=o.reservation AND before_it.seq<o.seq AND before_it.sent=0)
            ORDER BY o.seq LIMIT 1""", (now(), execution, execution)).fetchone()
        if not item:
            return False
        if compute and item["execution"]:
            if not db.execute("SELECT 1 FROM compute_proof WHERE id=? AND protected=1",
                              (item["execution"],)).fetchone():
                return False
    key, op = item["reservation"], item["operation"]
    payload = json.loads(item["body"])
    source = provider()
    if not source or source.issuer != item["issuer"] or site().instance != item["station"]:
        return False
    declined = False
    try:
        if op in ("commit", "release"):
            reply = source.request("reservations/" + key + "/" + op, **payload)
            declined = op == "commit" and reply.get("state") == "released"
            require(reply.get("reservation_id") == key and reply.get("request_digest") == item["digest"]
                    and reply.get("execution_id") == item["execution"] and
                    (declined or reply.get("state") == ("committed" if op == "commit" else "released")), 409)
        else:
            reply = source.request("usage-events", **payload)
            require(reply.get("event_id") == payload["event_id"] and reply.get("state") in
                    ("received", "waiting", "duplicate", "applied", "review"), 409)
    except HTTPException as error:
        with open_db(write=True) as db:
            db.execute("UPDATE site_credit_outbox SET retry_at=? WHERE seq=? AND sent=0",
                       (now() + (2 if error.status_code == 503 else 30), item["seq"]))
        return False
    with open_db(write=True) as db:
        db.execute("UPDATE site_credit_outbox SET sent=1 WHERE seq=?", (item["seq"],))
        if declined:
            db.execute("UPDATE site_credit_links SET terminal=1 WHERE reservation=? AND started=0", (key,))
            # A concurrent cancellation may already have queued the same
            # unstarted release. The issuer confirmed it in this receipt.
            db.execute("UPDATE site_credit_outbox SET sent=1 WHERE reservation=? AND operation='release'", (key,))
        elif op == "commit":
            db.execute("UPDATE site_credit_links SET approved=1 WHERE reservation=?", (key,))
    return True


def confirm(open_db, execution, reservation, *, compute=False):
    # A dispatcher cannot fall back to an unpriced call if the feature is
    # disabled during a restart. Reading the original receipt is independent.
    require(enabled(), 503)
    with open_db() as db:
        row = link(db, execution)
        require(row and row["reservation"] == reservation, 409)
        if compute and row["terminal"] and not row["approved"]:
            return False
        require(not row["terminal"], 409)
        if row["approved"]:
            return
    deliver(open_db, execution=execution, compute=compute)
    with open_db() as db:
        row = link(db, execution)
        if compute and row["terminal"] and not row["approved"]:
            return False
        require(row["approved"], 503, "正在核对受理结果")


def begin_model(execution, reservation):
    confirm(model_store, execution, reservation)
    start_model(execution)


def start_model(execution):
    with model_store(write=True) as db:
        require(db.execute("""UPDATE site_credit_links SET started=1 WHERE execution=? AND approved=1
            AND started=0 AND terminal=0""", (execution,)).rowcount == 1, 409)


def recover_models(run):
    with model_store(write=True) as db:
        if exists(db):
            items = db.execute("""SELECT execution FROM site_credit_links
                WHERE kind='model' AND run<>? AND terminal=0""", (run,)).fetchall()
            for row in items:
                model_finish(db, row["execution"], "unknown", {})


def drain(dispatcher):
    for _ in range(16):
        sent = deliver(model_store)
        if dispatcher and dispatcher.enabled:
            sent = deliver(dispatcher.store.open, compute=True) or sent
        if not sent:
            break


def start(stack):
    if not enabled():
        return
    from ..maintenance.runtime import current
    from .inference_api import _run

    async def worker():
        recovered = False
        while True:
            try:
                if not recovered:
                    await asyncio.to_thread(recover_models, _run())
                    recovered = True
                await asyncio.to_thread(drain, getattr(current(), "compute", None))
            except (HTTPException, sqlite3.Error, OSError):
                # The outbox is durable. An outage must not trigger a model
                # retry, block read-only history or send a task to another site.
                pass
            await asyncio.sleep(1)

    task = asyncio.create_task(worker(), name="site-credit-events")

    async def stop():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    stack.push_async_callback(stop)
