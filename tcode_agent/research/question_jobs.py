"""One-way dispatch, receipt recovery and scientific settlement for question checks.

All network-capable agent paths are out of scope for this worker. A later
scheduler turn owns each LOCAL acceptance and reads the original broker receipt.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from contextlib import contextmanager

from ..runtime.shared_tracker import SharedTracker
from ..server import research_counter as counter
from . import (
    execution,
    followups,
    question_budget,
    question_results,
    wake,
)
from . import question_execution as policy
from .decision_schema import SCOPE_WHERE
from .decision_store import Conflict, digest, uid
from .models import canonical_json

LEASE = 120
logger = logging.getLogger(__name__)


def _boundary(label, work):
    """Commit boundaries used by the isolated process-recovery suite."""


class LostLease(RuntimeError):
    pass


class Work:
    def __init__(self, s, row, offer, now):
        self.s, self.row, self.spec = s, row, json.loads(offer["specification"])
        self.key, self.binding = row["request_key"], row["binding"]
        self.local = "LOCAL-" + self.key[3:].upper()
        self.claim, self.now = row["claim"], now
        self.writer = None
        self.started = time.monotonic()

    def clock(self):
        return self.now + time.monotonic() - self.started

    def locked(self, db):
        link = policy.active(db, self.s)
        if (
            not link
            or link["claim"] != self.claim
            or link["request_key"] != self.key
            or link["lease_until"] <= self.clock()
        ):
            raise LostLease()
        self.row = dict(link)
        return self.s.one(db, execution.OFFERS, "offer_id=?", link["offer_id"])

    def change(self, db, state, *, values=None, **fields):
        extra = "".join(f",{k}=?" for k in fields)
        result = self.row.copy()
        info = json.loads(result["receipt"])
        info.update(values or {})
        result.update(state=state, receipt=canonical_json(info), **fields)
        changed = db.execute(
            f"""UPDATE {policy.JOBS} SET state=?,receipt=?,updated=?,event_seq=event_seq+1
            {extra} WHERE {SCOPE_WHERE} AND request_key=? AND claim=? AND state=?""",
            (
                state,
                result["receipt"],
                self.clock(),
                *fields.values(),
                *self.s.scope,
                self.key,
                self.claim,
                self.row["state"],
            ),
        )
        if changed.rowcount != 1:
            raise LostLease()
        self.row = result
        if state != "unknown":
            wake.stage(db, "dispatch", self.s.scope, state + ":" + self.key)

    def verified(self, db, *, submitted=False):
        offer = self.locked(db)
        info = json.loads(self.row["receipt"])
        if (
            offer["state"] != "approved"
            or offer["binding"] != self.binding
            or digest(self.spec) != self.binding
            or self.spec["request_key"] != self.key
            or self.spec["kind"] != policy.KIND
            or self.row["channel"] != counter.CHANNEL
            or execution.pending_op(db, self.s)
            or not info.get("approval")
        ):
            raise Conflict("未获得有效的本次批准")
        approved = self.s.one(
            db,
            execution.OPS,
            "kind='question_choice' AND operation_id=?",
            info["approval"],
            required=False,
        )
        proof = {
            "kind": policy.KIND,
            "action": "approve",
            "offer_id": offer["offer_id"],
            "binding": self.binding,
            "confirm_once": True,
            "expected_revision": offer["revision"] - 1,
            "operation_id": info["approval"],
        }
        if "analysis" in self.spec:
            from .analysis_methods import binding

            proof["analysis_digest"] = binding(self.spec)
        if not approved or approved["request_digest"] != digest(proof):
            raise Conflict("未找到匹配的明确批准记录")
        return policy.revalidate(
            db, self.s, self.spec, self.clock(), submitted=submitted
        )

    def session(self):
        with self.s.transaction() as db:
            return self.verified(db)

    def fence(self):
        self.session()

    @contextmanager
    def admission(self):
        with self.s.transaction(write=True) as db:
            self.verified(db)
            if self.row["state"] != "reserved" or self.row["reservation"] != self.key:
                raise Conflict("计算尚未预留，或已经提交")
            self.writer = db
            try:
                yield
            finally:
                self.writer = None

    def tracker(self):
        task = SharedTracker.get_task(task_id=self.key, workdir=self.s.workdir)
        if not task:
            return None
        if (
            task["identifier"] != self.local
            or task["execution_channel"] != counter.CHANNEL
            or task["fingerprint"] != digest([self.s.scope, self.key, self.binding])
            or task["tool_args"] != counter.arguments(self.spec, self.key)
            or task["tool_name"] != counter.method_name(self.spec)
            or task["tool_server"] != counter.SERVER
            or any(
                task["workspace"].get(k) != v
                for k, v in zip(counter.NAMES, self.s.scope)
            )
        ):
            raise Conflict("任务归属或版本不符")
        return task

    def on_acceptance(self, receipt):
        if (
            self.writer is None
            or receipt["id"] != self.key
            or receipt["identifier"] != self.local
            or not self.tracker()
        ):
            raise Conflict("原任务无法核对")
        _boundary("tracker_written", self)
        self.change(
            self.writer,
            "accepted",
            accepted_id=self.local,
            values={"accepted_at": self.clock()},
        )

    def mark_sent(self):
        with self.s.transaction(write=True) as db:
            self.verified(db)
            task = self.tracker()
            if (
                self.row["state"] != "accepted"
                or not task
                or task["status"] != "queued"
                or self.row["accepted_id"] != self.local
            ):
                raise Conflict("本机任务不再可提交")
            self.change(db, "sending", values={"sent_at": self.clock()})
        _boundary("sent", self)

    def release(self):
        with self.s.transaction(write=True, allow_archived=True) as db:
            db.execute(
                f"UPDATE {policy.JOBS} SET claim='',lease_until=0 WHERE {SCOPE_WHERE} AND request_key=? AND claim=?",
                (*self.s.scope, self.key, self.claim),
            )


def _claim(s, now):
    with s.transaction(write=True, allow_archived=True) as db:
        row = policy.active(db, s)
        if not row or row["lease_until"] > now:
            return
        offer = s.one(db, execution.OFFERS, "offer_id=?", row["offer_id"])
        claim = uid("claim")
        db.execute(
            f"UPDATE {policy.JOBS} SET claim=?,lease_until=? WHERE {SCOPE_WHERE} AND request_key=?",
            (claim, now + LEASE, *s.scope, row["request_key"]),
        )
        return Work(s, dict(row, claim=claim), offer, now)


def start_once(work):
    """Second, receiver-side consume. A duplicate or delayed call cannot start another count."""
    with work.s.transaction(write=True) as db:
        work.verified(db)
        if work.row["state"] != "sending" or not work.tracker():
            raise Conflict("请求已受理或不属于本次批准")
        work.change(db, "running", values={"started_at": work.clock()})
    SharedTracker.patch_task(
        task_id=work.key, status="running", workdir=work.s.workdir, source="research"
    )


def _settle(work):
    """Recoverable completion across the result, tracker and account databases."""
    info = json.loads(work.row["receipt"])
    outcome = info["outcome"]
    settled = outcome in ("validated", "stale", "invalid", "failed", "cancelled")
    if work.row["accepted_id"] and work.tracker():
        state = {
            "validated": "completed",
            "stale": "completed",
            "cancelled": "cancelled",
            "void": "cancelled",
        }.get(outcome, "failed")
        SharedTracker.record_result(
            task_id=work.key,
            status=state,
            source="research",
            workdir=work.s.workdir,
            job_ref={"job_id": work.row["job_id"]} if work.row["job_id"] else {},
            result_summary=("分析核对已返回，结论见原问题。" if "analysis" in work.spec else "按组统计已返回，结论见原问题。")
            if outcome == "validated"
            else "任务已结束，未写入新的判断。",
        )
    question_budget.change(
        work, "settled" if settled else "void", info.get("charge", {}), work.clock()
    )
    _boundary("account_settled", work)
    with work.s.transaction(write=True, allow_archived=True) as db:
        offer = work.locked(db)
        state = {
            "validated": "settled",
            "stale": "settled",
            "invalid": "failed",
            "void": "void",
        }.get(outcome, outcome)
        if offer["state"] == "approved":
            reason = {
                "stale": "授权或材料已变化，仅核账",
                "invalid": "产物未通过核对，未作为实测",
                "void": "批准或输入已失效，未执行",
                "failed": "核对未完成，未写入实测",
                "cancelled": "任务已经取消",
            }.get(outcome, "")
            execution.transition(db, work.s, offer, state, reason)
        work.change(db, state, values={"settled_at": work.clock()})
        if outcome == "validated":
            if "analysis" in work.spec:
                from . import notifications

                notifications.publish(db, work.s, {
                    "kind": "decision", "committed": True, "verified": True, "important": True,
                    "changes_choice": True, "event_id": work.key, "question_id": work.spec["question_id"],
                    "decision_id": work.spec["decision_id"], "reason": "follow_review",
                    "title": "本次核对已完成", "summary": "读数和限制已回到原题，可查看依据。",
                    "facts": [work.key, info["artifact"]], "original_channel": "research_analysis",
                })
            else:
                followups.mark(db, work.s, qid=work.spec["question_id"])


def _close(work, outcome, *, job_id=None, charge=None, reading=None):
    with work.s.transaction(write=True, allow_archived=True) as db:
        work.locked(db)
        values = {
            "outcome": outcome,
            "returned_at": work.clock(),
            "charge": charge or {},
        }
        if reading:
            work.verified(db, submitted=True)
            key = question_results.record(db, work, *reading, job_id, work.clock())
            note = work.s.one(db, "research_review_notes", "note_id=?", key)
            values.update(
                reading=key,
                artifact=reading[2],
                evidence=digest(json.loads(note["body"])),
            )
        work.change(db, "closing", values=values, job_id=job_id)
    _boundary("result_saved", work)
    _settle(work)


def _unknown(work):
    with work.s.transaction(write=True, allow_archived=True) as db:
        work.locked(db)
        if work.row["state"] not in ("sending", "running", "unknown"):
            return
        work.change(db, "unknown", values={"reconcile_at": work.clock()})
    question_budget.change(work, "unknown", {}, work.clock())


def _recover(work):
    """Read the bound broker job even after a revoke. Never turn lookup into submission."""
    valid = True
    with work.s.transaction(allow_archived=True) as db:
        try:
            work.verified(db, submitted=True)
        except followups.UNAVAILABLE:
            valid = False
    receipt = asyncio.run(counter.lookup(work, cancel=not valid))
    status, job_id = receipt.get("status"), receipt.get("job_id")
    if not job_id or status in ("unknown", "running", "queued"):
        _unknown(work)
        return
    if (
        status not in ("completed", "failed", "timed_out", "cancelled")
        or not work.tracker()
    ):
        _unknown(work)
        return
    info = json.loads(work.row["receipt"])
    basic = {
        "pricing": "local_free",
        "cost_micros": 0,
        "currency": counter.LIMITS["currency"],
        "tool_calls": int("started_at" in info),
    }
    if status != "completed":
        _close(
            work,
            "cancelled" if status == "cancelled" else "failed",
            job_id=job_id,
            charge=basic,
        )
        return
    result = receipt.get("target_result")
    amount = result.get("charge") if isinstance(result, dict) else None
    if (
        not isinstance(amount, dict)
        or amount.get("pricing") != "local_free"
        or amount.get("cost_micros") != 0
    ):
        _unknown(work)
        return
    charge = {
        k: amount.get(k)
        for k in (
            "cost_micros",
            "currency",
            "pricing",
            "tool_calls",
            "elapsed_ms",
            "rows",
        )
    }
    if not valid:
        _close(work, "stale", job_id=job_id, charge=charge)
        return
    try:
        if receipt.get("validated") is not True or not info.get("started_at"):
            raise ValueError("未收到完成凭据")
        metrics, version = question_results.validate(work, result)
        _close(
            work,
            "validated",
            job_id=job_id,
            charge=charge,
            reading=(metrics, version, result["sha256"]),
        )
    except (LookupError, ValueError, TypeError, PermissionError):
        if work.row["state"] not in ("closing", "settled"):
            _close(work, "invalid", job_id=job_id, charge=charge)


def _step(work):
    state = work.row["state"]
    if state == "closing":
        return _settle(work)
    if state in ("sending", "running", "unknown"):
        return _recover(work)
    if state == "approved":
        work.fence()
        from .question_inputs import approved_data

        if "analysis" not in work.spec:
            for item in work.spec["inputs"]:
                approved_data(work.s, item)
        if not question_budget.reserve(work, work.clock()):
            return
        _boundary("held", work)
        with work.s.transaction(write=True) as db:
            work.verified(db)
            work.change(db, "reserved", reservation=work.key)
        _boundary("reserved", work)
        state = "reserved"
    if state == "reserved":
        if work.tracker():
            with work.admission():
                work.on_acceptance({"id": work.key, "identifier": work.local})
        else:
            asyncio.run(counter.enqueue(work))
        _boundary("local", work)
        return
    if state == "accepted":
        work.fence()
        _boundary("before_send", work)
        result = asyncio.run(counter.submit(work))
        _boundary("broker_returned", work)
        if result.get("submission_state") == "not_sent":
            _close(work, "void")
        elif not result.get("job_id"):
            _unknown(work)
        else:
            with work.s.transaction(write=True, allow_archived=True) as db:
                work.locked(db)
                work.change(db, work.row["state"], job_id=result["job_id"])


def advance(s, *, now=None):
    """At most one phase per wake. A claim from a dead process is never reused."""
    now = time.time() if now is None else now
    with s.transaction(allow_archived=True) as db:
        if not policy.active(db, s):
            return False
    work = _claim(s, now)
    if not work:
        return False
    try:
        _step(work)
    except LostLease:
        return False
    except Exception as exc:  # noqa: BLE001 - SDK and transport errors share the same reconciliation boundary
        # A service or storage failure after handoff never authorizes a retry.
        logger.warning("问题核对暂未完成 (%s)", type(exc).__name__)
        with s.transaction(allow_archived=True) as db:
            work.locked(db)
        if work.row["state"] in ("sending", "running", "unknown"):
            _unknown(work)
        elif work.row["state"] != "closing" and (
            work.row["state"] != "reserved"
            or isinstance(exc, (ValueError, PermissionError, LookupError))
        ):
            _close(work, "void")
    finally:
        work.release()
    return True
