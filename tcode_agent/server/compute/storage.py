"""Short SQLite transactions and independent evidence for irreversible station actions."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import threading
import time
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from uuid import uuid4

from ...maintenance import runtime
from ...maintenance.paths import Blocked
from ...protocol.inference import canonical, digest
from .catalog import Rejected, require

STATION = ".tcode/site-compute.sqlite3"
GATEWAY = ".tcode/job-protocol/tcode-jobs.sqlite3"
PREFIX = "compute-v1:"
TERMINAL = {"succeeded", "failed", "cancelled"}
UNSETTLED = """(r.handoff_state!='finished' OR d.execution_id IS NULL OR d.queue_state!='done'
                OR d.check_state!='known' OR d.execution_state NOT IN ('succeeded','failed','cancelled')
                OR d.publication_state NOT IN ('none','published'))"""
# A storage flush can briefly block both clients. Only read-only projections
# may wait through it. Never replay a statement or change the writer timeout.
BOARD_BUSY_MS = 8000


async def station_io(fn, /, *args, **kwargs):
    """Run one durable station operation without blocking Web or releasing its lease early."""
    task = asyncio.create_task(asyncio.to_thread(fn, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # The heartbeat and shutdown can both cancel this coroutine. Neither can
        # interrupt a thread in SQLite or start new work on a late claim.
        drain = asyncio.gather(task, return_exceptions=True)
        while not drain.done():
            try:
                await asyncio.shield(drain)
            except asyncio.CancelledError:
                continue
        raise


# The immutable request and the mutable handoff are different records. A lease
# only controls work. It is deliberately absent from the user's revision.
SCHEMA = """
CREATE TABLE station_request(
 instance_id TEXT NOT NULL,tenant_id TEXT NOT NULL,user_id TEXT NOT NULL,request_id TEXT NOT NULL,
 execution_id TEXT NOT NULL UNIQUE,digest_profile TEXT NOT NULL,request_digest TEXT NOT NULL,
 target_id TEXT NOT NULL,target_version TEXT NOT NULL,contract_digest TEXT NOT NULL,
 approved_spec_ref TEXT NOT NULL,authority_ref TEXT NOT NULL,workspace_id TEXT NOT NULL,
 generation INTEGER NOT NULL CHECK(generation>0),reservation_ref TEXT NOT NULL UNIQUE,
 receipt_ref TEXT NOT NULL,protected INTEGER NOT NULL CHECK(protected IN(0,1)),
 revision INTEGER NOT NULL,accepted_ms INTEGER NOT NULL,handoff_state TEXT NOT NULL,
 PRIMARY KEY(instance_id,tenant_id,user_id,request_id));
CREATE TABLE dispatch_attempt(
 execution_id TEXT NOT NULL REFERENCES station_request(execution_id),attempt INTEGER NOT NULL CHECK(attempt=1),
 run_id TEXT NOT NULL UNIQUE,downstream_ref TEXT,execution_state TEXT NOT NULL,
 check_state TEXT NOT NULL,queue_state TEXT NOT NULL,epoch INTEGER NOT NULL DEFAULT 0,
 fence INTEGER NOT NULL DEFAULT 0,holder TEXT,lease_until_ms INTEGER,next_ms INTEGER,
 retries INTEGER NOT NULL DEFAULT 0,revision INTEGER NOT NULL DEFAULT 1,reason_code TEXT,
 result_ref TEXT,publication_state TEXT NOT NULL,started_ms INTEGER,run_deadline_ms INTEGER,
 remote_id TEXT,stop_origin TEXT,updated_ms INTEGER NOT NULL,review_cycle INTEGER NOT NULL,
 PRIMARY KEY(execution_id,attempt),
 CHECK((queue_state='leased' AND holder IS NOT NULL AND lease_until_ms IS NOT NULL)
    OR (queue_state<>'leased' AND holder IS NULL AND lease_until_ms IS NULL)),
 CHECK(check_state='known' OR queue_state='reconcile'),
 CHECK(queue_state NOT IN ('ready','waiting') OR (execution_state='queued' AND downstream_ref IS NULL)),
 CHECK(queue_state<>'tracking' OR (downstream_ref IS NOT NULL AND next_ms IS NOT NULL)),
 CHECK(queue_state<>'done' OR execution_state IN ('succeeded','failed','cancelled')));
