"""One supervised dispatcher. Never resubmit an intent or infer a terminal state from a timeout."""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import sqlite3
from uuid import uuid4

from fastapi import HTTPException

from ...protocol.compute import Action, Submission
from .. import job_protocol, site_files, site_metering
from .catalog import Catalog, Rejected, require
from .gateway import FINAL, outcome, payload
from .station import (
    Station,
    authority,
    cancel_record,
    change_state,
    checked_json_result,
    close_queue,
    file_access,
    ownership,
    publication_id,
    registered_output,
    release,
    verify_grant,
)
from .storage import JOIN, encoded, find, station_io

log = logging.getLogger(__name__)
# This queue retries reconciliation only. A missing receipt never licenses another submit.
RETRY_LIMIT = 8
RETRY_CAP_MS = 60000
WITHDRAWN = {
    "forbidden",
    "authorization_changed",
    "contract_changed",
    "file_access_denied",
    "file_unavailable",
    "recovery_required",
    "receipt_mismatch",
    "untrusted_clock",
}
POISON = {"invalid_contract", "unsupported_capability", "invalid_request"}


def duration(spec):
    return max(spec["limits"]["network_ms"].values()) * 4 + 15000


class Dispatcher(Station):
    _seal_hint = object()
    _checked_hint = None

    def publication_changed(self):
        # A successful seal only wakes the dispatcher. Never trust its caller
        # for the owner, status, output, or a decision to retry a submission.
        self._seal_hint = object()

    def _resume_confirmed_closures(self):
        """Recover a committed no-send decision or an independently sealed result."""
        hint = self._seal_hint
        if self._checked_hint is hint or getattr(self.owner, "compute_review", False):
            return
        startup = self._checked_hint is None
        with self.store.open() as db:
            rows = db.execute(
                JOIN
                + """WHERE r.protected=1 AND d.review_cycle=? AND d.queue_state='reconcile'
                            AND d.next_ms IS NULL AND d.downstream_ref IS NOT NULL
                            AND (? OR (d.execution_state='succeeded' AND d.publication_state='pending'
                                       AND d.reason_code='publication_pending'))""",
                (self.owner.state["cycle"], startup),
            ).fetchall()
        for raw in rows:
            row = dict(raw)
            spec = json.loads(row["approved_spec_ref"])
            ref = json.loads(row["downstream_ref"])
            if ref != self.gateway.reference(row, spec):
                continue
            job = self.gateway.lookup_submission(ref)
            if not job or job["status"] not in FINAL:
                continue
            if (job["send_phase"] == "ack" and job["status"] == row["execution_state"] == "succeeded"
                    and row["publication_state"] == "pending" and row["reason_code"] == "publication_pending"
                    and spec["request"]["output_contract"] == "artifact-bundle-v1" and spec["grant"]):
                if self._published_result(row, spec) is None:
                    continue
            elif job["send_phase"] != "not_sent" or not job.get("evidence"):
                continue
            with self.store.open(write=True) as db:
                self.store.verify(db, row["execution_id"])
                db.execute(
                    """UPDATE dispatch_attempt SET next_ms=?,revision=revision+1
                              WHERE execution_id=? AND revision=? AND next_ms IS NULL""",
                    (self.clock(), row["execution_id"], row["dispatch_revision"]),
                )
        self._checked_hint = hint

    def claim(self, *, only=None):
        """Read the due set without holding the write lock across authority checks."""
        self.writable()
        self._resume_confirmed_closures()
        now = self.clock()
        epoch = self.store.epoch
        cycle = self.owner.state["cycle"]
        with self.store.open() as db:
            candidates = db.execute(
                JOIN
                + """JOIN reservation s USING(execution_id)
                WHERE r.protected=1 AND d.review_cycle=? AND d.queue_state NOT IN('dead','done')
                AND ((d.queue_state='leased' AND (d.epoch<>? OR d.lease_until_ms<=?))
                  OR (d.queue_state<>'leased' AND d.next_ms<=?))
                AND (? IS NULL OR r.execution_id=?)
                ORDER BY d.next_ms,r.rowid""",
                (cycle, epoch, now, now, only, only),
            ).fetchall()
        if not candidates:
            return None
        cfg = Catalog()
        for item in candidates:
            row = dict(item)
            key = row["execution_id"]
            try:
                with self.store.open() as db:
                    self.store.verify(db, key)
                spec = json.loads(row["approved_spec_ref"])
                self.check(row, spec, before_send=not row["downstream_ref"], catalog=cfg)
            except (sqlite3.Error, OSError):
                # Storage failure is not evidence of revoked access or an invalid request.
                log.warning("Station storage unavailable for %s", key)
                continue
            except (Rejected, HTTPException, ValueError, KeyError, TypeError) as error:
                if isinstance(error, Rejected):
                    reason = error.code
                elif isinstance(error, HTTPException):
                    reason = "authorization_changed"
                else:
                    reason = "invalid_contract"
                try:
                    self.block(row, reason, dead=reason in POISON and not row["downstream_ref"])
                except Rejected:
                    # Never repair an unverified row in place. Continue the other owner's queue.
                    log.warning("Station receipt requires review: %s", key)
                continue
            with self.store.open(write=True) as db:
                if not self.unchanged(db, row):
                    continue
                res = db.execute("SELECT * FROM reservation WHERE execution_id=?", (key,)).fetchone()
                if not res["running"] and res["released_ms"] is None and not self.expired(spec, now):
                    running, owner = db.execute(
                        """SELECT count(*), coalesce(sum(tenant_id=? AND user_id=?),0)
                          FROM reservation WHERE running=1 AND released_ms IS NULL""",
                        ownership(row)[1:],
                    ).fetchone()
                    if running >= cfg.parallel or owner >= cfg.user_parallel:
                        continue
                self.store.verify(db, key)
                db.execute(
                    "UPDATE reservation SET running=1 WHERE execution_id=? AND released_ms IS NULL", (key,)
                )
                until = now + duration(spec)
                ready = row["queue_state"] != "reconcile"
                db.execute(
                    """UPDATE dispatch_attempt SET epoch=?,fence=fence+1,revision=revision+1,
                    queue_state=?,holder=?,lease_until_ms=?,next_ms=? WHERE execution_id=?""",
                    (
                        epoch,
                        "leased" if ready else "reconcile",
                        uuid4().hex if ready else None,
                        until if ready else None,
                        until,
                        key,
                    ),
                )
                return find(db, key)
        return None

    @staticmethod
    def unchanged(db, row):
        fresh = find(db, row["execution_id"])
        return fresh and fresh["protected"] and fresh["dispatch_revision"] == row["dispatch_revision"]

    def block(self, row, reason, *, dead=False, retries=None):
        """A permanent pre-send error is a dead letter. Ambiguous work is held for original-ID review."""
        key = row["execution_id"]
        with self.store.change(key) as db:
            require(self.unchanged(db, row), 409, "lease_lost")
            if dead or not row["downstream_ref"]:
                db.execute("UPDATE reservation SET running=0 WHERE execution_id=?", (key,))
            change_state(
                db,
                row,
                self.clock(),
                check_state="known" if dead else "unknown",
                queue_state="dead" if dead else "reconcile",
                holder=None,
                lease_until_ms=None,
                next_ms=None,
                retries=retries if retries is not None else row["retries"],
                reason_code=reason,
                handoff_state="finished" if row["execution_state"] in FINAL else "unknown",
            )

    def renew(self, lease):
        """Only scheduling revision advances. A lost fence or changed permission is final for this holder."""
        row = self.current(lease)
        spec = json.loads(row["approved_spec_ref"])
        self.check(row, spec)
        with self.store.open(write=True) as db:
            row = self.held(db, lease)
            until = self.clock() + duration(spec)
            require(row["queue_state"] == "leased", 409, "lease_lost")
            db.execute(
                """UPDATE dispatch_attempt SET revision=revision+1,lease_until_ms=?,next_ms=?
                        WHERE execution_id=?""",
                (until, until, row["execution_id"]),
            )

    async def heartbeat(self, lease, task):
        delay = duration(json.loads(lease["approved_spec_ref"])) / 3000
        while True:
            await asyncio.sleep(delay)
            try:
                await station_io(self.renew, lease)
            except Exception:
                task.cancel()
                return

    @staticmethod
    def expired(spec, now, job=None):
        limits = spec["limits"]
        deadlines = [limits["total_deadline_ms"]]
        if job is None or job["send_phase"] == "prepared":
            deadlines.append(limits["queue_deadline_ms"])
        if job and job.get("run_deadline_ms") is not None:
            deadlines.append(job["run_deadline_ms"])
        return now >= min(deadlines)

    def held(self, db, lease):
        self.writable()
        key = lease["execution_id"]
        row = find(db, key)
        now = self.clock()
        require(
            row
            and row["epoch"] == self.store.epoch == lease["epoch"]
            and row["fence"] == lease["fence"]
            and row["holder"] == lease["holder"]
            and row["queue_state"] == lease["queue_state"]
            and row["queue_state"] in ("leased", "reconcile")
            and (row["holder"] or row["next_ms"] == lease["next_ms"])
            and (row["lease_until_ms"] or row["next_ms"] or 0) > now,
            409,
            "lease_lost",
        )
        return row

    def current(self, lease):
        with self.store.open() as db:
            self.store.verify(db, lease["execution_id"])
            return self.held(db, lease)

    def check(self, row, spec, *, before_send=False, catalog=None, read_publication=False):
        scope = ownership(row)
        require(self.clock() >= max(row["accepted_ms"], row["updated_ms"]), 503, "untrusted_clock")
        require(authority(scope) == row["authority_ref"], 403, "authorization_changed")
        device = before_send and spec["device"] and not spec.get("client_id")
        catalog = catalog or Catalog()
        if read_publication and not before_send and row["target_id"] in catalog.invalid:
            target = catalog.retired_publication(row, spec, scope)
        else:
            target = catalog.get(row["target_id"], scope, device, existing=True)
        require(
            (target.mapping == spec["mapping"] and target.info["contract_digest"] == row["contract_digest"])
            or (read_publication and not before_send and target.preserves_publication(row, spec)),
            409,
            "contract_changed",
        )
        req = Submission.model_validate(spec["request"])
        require(req.checksum(scope) == row["request_digest"], 409, "receipt_mismatch")
        if before_send:
            if spec.get("client_id"):
                from .clients import check_dispatch
                check_dispatch(spec["client_id"], scope, target)
            # Limits were approved at acceptance and must survive a later policy change.
            if spec["grant"]:
                access = file_access(scope, expected=spec["grant"])
                with access.store._connection() as db:
                    require(verify_grant(db, row, spec) == "reading", 409, "file_unavailable")
                access.check()
        return target

    def defer(self, lease, reason=None, *, confirmed_active=False):
        """Unknown work keeps its slot. Tracking never goes back to the new submission path."""
        key = lease["execution_id"]
        now = self.clock()
        row = self.current(lease)
        uncertain = bool(reason)
        tries = min(row["retries"] + 1, RETRY_LIMIT) if uncertain and not confirmed_active else 0
        if reason in WITHDRAWN or reason in POISON or tries >= RETRY_LIMIT:
            proven = not row["downstream_ref"]
            if not proven and (reason in POISON or tries >= RETRY_LIMIT):
                original = self.gateway.lookup_submission(json.loads(row["downstream_ref"]))
                proven = bool(original and original["send_phase"] == "prepared")
            dead = proven and reason not in WITHDRAWN and not row["stop_origin"]
            self.block(row, reason, dead=dead, retries=tries)
            if reason == "publication_pending":
                # Seal may have raced the final failed read and this commit.
                self.publication_changed()
            return
        delay = 300
        if confirmed_active:
            delay = 2000
        elif uncertain:
            upper = min(RETRY_CAP_MS, 250 * (2**tries))
            delay = upper - secrets.randbelow(upper // 2 + 1)
        elif (row["execution_state"] == "running" and row["handoff_state"] == "independent"
              and not row["stop_origin"] and row["started_ms"] is not None and now - row["started_ms"] >= 15000):
            # A stable remote job needs no new receipt every 300 ms. Claim and
            # release are durable writes. Keep the fast cadence near a deadline.
            total = json.loads(row["approved_spec_ref"])["limits"]["total_deadline_ms"]
            remaining = min(total, row["run_deadline_ms"] or total) - now
            # Poll long, healthy jobs less often. A stop action sets next_ms
            # to now independently, and neither lease nor deadline is renewed.
            if remaining > 2000 and now - row["started_ms"] >= 45000:
                delay = 2000
            elif remaining > 1000:
                delay = 1000
        queue = dict(
            holder=None,
            lease_until_ms=None,
            next_ms=now + delay,
            retries=tries,
            queue_state="reconcile" if uncertain else "tracking",
        )
        if uncertain and (row["check_state"] != "unknown" or row["reason_code"] != reason):
            with self.store.change(key) as db:
                row = self.held(db, lease)
                change_state(
                    db,
                    row,
                    now,
                    check_state="unknown",
                    reason_code=reason,
                    **queue,
                    handoff_state="finished" if row["execution_state"] in FINAL else "unknown",
                )
        else:
            with self.store.open(write=True) as db:
                self.held(db, lease)
                db.execute(
                    """UPDATE dispatch_attempt SET holder=NULL,lease_until_ms=NULL,queue_state=?,
                       next_ms=?,retries=?,revision=revision+1 WHERE execution_id=?""",
                    (queue["queue_state"], queue["next_ms"], tries, key),
                )

    def terminal(self, lease, state, reason, *, job=None, result=None, executed=False, pending=False):
        now = self.clock()
        key = lease["execution_id"]
        with self.store.change(key, "publish" if result is not None else "decision") as db:
            row = self.held(db, lease)
            require(
                row["execution_state"] not in FINAL or row["execution_state"] == state, 409, "version_conflict"
            )
            spec = json.loads(row["approved_spec_ref"])
            publishes = spec["request"]["output_contract"] == "artifact-bundle-v1"
            phase = "pending" if pending else "published" if publishes and result else "none"
            queue = (
                close_queue()
                if not pending
                else dict(queue_state="tracking", holder=None, lease_until_ms=None, next_ms=now + 500, retries=0)
            )
            final = change_state(
                db,
                row,
                now,
                execution_state=state,
                check_state="known",
                reason_code=reason,
                handoff_state="finished",
                publication_state=phase,
                result_ref=encoded(result) if result is not None else None,
                started_ms=job.get("started_ms") if job else None,
                remote_id=job.get("remote_id") if job else None,
                run_deadline_ms=job.get("run_deadline_ms") if job else None,
                **queue,
            )
            output = result["size"] if result and publishes else None
            if row["execution_state"] not in FINAL:
                release(
                    db, final, now, executed=executed, end=job.get("ended_ms") if job else None, output=output
                )
            elif output is not None:
                db.execute("UPDATE station_usage SET output_bytes=? WHERE execution_id=?", (output, key))
            if site_metering.enabled():
                site_metering.compute_finish(db, final, job, pending=pending, output=output)
            if state != "succeeded" or not publishes:
                self.unpin(db, final)

    def track(self, lease, job, *, complete=False, observed_active=False):
        """Only the original job's persistent facts advance a visible state."""
        row = self.current(lease)
        if row["stop_origin"] and job["stop_phase"] != "confirmed":
            # A fresh status for the original remote ID proves it is still
            # active, even if the cancellation decision is not yet known.
            active = observed_active and not self.expired(json.loads(row["approved_spec_ref"]), self.clock(), job)
            return self.defer(lease, "cancel_pending", confirmed_active=active)
        state = job["status"]
        if state not in ("dispatching", "running"):
            return self.defer(lease, "outcome_unknown")
        updates = dict(
            execution_state=state,
            check_state="known",
            handoff_state="independent" if job["send_phase"] == "ack" else "verifying",
            reason_code=None,
            started_ms=job["started_ms"],
            remote_id=job["remote_id"],
            run_deadline_ms=job["run_deadline_ms"],
        )
        if all(row[k] == v for k, v in updates.items()):
            if complete:
                self.defer(lease)
            return
        if complete:
            updates.update(
                queue_state="tracking",
                holder=None,
                lease_until_ms=None,
                retries=row["retries"] if job["send_phase"] == "prepared" else 0,
                next_ms=self.clock() + 300,
            )
        elif row["queue_state"] == "reconcile":
            # A recovered prepared receipt goes through a fresh lease before first send.
            updates.update(queue_state="tracking", next_ms=self.clock())
        with self.store.change(row["execution_id"]) as db:
            change_state(db, self.held(db, lease), self.clock(), **updates)

    async def work(self, lease):
        pulse = asyncio.create_task(self.heartbeat(lease, asyncio.current_task())) if lease["holder"] else None
        try:
            await self._execute(lease)
        finally:
            if pulse:
                pulse.cancel()
                await asyncio.gather(pulse, return_exceptions=True)

    async def _execute(self, lease):
        key = lease["execution_id"]
        try:
            await self.advance(lease)
        except (Rejected, HTTPException) as exc:
            try:
                await station_io(self.defer, lease, exc.code if isinstance(exc, Rejected) else "authorization_changed")
            except Rejected:
                pass
        except Exception as exc:
            log.warning("Site job %s held (%s)", key, type(exc).__name__)
            try:
                await station_io(self.defer, lease, "outcome_unknown")
            except Exception:
                log.warning("Cannot update held site job %s", key)

    def _prepare_handoff(self, lease):
        """Record the handoff durably before allowing a first submit. No network I/O."""
        key = lease["execution_id"]
        self.before("leased", key)
        row = self.current(lease)
        spec = json.loads(row["approved_spec_ref"])
        ref = self.gateway.reference(row, spec)
        if row["downstream_ref"] is None:
            reservation = spec.get("catalog", {}).get("reservation_id")
            if reservation:
                try:
                    if site_metering.confirm(self.store.open, key, reservation, compute=True) is False:
                        self.terminal(lease, "failed", "authorization_changed")
                        return None
                except HTTPException as error:
                    if error.status_code != 503:
                        raise
                    raise Rejected(503, "outcome_unknown") from None
            self.check(row, spec, before_send=True)
            now = self.clock()
            if self.expired(spec, now):
                self.terminal(lease, "failed", "expired_before_send")
                return None
            if row["check_state"] == "unknown":
                # No handoff was recorded. Return to ready after an explicit recovery check.
                with self.store.change(key) as db:
                    change_state(
                        db,
                        self.held(db, lease),
                        now,
                        queue_state="ready",
                        check_state="known",
                        handoff_state="verifying",
                        next_ms=now,
                        reason_code=None,
                    )
                return None
            with self.store.change(key, "dispatch") as db:
                row = self.held(db, lease)
                require(not row["stop_origin"] and not row["downstream_ref"], 409, "cancel_pending")
                db.execute(
                    "UPDATE dispatch_attempt SET downstream_ref=?,revision=revision+1 WHERE execution_id=?",
                    (encoded(ref), key),
                )
            self.before("handoff", key)
            row = self.current(lease)
            self.check(row, spec, before_send=True)
            return spec, ref, True
        require(json.loads(row["downstream_ref"]) == ref, 409, "receipt_mismatch")
        return spec, ref, False

    async def advance(self, lease):
        prepared = await station_io(self._prepare_handoff, lease)
        if prepared is None:
            return
        spec, ref, first = prepared
        if first:
            # Same submit_job handler as the worker-only MCP. Replays always take lookup_submission.
            job = await job_protocol.submit_authorized(self.gateway, dict(mapping=ref, now=self.clock()))
            self.before("prepared", lease["execution_id"])
        else:
            job = await station_io(self.gateway.lookup_submission, ref)
        if not job or job.get("mapping") != ref:
            return await station_io(self.defer, lease, "handoff_unknown")
        row = await station_io(self.current, lease)
        if job["status"] in FINAL:
            return await station_io(self.settle, lease, job, spec)
        if job["send_phase"] == "prepared":
            if row["stop_origin"] or self.expired(spec, self.clock()):
                return await station_io(self.not_sent, lease, job, row)
            target = await station_io(self.check, row, spec, before_send=True)
            if row["queue_state"] == "reconcile":
                return await station_io(self.track, lease, job, complete=True)
            await station_io(self.track, lease, job)
            return await self.send(lease, target, spec, job)
        target = await station_io(self.check, row, spec)
        await self.follow(lease, target, spec, job)

    def not_sent(self, lease, job, row):
        origin = row["stop_origin"]
        job = self.gateway.update(
            job,
            status="cancelled" if origin else "failed",
            stop_origin=origin,
            stop_phase="confirmed" if origin else "none",
            send_phase="not_sent",
            reason="cancelled_before_send" if origin else "expired_before_send",
            ended_ms=self.clock(),
        )
        self.before("not_sent", row["execution_id"])
        return self.settle(lease, job, json.loads(row["approved_spec_ref"]))

    async def send(self, lease, target, spec, job):
        row = self.current(lease)
        data = payload(row, spec)
        grant = spec["grant"]
        headers = {}
        if grant:
            headers = {"X-TCode-Output": row["execution_id"]}
        selection = spec.get("catalog", {}).get("selection")
        if selection:
            headers.update({"X-TCode-Deployment": selection["deployment"], "X-TCode-Pool": selection["pool"]})
        schema = target.mapping["tool"]["inputSchema"]
        if schema.get("x-tcode-dispatch") == "revision-v1":
            headers["X-TCode-Execution-Revision"] = schema["x-execution-revision"]
        key = row["execution_id"]

        def record_intent():
            current = self.current(lease)
            self.check(current, spec, before_send=True)
            now = self.clock()
            if current["stop_origin"] or self.expired(spec, now):
                self.not_sent(lease, job, current)
                raise Rejected(409, "not_sent")
            began = now if spec["limits"]["run_origin"] == "intent" else None
            return self.gateway.update(
                job,
                kind="dispatch",
                send_phase="intent",
                intent_ms=now,
                started_ms=began,
                run_deadline_ms=began + spec["limits"]["run_ms"] if began is not None else None,
            )

        async def start():
            nonlocal job
            job = await station_io(record_intent)
            # No suspension between the final fence, authority and deadline
            # checks and the MCP call. A cancelled write cannot trigger a send.
            self.before("intent", key)
            current = self.current(lease)
            self.check(current, spec, before_send=True)
            require(
                not current["stop_origin"]
                and not self.expired(spec, self.clock(), job)
                and self.clock() < spec["limits"]["queue_deadline_ms"],
                409,
                "outcome_unknown",
            )

        args = dict(request_id=job["job_id"], tool=data["target_tool"], arguments=data["arguments"])
        result = await self.gateway.invoke(
            target,
            data["call_context"],
            spec["limits"]["network_ms"]["submit"],
            "submitTool",
            args,
            headers=headers,
            before=start,
        )
        self.before("responded", key)
        await station_io(self.current, lease)
        require(job["send_phase"] == "intent", 409, "outcome_unknown")
        job = await station_io(self.ack, job, result, spec)
        self.before("ack", key)
        if job["status"] in FINAL:
            return await station_io(self.settle, lease, job, spec)
        return await station_io(self.track, lease, job, complete=True)

    def ack(self, job, fact, spec):
        remote = fact.get("job_id")
        require(
            isinstance(remote, str)
            and remote.isascii()
            and remote.isprintable()
            and remote
            and len(remote) <= 128
            and "/" not in remote
            and "\\" not in remote
            and fact.get("request_id", job["job_id"]) == job["job_id"]
            and fact.get("submission_state") != "unknown"
            and fact.get("remote_outcome") != "unknown",
            409,
            "outcome_unknown",
        )
        return self.gateway.update(job, send_phase="ack", remote_id=remote, received_ms=self.clock())

    def _deadline_stop(self, lease, now):
        key = lease["execution_id"]
        with self.store.change(key) as db:
            row = self.held(db, lease)
            require(not row["stop_origin"], 409, "cancel_pending")
            decision = Action(
                action="cancel",
                attempt=1,
                expected_revision=row["revision"],
                operation_id="deadline-" + key,
            )
            cancel_record(db, row, decision, "deadline", now)
            return change_state(
                db, row, now, stop_origin="deadline", handoff_state="unknown", reason_code="cancel_pending"
            )

    async def follow(self, lease, target, spec, job):
        key = lease["execution_id"]
        context = payload(lease, spec)["call_context"]
        network = spec["limits"]["network_ms"]
        if job["send_phase"] == "intent":
            require("lookupTool" in target.mapping["execution"], 409, "outcome_unknown")
            fact = await self.gateway.invoke(
                target, context, network["query"], "lookupTool", {"request_id": job["job_id"]}
            )
            self.current(lease)
            # A restart can race the original submit reaching the worker.
            # Absence is ambiguous. Retry lookup only, never submit again.
            if not fact:
                return await station_io(self.defer, lease, "outcome_unknown")
            require(fact.get("request_id") == job["job_id"], 409, "receipt_mismatch")
            job = await station_io(self.ack, job, fact, spec)
        require(job["send_phase"] == "ack" and job["remote_id"], 409, "outcome_unknown")
        row = await station_io(self.current, lease)
        now = self.clock()
        can_cancel = "cancel" in spec["target"]["actions"]
        if self.expired(spec, now, job) and not row["stop_origin"] and can_cancel:
            row = await station_io(self._deadline_stop, lease, now)
        params = dict(job_id=job["remote_id"])
        if row["stop_origin"] and job["stop_phase"] == "none":

            def record_stop():
                fresh = self.current(lease)
                self.check(fresh, spec)
                require(fresh["stop_origin"] == row["stop_origin"], 409, "version_conflict")
                with self.store.open() as db:
                    op = db.execute(
                        "SELECT operation_id FROM station_action WHERE execution_id=?", (key,)
                    ).fetchone()
                require(op, 409, "outcome_unknown")
                return self.gateway.update(
                    job,
                    kind="dispatch",
                    stop_phase="intent",
                    stop_origin=row["stop_origin"],
                    stop_operation=op[0],
                    stop_requested_ms=self.clock(),
                )

            async def start():
                nonlocal job
                job = await station_io(record_stop)
                self.before("stop_intent", key)
                fresh = self.current(lease)
                self.check(fresh, spec)
                require(fresh["stop_origin"] == job["stop_origin"], 409, "version_conflict")

            fact = await self.gateway.invoke(
                target, context, network["cancel"], "cancelTool", params, before=start
            )
            self.before("stop_responded", key)
        else:
            fact = await self.gateway.invoke(target, context, network["query"], "statusTool", params)
        await station_io(self.current, lease)
        state = outcome(fact)
        require(fact.get("job_id") == job["remote_id"], 409, "receipt_mismatch")
        if state == "unknown":
            if job.get("observed") != "unknown":
                await station_io(self.gateway.update, job, observed="unknown")
            return await station_io(self.defer, lease, "cancel_pending" if row["stop_origin"] else "outcome_unknown")
        started = job["started_ms"]
        deadline = job["run_deadline_ms"]
        now = self.clock()
        if spec["limits"]["run_origin"] == "started" and state in ("running", "succeeded", "publishing"):
            stamp = fact.get("started_ms")
            require(
                type(stamp) is int
                and job["intent_ms"] <= stamp <= now
                and (started is None or started == stamp),
                409,
                "start_unverified",
            )
            started = stamp
            deadline = started + spec["limits"]["run_ms"]
        if state in ("running", "dispatching"):
            if job["status"] == "running" and state == "dispatching":
                return await station_io(self.defer, lease, "outcome_unknown")
            job = await station_io(
                self.gateway.update, job, status=state, observed=state, started_ms=started, run_deadline_ms=deadline
            )
            if not can_cancel and self.expired(spec, now, job):
                return await station_io(self.defer, lease, "deadline_unconfirmed")
            return await station_io(self.track, lease, job, complete=True, observed_active=True)

        confirmation = dict(
            started_ms=started,
            run_deadline_ms=deadline,
            ended_ms=now,
            observed=state,
            execution_count=fact.get("executions") if type(fact.get("executions")) is int else None,
        )
        if spec.get("catalog", {}).get("reservation_id"):
            confirmation["meter"] = site_metering.meter(fact, job, key)
        # Allow only this typed rejection before the provider invokes the
        # method. Never relay an arbitrary provider error or infer zero usage.
        if (state == "failed" and confirmation["execution_count"] == 0
                and fact.get("reason_code") in ("invalid_arguments", "file_grant_unavailable")):
            confirmation["reason"] = fact["reason_code"]
        if state == "publishing":
            require(
                spec["grant"]
                and type(fact.get("computed_ms")) is int
                and job["intent_ms"] <= fact["computed_ms"] <= now,
                409,
                "outcome_unknown",
            )
            confirmation["ended_ms"] = fact["computed_ms"]
            state = "succeeded"
        if state == "cancelled":
            confirmation["stop_phase"] = "confirmed"
        if state == "succeeded" and spec["request"]["output_contract"] == "json":
            result = await self.gateway.invoke(target, context, network["query"], "resultTool", params)
            self.current(lease)
            require(
                result.get("job_id", job["remote_id"]) == job["remote_id"]
                and result.get("remote_outcome") != "unknown",
                409,
                "outcome_unknown",
            )
            confirmation["result"] = await station_io(checked_json_result, row, spec, result)
        job = await station_io(self.gateway.update, job, status=state, **confirmation)
        self.before("terminal", key)
        return await station_io(self.settle, lease, job, spec)

    def _published_result(self, row, spec):
        from ...artifact_sdk import sdk

        sdk()
        from tcode_artifacts.space import Problem

        try:
            self.check(row, spec)
            # Verify the exact sealed receipt before crediting it. Ordinary
            # member and worker file reads require that credit already.
            grant = spec["grant"]
            receipt = site_files.inspect_output(
                None, grant, publication_id(grant, row["execution_id"]), task_owner=ownership(row)[1:]
            )
            return registered_output(receipt)
        except (ValueError, Problem, HTTPException, Rejected, OSError, sqlite3.Error):
            return None

    def settle(self, lease, job, spec):
        row = self.current(lease)
        state = job["status"]
        result = job.get("result")
        executed = job["send_phase"] == "ack" and job.get("execution_count") != 0
        if state == "succeeded" and spec["request"]["output_contract"] == "artifact-bundle-v1":
            result = self._published_result(row, spec)
            if result is None:
                if row["execution_state"] == "succeeded":
                    return self.defer(lease, "publication_pending")
                return self.terminal(
                    lease, state, "publication_pending", job=job, executed=executed, pending=True
                )
        return self.terminal(lease, state, job.get("reason"), job=job, result=result, executed=executed)

    async def run(self):
        from .completions import notify_sessions
        notices = asyncio.create_task(notify_sessions(self), name="site-session-notices")
        tasks = set()
        try:
            while self.enabled:
                try:
                    while not self.paused and len(tasks) < 16:
                        lease = await station_io(self.claim)
                        if not lease or not self.enabled or self.paused:
                            break
                        task = asyncio.create_task(self.work(lease))
                        tasks.add(task)
                        task.add_done_callback(tasks.discard)
                except Exception as exc:
                    log.warning("Station acquisition suspended (%s)", type(exc).__name__)
                    await asyncio.sleep(1)
                await asyncio.sleep(0.15)
        finally:
            self.enabled = False
            notices.cancel()
            for task in tasks:
                task.cancel()
            await asyncio.gather(notices, *tasks, return_exceptions=True)