CREATE INDEX dispatch_due ON dispatch_attempt(queue_state,next_ms,lease_until_ms);
CREATE TABLE reservation(
 execution_id TEXT PRIMARY KEY REFERENCES station_request(execution_id),tenant_id TEXT,user_id TEXT,
 released_ms INTEGER, running INTEGER NOT NULL DEFAULT 0);
CREATE INDEX reserved ON reservation(released_ms,tenant_id,user_id,running);
CREATE TABLE station_usage(
 execution_id TEXT PRIMARY KEY REFERENCES station_request(execution_id),executions INTEGER NOT NULL,
 queued_ms INTEGER,elapsed_ms INTEGER,input_bytes INTEGER,output_bytes INTEGER,settled_ms INTEGER NOT NULL);
CREATE TABLE station_event(
 execution_id TEXT REFERENCES station_request(execution_id), revision INTEGER, event TEXT NOT NULL,
 PRIMARY KEY(execution_id,revision));
CREATE TABLE station_action(
 execution_id TEXT REFERENCES station_request(execution_id),operation_id TEXT,attempt INTEGER NOT NULL,
 digest TEXT NOT NULL,expected_revision INTEGER NOT NULL,origin TEXT NOT NULL,decided_ms INTEGER,
 state TEXT NOT NULL, revision INTEGER NOT NULL,
 PRIMARY KEY(execution_id,operation_id), UNIQUE(execution_id,attempt));
"""
JOIN = """SELECT r.*,d.attempt,d.run_id,d.downstream_ref,d.execution_state,d.check_state,
 d.queue_state,d.epoch,d.fence,d.holder,d.lease_until_ms,d.next_ms,d.retries,
 d.revision AS dispatch_revision,d.reason_code,d.result_ref,d.publication_state,d.started_ms,
 d.run_deadline_ms,d.remote_id,d.stop_origin,d.updated_ms,d.review_cycle
 FROM station_request r JOIN dispatch_attempt d USING(execution_id) """
PENDING = """CREATE TABLE compute_proof(
 id TEXT PRIMARY KEY, previous TEXT, checkpoint TEXT UNIQUE, kind TEXT, proof TEXT, protected INTEGER NOT NULL)"""
BOOKKEEPING = {
    "protected",
    "dispatch_revision",
    "queue_state",
    "next_ms",
    "epoch",
    "fence",
    "holder",
    "lease_until_ms",
    "retries",
}


def encoded(data):
    return canonical(data).decode()


def find(db, execution):
    r = db.execute(JOIN + "WHERE r.execution_id=?", (execution,)).fetchone()
    return dict(r) if r else None


def _record(db, side, key):
    if side == "gateway":
        raw = db.execute("SELECT data FROM jobs WHERE id=?", (key,)).fetchone()
        return json.loads(raw[0]) if raw else None
    row = find(db, key)
    if not row:
        return None
    rec = {k: v for k, v in row.items() if k not in BOOKKEEPING}
    rec["events"] = [
        tuple(v)
        for v in db.execute(
            "SELECT revision,event FROM station_event WHERE execution_id=? ORDER BY revision", (key,)
        )
    ]
    for name in ("reservation", "station_usage", "station_action"):
        r = db.execute(f"SELECT * FROM {name} WHERE execution_id=?", (key,)).fetchone()
        rec[name] = dict(r) if r else None
        if name == "reservation" and rec[name]:
            rec[name].pop("running", None)
    return rec


def proof(db, side, key):
    value = _record(db, side, key)
    require(value, 503, "recovery_required")
    names = (
        "request_id",
        "execution_id",
        "attempt",
        "run_id",
        "job_id",
        "contract_digest",
        "request_digest",
        "accepted_ms",
        "revision",
        "send_phase",
        "stop_phase",
        "stop_origin",
        "execution_state",
        "publication_state",
    )
    return encoded({"hash": digest(value), **{k: value[k] for k in names if k in value}})


def audit(db, side, expected, *, pending=False):
    """Also used by the offline inventory on a sealed copy. Never initialize here."""
    seen = set()
    for row in db.execute("SELECT * FROM compute_proof"):
        key = row["id"]
        seen.add(key)
        fact = proof(db, side, key)
        if fact != row["proof"]:
            raise Blocked("compute_record_mismatch")
        old = expected.get(key)
        if old == (row["checkpoint"], fact) and (pending or row["protected"]):
            continue
        if pending and not row["protected"] and (old[0] if old else None) == row["previous"]:
            continue
        raise Blocked("compute_receipt_mismatch")
    if side == "station":
        keys = {r[0] for r in db.execute("SELECT execution_id FROM station_request")}
        if db.execute("""SELECT 1 FROM station_request r LEFT JOIN station_event e USING(execution_id)
                          GROUP BY r.execution_id HAVING max(e.revision)<>r.revision OR count(e.revision)<>r.revision
                          LIMIT 1""").fetchone():
            raise Blocked("compute_event_gap")
    else:
        keys = {r[0] for r in db.execute("SELECT id FROM jobs WHERE json_extract(data,'$.managed')=1")}
    if seen != keys or set(expected) - keys:
        raise Blocked("compute_missing_receipt")
    return len(keys)


def receipts(actions, side):
    prefix = PREFIX + side + ":"
    return {
        r["scope_id"][len(prefix) :]: (r["action_id"], r["fact_ref"])
        for r in actions
        if r["scope_id"].startswith(prefix) and r["phase"] == "confirmed"
    }


class Confirming(Rejected):
    """A matching writer is still publishing this exact durable receipt."""

    def __init__(self, ready: threading.Event):
        super().__init__(503, "recovery_required")
        self.ready = ready


class Store:
    """One supervised writer. Guard publication finishes before any dependent effect."""

    def __init__(self, control, side, path, new):
        self.control = control
        self.lease = control.lease
        self.epoch = control.state["dispatch_epoch"]
        self.side = side
        self.path = Path(path)
        if self.path.resolve() != self.path or self.path.is_symlink():
            raise Blocked("linked_compute")
        self.path.parent.mkdir(exist_ok=True, mode=0o700)
        if new and side == "station":
            os.close(os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600))
        st = self.path.stat()
        self.identity = (st.st_dev, st.st_ino)
        self.expected = receipts(control.actions(), side)
        self._publishing: dict[str, threading.Event] = {}
        # Board visibility is a user preference, independent of sealed execution
        # receipts. Add it on normal station startup, never on a read or a repair.
        board = side == "station" and not getattr(control, "compute_review", False)
        with self.open(write=new or board) as db:
            if new:
                if side == "station":
                    db.executescript(SCHEMA)
                db.execute(PENDING)
            audit(db, side, self.expected, pending=True)
            if board:
                db.execute("""CREATE TABLE IF NOT EXISTS station_board_dismissal(
                    execution_id TEXT PRIMARY KEY REFERENCES station_request(execution_id),
                    dismissed_ms INTEGER NOT NULL)""")
            outstanding = [dict(x) for x in db.execute("SELECT * FROM compute_proof WHERE protected=0")]
        for entry in outstanding:
            self._confirm(entry)

    def guard(self):
        c = self.control
        require(
            runtime.current() is c
            and c.lease is not None
            and c.lease is self.lease
            and c.state["dispatch_epoch"] == self.epoch
            and c.state["admission"] == "normal"
            and c.state["mode"] == "R4"
            and c.scope["dirty"]
            and (c.scope["profile"] == "full" or getattr(c, "compute_review", False))
            and not runtime.orderly_shutdown(),
            503,
            "site_unavailable",
        )
        st = self.path.lstat()
        require(
            self.path.resolve() == self.path and st.st_nlink == 1 and self.identity == (st.st_dev, st.st_ino),
            503,
            "recovery_required",
        )

    @contextmanager
    def open(self, *, write=False):
        self.guard()
        uri = self.path.as_uri() + ("?mode=rw" if write else "?mode=ro")
        with closing(sqlite3.connect(uri, timeout=3, uri=True)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            if write:
                self.guard()

    @contextmanager
    def board_snapshot(self, actor, key=None, *, request=False):
        """Wait outside SQLite for this owner's live checkpoint, never replay a write."""
        deadline = time.monotonic() + BOARD_BUSY_MS / 1000
        try:
            while True:
                with self.open() as db:
                    remaining = int((deadline - time.monotonic()) * 1000)
                    require(remaining > 0, 503, "site_unavailable")
                    db.execute(f"PRAGMA busy_timeout={remaining}")
                    # Pin the read snapshot before inspecting the in-process writers.
                    # An interrupted checkpoint has no waiter and stays pending.
                    db.execute("SELECT 1 FROM compute_proof LIMIT 1").fetchone()
                    for checkpoint, ready in self._publishing.copy().items():
                        if db.execute(
                            """SELECT 1 FROM compute_proof p JOIN station_request r ON r.execution_id=p.id
                            WHERE p.checkpoint=? AND p.protected=0 AND r.tenant_id=? AND r.user_id=?
                            AND (? IS NULL OR CASE WHEN ? THEN r.request_id ELSE p.id END=?)""",
                            (checkpoint, actor.user.tenant_id, actor.user.user_id, key, request, key),
                        ).fetchone():
                            break
                    else:
                        yield db
                        return
                require(ready.wait(max(0, deadline - time.monotonic())), 503, "site_unavailable")
        except sqlite3.OperationalError as exc:
            if (getattr(exc, "sqlite_errorcode", 0) & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise Rejected(503, "site_unavailable") from exc
            raise

    def verify(self, db, key, *, observing=False):
        prior = self.expected.get(key)
        row = db.execute("SELECT * FROM compute_proof WHERE id=?", (key,)).fetchone()
        require(row and row["proof"] == proof(db, self.side, key), 503, "recovery_required")
        confirmed = (row["checkpoint"], row["proof"]) == prior
        if observing and self.side == "station" and not row["protected"]:
            require(confirmed or (prior[0] if prior else None) == row["previous"], 503, "recovery_required")
            request = find(db, key)
            require(not request["protected"], 503, "recovery_required")
            error = Rejected(202, "protection_pending")
            error.request_id = request["request_id"]
            raise error
        if not row["protected"] and (ready := self._publishing.get(row["checkpoint"])):
            raise Confirming(ready)
        require(confirmed and row["protected"], 503, "recovery_required")

    def _confirm(self, entry):
        self.guard()
        key = entry["id"]
        current = (entry["checkpoint"], entry["proof"])
        if self.expected.get(key) != current:
            self.control.change(
                action=(
                    PREFIX + self.side + ":" + key,
                    entry["checkpoint"],
                    entry["kind"],
                    "confirmed",
                    entry["proof"],
                )
            )
            self.expected[key] = current
        with self.open(write=True) as db:
            require(
                db.execute(
                    "UPDATE compute_proof SET protected=1 WHERE id=? AND checkpoint=?",
                    (key, entry["checkpoint"]),
                ).rowcount
                == 1,
                503,
                "recovery_required",
            )
            if self.side == "station":
                db.execute("UPDATE station_request SET protected=1 WHERE execution_id=?", (key,))

    @contextmanager
    def change(self, key, kind="decision", *, create=False):
        with ExitStack() as done:
            # Caller owns the station's short critical section. No network I/O here.
            with self.open(write=True) as db:
                if not create:
                    self.verify(db, key)
                else:
                    require(key not in self.expected, 503, "recovery_required")
                yield db
                previous = self.expected.get(key, (None,))[0]
                entry = dict(
                    id=key, previous=previous, checkpoint=uuid4().hex, kind=kind, proof=proof(db, self.side, key)
                )
                db.execute(
                    """INSERT INTO compute_proof VALUES (:id,:previous,:checkpoint,:kind,:proof,0)
                    ON CONFLICT(id) DO UPDATE SET previous=excluded.previous, checkpoint=excluded.checkpoint,
                    kind=excluded.kind,proof=excluded.proof,protected=0""",
                    entry,
                )
                if self.side == "station":
                    db.execute("UPDATE station_request SET protected=0 WHERE execution_id=?", (key,))
                # Both the station and gateway are read by the file authorization
                # check. Signal completion (including failure), never permission.
                ready = self._publishing[entry["checkpoint"]] = threading.Event()
                done.callback(ready.set)
                done.callback(self._publishing.pop, entry["checkpoint"])
            try:
                self._confirm(entry)
            except (OSError, Blocked, sqlite3.Error):
                # Only a durable, intact acceptance record permits a pending receipt.
                if self.side == "station" and create:
                    with self.open() as db:
                        self.verify(db, key, observing=True)
                raise
