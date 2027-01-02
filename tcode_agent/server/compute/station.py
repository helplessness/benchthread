"""User-owned site receipts, authorizations, reservations and business revisions."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import sqlite3
import time
from datetime import datetime, timezone
from uuid import uuid4

from fastapi import HTTPException

from ...file_lock import StateLockBusy
from ...maintenance.paths import Blocked
from ...protocol.compute import Action, Submission, input_fact
from ...protocol.inference import digest
from .. import auth, resource_access, site_files, site_identity, site_metering
from ..server_discovery import site
from .attachments import file_slots
from .catalog import Catalog, FieldError, Rejected, require
from .gateway import Gateway, public_result
from .clients import Client
from .storage import JOIN, STATION, TERMINAL, Store, encoded, find, station_io


def subject(actor):
    user = actor.check()
    require(user.tenant_id, 403, "forbidden")
    return site().instance, user.tenant_id, user.user_id


def registered_output(receipt):
    """File service facts only. Registration is not a claim about scientific validity."""
    return dict(
        publication=receipt["id"],
        ref=receipt["ref"],
        size=receipt["size"],
        manifest_digest=digest(receipt["manifest"]),
        source="site",
        verification="registered",
        conclusion="unconfirmed",
        count=receipt["count"],
    )


def ownership(row):
    return row["instance_id"], row["tenant_id"], row["user_id"]


def reviewed_result(owner, row):
    """Only for explicit reads of a verified result. Never use to dispatch or deliver."""
    cycle = owner.state["cycle"]
    if row["review_cycle"] == cycle:
        return True
    from ...maintenance.relocate import history_start

    return (row["protected"] and row["execution_state"] == "succeeded"
            and row["handoff_state"] == "finished" and row["check_state"] == "known"
            and row["queue_state"] == "done" and row["publication_state"] in ("none", "published")
            and history_start(owner) <= row["review_cycle"] < cycle)


def authority(scope):
    instance, tenant, user = scope
    with auth._connect() as db:
        site_identity.verify_db(db)
        require(instance == site().instance and site_identity.membership(db, user, tenant), 403, "forbidden")
        return digest(
            [
                *scope,
                *(site_identity.generation(db, t, u) for t, u in ((tenant, ""), (tenant, user), ("", user))),
            ]
        )


def file_access(scope, *, actor=None, expected=None):
    try:
        access = site_files.local_task(actor) if actor else site_files.background_task(*scope[1:])
    except HTTPException as exc:
        raise Rejected(exc.status_code, "file_access_denied") from None
    require(
        not expected or (access.scope == expected["scope"] and access.authority == expected["authority"]),
        403,
        "file_access_denied",
    )
    return access


def invoke(access, op, **kw):
    from tcode_artifacts.space import Problem

    try:
        return access.invoke(op, {"binding": access.binding, **kw})
    except Problem as exc:
        raise Rejected(exc.status, "file_unavailable") from None


def checked_json_result(row, spec, value, actor=None):
    """Validate embedded member names against this job only, on receipt and on read."""
    names = None

    def member(name):
        nonlocal names
        if names is None:
            names = set()
            access = None
            for item in spec["request"]["inputs"]:
                if item["ref"]["kind"] != "artifact_bundle":
                    continue
                if access is None:
                    require(spec.get("grant"), 409, "invalid_result")
                    access = file_access(ownership(row), actor=actor, expected=spec["grant"])
                info = invoke(access, "stat", ref=item["ref"])
                require(input_fact(item["pointer"], info) == item, 409, "input_changed")
                names.update(entry["relative_path"] for entry in info["manifest"]["files"])
        return name in names

    return public_result(value, input_member=member)


def verify_inputs(access, req, target):
    # New admissions only. Legacy extension lists are matching hints for
    # chat. Only an explicit requirement constrains an API binding.
    if not req.inputs:
        return 0
    schema = target.info["input_schema"]
    try:
        slots = file_slots(target.info)
    except (KeyError, TypeError, ValueError, AttributeError):
        raise Rejected(409, "contract_changed") from None
    objects = 0
    for item in req.inputs:
        info = invoke(access, "stat", ref=item.ref)
        require(input_fact(item.pointer, info) == item.model_dump(), 409, "input_changed")
        field = item.pointer[1:].split("/")
        manifest = info["manifest"]
        slot = slots[field[0]]
        if slot.enforce_extensions and not slot.accepts(manifest["name"], manifest["kind"], manifest):
            raise FieldError(schema, ".".join(field), "文件格式不符合工具声明")
        objects += info["count"]
    return objects


def output_budget(req, count, budget=None):
    """Size one publication from verified *members*, including directory inputs."""
    if req.output_contract != "artifact-bundle-v1":
        return 0, 0
    if budget is not None:
        # Explicit operator caps always win. One additional slot holds the bundle.
        return budget["bytes"], budget["members"] + 1

    from ...artifact_sdk import sdk

    sdk()
    from tcode_artifacts.space import MAX_BYTES, MAX_MEMBERS

    # Preserve the original zero/single-file allowance. Batch jobs can produce
    # both a human-readable report and a structured result for each member.
    overhead = max(1, count) * 256 * 1024
    size = min(MAX_BYTES, sum(x.size for x in req.inputs) + overhead)
    members = min(MAX_MEMBERS, max(1, 2 * count))
    return size, members + 1


def register_files(db, req, access, execution, *, size, slots):
    from tcode_artifacts.space import Problem

    publishes = req.output_contract == "artifact-bundle-v1"
    try:
        key = access.reserve_job(
            db,
            execution=execution,
            inputs=[x.ref for x in req.inputs],
            output=dict(kind="artifact_bundle", name=execution, version="1") if publishes else None,
            max_bytes=size,
            max_objects=slots,
        )
    except Problem as exc:
        raise Rejected(
            exc.status, "insufficient_storage" if exc.status == 507 else "file_unavailable"
        ) from None
    return dict(
        id=key,
        authority=access.authority,
        scope=access.scope,
        service=access.store.service_id,
        reserved_bytes=size,
        objects=slots,
    )


def publication_id(grant, execution):
    from tcode_artifacts.space import fingerprint
    return fingerprint(grant["scope"], execution, 1, execution, "1")


def verify_grant(db, row, spec):
    """Use the same read-only checks before handoff and on sealed recovery copies."""
    from tcode_artifacts.space import fingerprint, object_ref

    grant = spec["grant"]
    inputs = spec["request"]["inputs"]
    key = row["execution_id"]
    refs = [item["ref"] for item in inputs]
    issued = db.execute(
        "SELECT * FROM space_jobs WHERE id=? AND binding=?", (grant["id"], grant["authority"])
    ).fetchone()
    publishes = spec["request"]["output_contract"] == "artifact-bundle-v1"
    request = dict(
        execution=key,
        attempt=1,
        inputs=refs,
        versions=[ref["version"] for ref in refs],
        output=dict(name=key, kind="artifact_bundle", version="1") if publishes else None,
    )
    require(
        issued
        and json.loads(issued["request"]) == request
        and grant["id"] == fingerprint(grant["scope"], key, 1)
        and issued["publication"] == (publication_id(grant, key) if publishes else None),
        503,
        "recovery_required",
    )
    state = issued["state"]
    require(
        state in (("reading", "computed", "publishing", "published", "quarantined", "revoked")
                  if publishes else ("reading", "completed", "revoked"))
        and (row["publication_state"] != "published" or state == "published"),
        503,
        "recovery_required",
    )
    held = db.execute("SELECT bytes,slots FROM space_reservations WHERE job=?", (grant["id"],)).fetchone()
    expected = (grant["reserved_bytes"], grant["objects"]) if publishes and state in ("reading", "computed") else None
    require((tuple(held) if held else None) == expected, 503, "recovery_required")
    pins = {
        r[0] for r in db.execute("SELECT object_id FROM space_pins WHERE holder=?", ("task:" + grant["id"],))
    }
    active = set()
    if state == "reading":
        for item in inputs:
            ref = item["ref"]
            oid = ref.get("artifact_id") or ref.get("bundle_id")
            active.add(oid)
            value = db.execute(
                """SELECT manifest,size FROM space_transfers
                             WHERE object_id=? AND binding=? AND state='sealed'""",
                (oid, grant["scope"]),
            ).fetchone()
            require(value, 503, "recovery_required")
            manifest = json.loads(value[0])
            info = dict(
                ref=object_ref(grant["service"], grant["scope"], manifest, oid),
                manifest=manifest,
                size=value[1],
            )
            require(input_fact(item["pointer"], info) == item, 503, "recovery_required")
    require(pins == active, 503, "recovery_required")
    return state


def event(db, row):
    public = {
        k: row[k]
        for k in (
            "execution_id",
            "attempt",
            "revision",
            "handoff_state",
            "execution_state",
            "publication_state",
            "check_state",
            "reason_code",
            "stop_origin",
            "updated_ms",
        )
    }
    db.execute(
        "INSERT INTO station_event VALUES (?,?,?)", (row["execution_id"], row["revision"], encoded(public))
    )


def change_state(db, row, now, **updates):
    """Caller holds a station write transaction. A visible change yields exactly one event."""
    visible = updates.pop("handoff_state", row["handoff_state"])
    keys = set(updates)
    assert keys <= {
        "publication_state",
        "reason_code",
        "execution_state",
        "check_state",
        "queue_state",
        "stop_origin",
        "fence",
        "holder",
        "lease_until_ms",
        "next_ms",
        "remote_id",
        "started_ms",
        "run_deadline_ms",
        "downstream_ref",
        "result_ref",
        "review_cycle",
        "retries",
    }
    updates.update(updated_ms=now)
    key = row["execution_id"]
    db.execute(
        "UPDATE dispatch_attempt SET revision=revision+1,"
        + ",".join(k + "=?" for k in updates)
        + " WHERE execution_id=?",
        (*updates.values(), key),
    )
    require(
        db.execute(
            """UPDATE station_request SET revision=revision+1,handoff_state=?
                           WHERE execution_id=? AND revision=?""",
            (visible, key, row["revision"]),
        ).rowcount
        == 1,
        409,
        "version_conflict",
    )
    after = find(db, key)
    event(db, after)
    return after


def close_queue():
    return dict(queue_state="done", holder=None, lease_until_ms=None, next_ms=None)


def cancel_record(db, row, action, origin, now, done=False):
    key = row["execution_id"]
    db.execute(
        "INSERT INTO station_action VALUES (?,?,?,?,?,?,?,?,?)",
        (
            key,
            action.operation_id,
            1,
            action.checksum(key),
            action.expected_revision,
            origin,
            now,
            "confirmed" if done else "pending",
            row["revision"] + 1,
        ),
    )


def release(db, row, now, *, executed=False, end=None, output=None):
    key = row["execution_id"]
    require(
        db.execute(
            "UPDATE reservation SET released_ms=?,running=0 WHERE execution_id=? AND released_ms IS NULL",
            (now, key),
        ).rowcount
        == 1,
        409,
        "version_conflict",
    )
    if executed:
        spec = json.loads(row["approved_spec_ref"])
        started = row["started_ms"]
        elapsed = max(0, end - started) if end is not None and started is not None else None
        waited = max(0, started - row["accepted_ms"]) if started is not None else None
        db.execute(
            "INSERT INTO station_usage VALUES (?,?,?,?,?,?,?)",
            (key, 1, waited, elapsed, sum(i["size"] for i in spec["request"]["inputs"]), output, now),
        )
    if row["stop_origin"]:
        db.execute(
            "UPDATE station_action SET state=? WHERE execution_id=?",
            ("confirmed" if row["execution_state"] == "cancelled" else "already_finished", key),
        )


class _BusyAtAdmission(Exception):
    """Only raised before a session-linked reservation can commit."""


class Station:
    def __init__(self, control):
        self.owner = control
        self._admission_lock = asyncio.Lock()
        self.action_lock = asyncio.Lock()
        self.admitting_session = None
        self.clock = lambda: time.time_ns() // 1_000_000
        self.enabled = True
        self.before = lambda *_: None  # injectable crash boundary, no request/environment hooks
        self.paused = os.getenv("TCODE_SITE_COMPUTE_PAUSED") == "1"
        self.instance = site().instance
        new = not control.scope.get("site_compute")
        path = control.root / STATION
        require(not new or not path.exists(), 503, "recovery_required")
        self.store = Store(control, "station", path, new)
        try:
            self.gateway = Gateway(control, new)
        except (OSError, sqlite3.Error, Blocked, Rejected):
            if new or getattr(control, "compute_review", False):
                raise
            # A sealed station receipt is still readable. No effect is safe without its original gateway.
            self.gateway = None
            self.paused = True
        if new:
            control.change(scope={"site_compute": self.instance})
        require(control.scope["site_compute"] == self.instance, 503, "recovery_required")

    def writable(self):
        self.store.guard()
        require(self.gateway, 503, "recovery_required")
        self.gateway.store.guard()
        require(self.enabled and not self.paused, 503, "site_unavailable")

    def targets(self, actor, tid=None, *, existing=False):
        scope = subject(actor)
        catalog = Catalog()
        device = actor.device and not isinstance(actor, Client)
        if tid:
            selected = catalog.get(tid, scope, device, existing=existing)
            require(not isinstance(actor, Client) or actor.allows(selected), 403, "forbidden")
            if existing:
                return selected.info
            matches = resource_access.discover(actor, "compute", [selected.info])
            require(matches, 403, "forbidden")
            return matches[0]
        if self.paused:
            return {"targets": []}
        rows = [t.info for t in catalog.entries.values()
                if (existing or t.accepting) and t.permits(scope, device)
                and (not isinstance(actor, Client) or actor.allows(t))]
        return {"targets": rows if existing else resource_access.discover(actor, "compute", rows)}

    def _lookup(self, db, scope, value, catalog, actor, *, request=False):
        key = "request_id" if request else "execution_id"
        raw = db.execute(
            JOIN + f"WHERE r.instance_id=? AND r.tenant_id=? AND r.user_id=? AND r.{key}=?", (*scope, value)
        ).fetchone()
        if not raw:
            return None
        row = dict(raw)
        self.can_read(row, scope, catalog)
        if isinstance(actor, Client):
            require(actor.can_read(row, catalog.readers[row["target_id"]]), 404, "not_found")
        self.store.verify(db, row["execution_id"], observing=True)
        return row

    def admitted(self, actor, req, catalog, catalog_ref=None):
        scope = subject(actor)
        with self.store.board_snapshot(actor, req.request_id, request=True) as db:
            previous = self._lookup(db, scope, req.request_id, catalog, actor, request=True)
        if previous:
            require(previous["request_digest"] == req.checksum(scope), 409, "idempotency_conflict")
            if catalog_ref is not None:
                recorded = json.loads(previous["approved_spec_ref"]).get("catalog") or {}
                require(recorded.get("ref") == catalog_ref, 409, "idempotency_conflict")
            return previous, None
        self.writable()
        require(
            not req.request_id.startswith("probe-") or getattr(self.owner, "compute_review", False),
            403,
            "forbidden",
        )
        target = catalog.get(req.target_id, scope, actor.device and not isinstance(actor, Client))
        if isinstance(actor, Client):
            require(actor.allows(target) and "submit" in actor.permissions, 403, "forbidden")
        target.validate(req)
        if req.inputs:
            verify_inputs(file_access(scope, actor=actor), req, target)
        return None, target

    async def submit(self, actor, req: Submission, *, session=None, catalog_ref=None, window=None):
        result, status, link = await self._admit(actor, req, session, catalog_ref, window)
        if link is not None:
            # The durable decision is committed. Wait for short journal locks off
            # the event loop and never repeat admission or dispatch for an index.
            from .sessions import index_receipt

            try:
                await asyncio.to_thread(index_receipt, actor, link, result)
            except (OSError, Rejected, sqlite3.Error, HTTPException) as exc:
                logging.getLogger(__name__).warning("Station receipt index pending (%s)", type(exc).__name__)
                result["link_pending"] = True
        return result, status

    async def _admit(self, actor, req, session, catalog_ref=None, window=None):
        catalog = await asyncio.to_thread(Catalog)
        previous, target = await asyncio.to_thread(self.admitted, actor, req, catalog, catalog_ref)
        if previous:
            return await asyncio.to_thread(self.replay, actor, previous, session)
        if session is not None:
            from .sessions import session_link

            try:
                await asyncio.to_thread(session_link, actor, session)
            except StateLockBusy:
                raise self._busy_rejection(req) from None
        context = (
            dict(
                rules=target.mapping["rules"], values=req.call_context.values, target_version=req.target_version
            )
            if req.call_context
            else {}
        )
        review = None
        selection = None
        if resource_access.enabled() or catalog_ref is not None:
            signature = req.checksum(await asyncio.to_thread(subject, actor))
            review = (actor, "compute", target.info, catalog_ref, req.request_id, signature)
            checked = await resource_access.review(*review, check=True, window=window)
            selection = checked and checked.reference.get("selection")
        # Capability discovery must not enqueue anything. Recheck all mutable state afterwards.
        try:
            await self.gateway.invoke(target, context, catalog.network_for(target)["query"], "describe",
                                      {"selection": selection} if selection else {})
        except Exception as exc:
            if isinstance(exc, Rejected) and exc.code != "target_unavailable":
                exc.request_id = req.request_id
                raise
            logging.getLogger(__name__).warning("Site target preflight failed: %s", type(exc).__name__)
            # This attempt failed during read-only preflight, before any reservation.
            # A generic 503 after this point must never invite a new submission.
            error = Rejected(503, "target_unavailable")
            error.request_id = req.request_id
            raise error from None

        # No issuer traffic inside SQLite or the station admission lock.
        decision = await resource_access.review(*review, window=window) if review else None
        try:
            require((decision and decision.reference.get("selection")) == selection, 409, "contract_changed")
            return await self._commit_admission(actor, req, session, decision)
        except (Rejected, HTTPException):
            if decision and decision.reservation:
                await station_io(site_metering.rejected, self.store.open, decision)
            raise

    async def _commit_admission(self, actor, req, session, decision):
        # The final session check must be inside admission. If its journal
        # is briefly locked, release SQLite first and retry only that local
        # transaction with the same request ID and all guards re-evaluated.
        for delay in (0, .02, .05, .1, .2):
            if delay:
                await asyncio.sleep(delay)
            try:
                # Serialize the final idempotency check and commit as before.
                # While the worker holds this slot, deletion must see the
                # in-flight session even before its receipt becomes visible.
                async with self._admission_lock:
                    self.admitting_session = session
                    try:
                        return await station_io(self._accept, actor, req, session, decision)
                    finally:
                        self.admitting_session = None
            except _BusyAtAdmission:
                continue
        raise self._busy_rejection(req)

    @staticmethod
    def _busy_rejection(req):
        error = Rejected(503, "session_busy")
        error.request_id = req.request_id
        return error

    def _accept(self, actor, req, session, decision=None):
        catalog = Catalog()
        ref = decision.reference["ref"] if decision else None
        previous, target = self.admitted(actor, req, catalog, ref)
        if previous:
            return self.replay(actor, previous, session)
        scope = subject(actor)
        granted = authority(scope)
        limits = target.limits(req.time_limits)
        key = "exec-" + uuid4().hex
        rid = "run-" + uuid4().hex
        needs_files = req.inputs or req.output_contract == "artifact-bundle-v1"
        access = file_access(scope, actor=actor) if needs_files else None
        worker = None
        with self.store.change(key, "accept", create=True) as db:
            # The site editor uses the same station write lock. Recheck its current
            # decision inside admission, not just before waiting for this lock.
            if "paused" in target.config:
                active = Catalog().get(req.target_id, scope, actor.device and not isinstance(actor, Client))
                require(active.mapping == target.mapping, 409, "contract_changed")
                if isinstance(actor, Client):
                    require(actor.allows(active), 403, "forbidden")
            n, personal = db.execute(
                """SELECT count(*),coalesce(sum(tenant_id=? AND user_id=?),0)
                                    FROM reservation WHERE released_ms IS NULL""",
                scope[1:],
            ).fetchone()
            require(n < catalog.queue and personal < catalog.per_user, 429, "queue_full")
            reserved = db.execute("""SELECT coalesce(sum(json_extract(approved_spec_ref,'$.grant.reserved_bytes')),0)
                    FROM station_request JOIN dispatch_attempt USING(execution_id)
                    WHERE publication_state='pending' """).fetchone()[0]
            size = slots = 0
            if access:
                count = verify_inputs(access, req, target)
                size, slots = output_budget(req, count, target.mapping.get("output_budget"))
            required = 4 * 1024 * 1024 + reserved + size
            require(
                shutil.disk_usage(self.owner.root).free >= required
                and shutil.disk_usage(self.owner.directory).free >= 4 * 1024 * 1024,
                507,
                "insufficient_storage",
            )
            if session is not None:
                from ..session_lifecycle import _SESSION_DELETE_PENDING
                from .sessions import session_link
                require(session not in _SESSION_DELETE_PENDING, 409, "version_conflict")
                try:
                    _, link = session_link(actor, session)
                except StateLockBusy:
                    raise _BusyAtAdmission from None
            if access:
                worker = register_files(db, req, access, key, size=size, slots=slots)
                self.before("reserved", key)
            actor.check()
            require(authority(scope) == granted, 403, "forbidden")
            resource_access.verify(actor, "compute", target.info, decision)
            now = self.clock()
            limits.update(
                queue_deadline_ms=now + limits["queue_ms"],
                total_deadline_ms=now + limits["total_ms"],
                run_origin=target.info["run_origin"],
                policy=catalog.policy,
                network_ms=catalog.network_for(target),
            )
            spec = dict(
                request=req.model_dump(exclude_none=True),
                device=bool(actor.device),
                target=target.info,
                mapping=target.mapping,
                limits=limits,
                grant=worker,
            )
            if decision:
                spec["catalog"] = decision.reference
                site_metering.bind(db, decision, key)
            if getattr(actor, "workspace_device", ""):
                # A Web workspace always uses the server catalog, even inside
                # the app. Record the submission channel independently.
                spec["via_studio"] = True
            if isinstance(actor, Client):
                spec["client_id"] = actor.client_id
            if session is not None:
                spec["session"] = link
            db.execute(
                """INSERT INTO station_request VALUES(
                ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,1,?,'verifying')""",
                (
                    *scope,
                    req.request_id,
                    key,
                    req.digest_profile,
                    req.checksum(scope),
                    req.target_id,
                    req.target_version,
                    req.contract_digest,
                    encoded(spec),
                    granted,
                    "task-" + key,
                    1,
                    key,
                    digest([*scope, req.request_id, key, rid, req.checksum(scope)]),
                    now,
                ),
            )
            db.execute(
                """INSERT INTO dispatch_attempt(execution_id,attempt,run_id,execution_state,
               check_state,queue_state,next_ms,publication_state,updated_ms,review_cycle)
               VALUES (?,1,?,'queued','known','ready',?,?,?,?)""",
                (key, rid, now, "pending" if worker else "none", now, self.owner.state["cycle"]),
            )
            db.execute(
                "INSERT INTO reservation(execution_id,tenant_id,user_id) VALUES (?,?,?)", (key, *scope[1:])
            )
            event(db, find(db, key))
        self.before("accepted", key)
        return self.job(actor, key), 201, spec.get("session")

    def replay(self, actor, row, session):
        result = self.view(row, actor)
        link = None
        if session is not None:
            # Retry a lost index write only on an explicit POST to the original session.
            # index_receipt checks the workspace generation and inserts at most once.
            link = json.loads(row["approved_spec_ref"]).get("session")
            require(link and link["session_id"] == session, 409, "idempotency_conflict")
        return result, 200, link

    def can_read(self, row, scope, catalog):
        t = catalog.readers.get(row["target_id"])
        require(t and t.permits(scope, False) and row["authority_ref"] == authority(scope), 404, "not_found")

    def read(self, db, actor, key, request=False):
        scope = subject(actor)
        row = self._lookup(db, scope, key, Catalog(), actor, request=request)
        require(row, 404, "not_found")
        return row

    def check_publication(self, scope, actor, key, transfer, ref, epoch, *, catalog=None):
        """A personal-space ref does not confer continued access to a site result."""
        with self.store.open() as db:
            # Use the same reader ACL, client scope and protected proof as job reads.
            # A paused dispatcher can still serve a credited, immutable publication.
            row = self._lookup(db, scope, key, catalog or Catalog(), actor)
            require(row and row["protected"] and row["publication_state"] == "published"
                    and row["execution_state"] == "succeeded" and row["result_ref"], 404, "not_found")
            grant = json.loads(row["approved_spec_ref"])["grant"]
            result = json.loads(row["result_ref"])
            require(grant and grant["id"] == transfer["job"] and grant["scope"] == transfer["binding"]
                    and grant["authority"] == transfer["channel"] == epoch
                    and result.get("publication") == transfer["id"] and result.get("ref") == ref,
                    404, "not_found")

    def job(self, actor, key, request=False):
        with self.store.board_snapshot(actor, key, request=request) as db:
            row = dict(self.read(db, actor, key, request))
        # Do not hold a station read lock during cross-database file checks.
        result = self.view(row, actor)
        self.store.guard()
        actor.check()
        return result

    def binding_active(self, row, spec, catalog=None):
        target = (catalog or Catalog()).entries.get(row["target_id"])
        return bool(
            target
            and target.mapping == spec["mapping"]
            and target.info["contract_digest"] == row["contract_digest"]
        )

    def view(self, row, actor, catalog=None, *, summary=False, inspect_publication=None):
        spec = json.loads(row["approved_spec_ref"])
        result = {
            k: row[k]
            for k in (
                "instance_id",
                "request_id",
                "execution_id",
                "target_id",
                "target_version",
                "contract_digest",
                "request_digest",
                "attempt",
                "revision",
                "accepted_ms",
                "execution_state",
                "updated_ms",
                "check_state",
                "publication_state",
                "handoff_state",
                "reason_code",
                "stop_origin",
                "started_ms",
                "run_deadline_ms",
            )
        }
        result.update(
            acceptance="accepted",
            # Keep the owning workspace separate from the UI that submitted it.
            # A device can submit inside a server session without a local copy.
            source="integration" if spec.get("client_id") else "desktop" if spec["device"] and not spec.get("session") else "site",
            submitted_via="integration" if spec.get("client_id") else "desktop" if spec["device"] or spec.get("via_studio") else "web",
            accepted_at=datetime.fromtimestamp(row["accepted_ms"] / 1000, timezone.utc).isoformat(),
            target_label=spec["target"]["label"],
            target_server=spec["target"].get("server", row["target_id"]),
            target_tool=spec["target"]["tool"],
            time_limits=spec["limits"],
            allowed_actions=[],
            origin_ref=spec["request"]["origin_ref"],
            file_required=bool(spec["grant"]),
        )
        if (
            row["execution_state"] not in TERMINAL
            and not row["stop_origin"]
            and not self.paused
            and "cancel" in spec["target"]["actions"]
            and (not isinstance(actor, Client) or "cancel" in actor.permissions)
        ):
            result["allowed_actions"] = ["cancel"]
        if (self.paused or row["review_cycle"] != self.owner.state["cycle"]) and row[
            "execution_state"
        ] not in TERMINAL:
            result.update(
                handoff_state="unknown",
                check_state="unknown",
                reason_code="recovery_required",
                allowed_actions=[],
            )
        if row["execution_state"] not in TERMINAL and not self.binding_active(row, spec, catalog):
            result.update(
                handoff_state="unknown",
                check_state="unknown",
                reason_code="contract_changed",
                allowed_actions=[],
            )
        if row["queue_state"] == "dead":
            result.update(handoff_state="unknown", check_state="unknown", allowed_actions=[])
        if summary and row["publication_state"] == "published" and row["result_ref"]:
            # Use the sealed publication facts only. Never open a manifest or an output during polling.
            raw = json.loads(row["result_ref"])
            if spec["request"]["output_contract"] == "artifact-bundle-v1":
                result["delivery"] = {"count": raw["count"], "version": raw["ref"]["version"]}
        if row["result_ref"] and not summary:
            try:
                value = json.loads(row["result_ref"])
                if spec["request"]["output_contract"] == "artifact-bundle-v1":
                    # Reconstruct trusted facts on every read. Stale, forged or
                    # extra fields in a saved result never reach the caller.
                    require(row["publication_state"] == "published" and row["execution_state"] == "succeeded", 409)
                    if inspect_publication is None:
                        receipt = site_files.inspect_output(actor, spec["grant"], value["publication"])
                    else:
                        receipt = inspect_publication(spec["grant"], value["publication"])
                    registered = registered_output(receipt)
                    require(digest(registered) == digest(value), 409)
                    result.update(result_available=True, artifact=registered)
                    # This narrow receipt is recomputed from the trusted publication
                    # on a fresh device read. Never accept an MCP-supplied flag.
                    if (result["source"] == "desktop" and not self.paused
                            and reviewed_result(self.owner, row)
                            and row["handoff_state"] == "finished" and row["check_state"] == "known"
                            and row["queue_state"] == "done" and row["remote_id"]
                            and not row["reason_code"] and self.binding_active(row, spec, catalog)):
                        result["continuation_ready"] = True
                else:
                    result["result"] = checked_json_result(row, spec, value, actor)
            except (Rejected, HTTPException, OSError, sqlite3.Error, ValueError, KeyError, TypeError, RecursionError):
                result["result_available"] = False
        return result

    def can_dismiss(self, row):
        return bool(self.enabled and self.gateway and not self.paused
                    and row["execution_state"] in TERMINAL and row["queue_state"] == "done"
                    and row["check_state"] == "known" and row["handoff_state"] == "finished"
                    and row["publication_state"] != "pending")

    def jobs(self, actor, *, q="", after=0, limit=30, board=None, overview=False, summary=False):
        scope = subject(actor)
        require(not isinstance(actor, Client), 403, "forbidden")
        registry = Catalog()
        allowed = [key for key, t in registry.readers.items() if t.permits(scope, False)]
        if not allowed:
            return dict(jobs=[], next=None)
        marks = ",".join("?" for _ in allowed)
        # Apply the board scope before pagination. Only the existing Web
        # session route may request these links, never a public API parameter.
        filters, params = [], []
        if board is not None or overview:
            filters.append("NOT EXISTS (SELECT 1 FROM station_board_dismissal b WHERE b.execution_id=r.execution_id)")
        focused = False
        if board is not None:
            workspace, sessions = board
            focused = bool(q and workspace and len(sessions) == 1 and not summary)
            base = "json_extract(r.approved_spec_ref,'$.session."
            filters.append(base + "session_id') IS NOT NULL")
            if workspace:
                filters.append(base + "workspace_id')=?")
                params.append(workspace)
            if sessions:
                filters.append(base + "session_id') IN (" + ",".join("?" for _ in sessions) + ")")
                params.extend(sessions)
        extra = "".join(" AND " + clause for clause in filters)
        query = (
            JOIN
            + f"""WHERE r.instance_id=? AND r.tenant_id=? AND r.user_id=? AND r.authority_ref=?
                AND r.protected=1 AND r.target_id IN ({marks}) AND (?=0 OR r.rowid<?)
                AND (instr(r.request_id,?) OR instr(r.execution_id,?) OR instr(r.target_id,?)
                  OR instr(json_extract(r.approved_spec_ref,'$.target.label'),?))
                {extra} ORDER BY r.rowid DESC LIMIT ?"""
        )
        with self.store.board_snapshot(actor) as db:
            rows = db.execute(
                query, (*scope, authority(scope), *allowed, after, after, q, q, q, q, *params, limit + 1)
            ).fetchall()
            page = rows[:limit]
            # Opening a specific task from All Tasks already knows its original
            # workspace and session. Read only that completed job's recent
            # events in the same verified snapshot. No extra reads on list,
            # activity, partial search or external API requests.
            selected_events = None
            for item in page:
                self.store.verify(db, item["execution_id"])
                if (focused and q == item["execution_id"] and item["execution_state"] == "succeeded"
                        and item["check_state"] == "known" and item["publication_state"] != "pending"):
                    selected_events = self.event_page(db, item, max(0, item["revision"] - 100))
            cursor = (
                db.execute(
                    "SELECT rowid FROM station_request WHERE execution_id=?", (page[-1]["execution_id"],)
                ).fetchone()[0]
                if len(rows) > limit
                else None
            )
        # Keep the sealed rows and cursor from one snapshot. Result validation
        # can visit other databases and must not hold up a dispatcher commit.
        jobs = []
        with site_files.publication_page(actor) as inspect:
            for item in page:
                job = self.view(dict(item), actor, registry, summary=summary,
                                inspect_publication=inspect if len(page) > 1 else None)
                if board is not None or overview:
                    job["session"] = json.loads(item["approved_spec_ref"]).get("session")
                    job["board_delete"] = self.can_dismiss(item)
                    if selected_events is not None and q == item["execution_id"]:
                        from .sessions import _timeline
                        job["timeline"] = _timeline(selected_events)
                jobs.append(job)
        self.store.guard()
        actor.check()
        return dict(jobs=jobs, next=cursor)

    @staticmethod
    def event_page(db, row, cursor):
        """Project events from the same authorized read transaction as the job."""
        key, revision = row["execution_id"], row["revision"]
        require(cursor <= revision, 409, "cursor_invalid")
        records = [
            json.loads(r[0])
            for r in db.execute(
                """SELECT event FROM station_event WHERE
          execution_id=? AND revision>? ORDER BY revision LIMIT 100""",
                (key, cursor),
            )
        ]
        require(
            [r["revision"] for r in records]
            == list(range(cursor + 1, min(cursor + 100, revision) + 1)),
            409,
            "cursor_invalid",
        )
        return records

    def events(self, actor, key, cursor):
        with self.store.board_snapshot(actor, key) as db:
            row = self.read(db, actor, key)
            records = self.event_page(db, row, cursor)
        actor.check()
        return dict(events=records, event_cursor=cursor + len(records))

    async def request_action(self, actor, key, action: Action):
        async with self.action_lock:
            return await station_io(self.action, actor, key, action.operation_id, action)

    def action(self, actor, key, op, action: Action | None = None):
        with self.store.board_snapshot(actor, key) as db:
            row = self.read(db, actor, key)
            prior = db.execute(
                "SELECT * FROM station_action WHERE execution_id=? AND operation_id=?", (key, op)
            ).fetchone()
            if prior:
                require(not action or prior["digest"] == action.checksum(key), 409, "idempotency_conflict")
                return dict(
                    operation_id=op,
                    attempt=1,
                    execution_id=key,
                    decision=prior["state"],
                    stop_origin=prior["origin"],
                    revision=prior["revision"],
                )
            require(action, 404, "not_found")
        self.writable()
        require(not isinstance(actor, Client) or "cancel" in actor.permissions, 403, "forbidden")
        spec = json.loads(row["approved_spec_ref"])
        require(self.binding_active(row, spec), 409, "contract_changed")
        require(action.action in spec["target"]["actions"], 422, "unsupported_capability")
        now = self.clock()
        with self.store.change(key) as db:
            row = find(db, key)
            actor.check()
            require(
                row["attempt"] == action.attempt
                and row["revision"] == action.expected_revision
                and row["execution_state"] not in TERMINAL
                and not row["stop_origin"]
                and row["queue_state"] != "dead",
                409,
                "version_conflict",
            )
            require(row["review_cycle"] == self.owner.state["cycle"], 409, "recovery_required")
            local = row["downstream_ref"] is None
            cancel_record(db, row, action, "user", now, done=local)
            if local:
                updated = change_state(
                    db,
                    row,
                    now,
                    stop_origin="user",
                    execution_state="cancelled",
                    fence=row["fence"] + 1,
                    check_state="known",
                    reason_code=None,
                    publication_state="none",
                    handoff_state="finished",
                    **close_queue(),
                )
                self.unpin(db, updated)
                release(db, updated, now)
                if site_metering.enabled():
                    site_metering.compute_finish(db, updated, None, pending=False, output=None)
            else:
                change_state(
                    db,
                    row,
                    now,
                    stop_origin="user",
                    handoff_state="unknown",
                    reason_code="cancel_pending",
                    next_ms=now,
                )
        return self.action(actor, key, op)

    def unpin(self, db, row):
        grant = json.loads(row["approved_spec_ref"])["grant"]
        if grant:
            access = file_access(ownership(row), expected=grant)
            from tcode_artifacts.space import Problem

            try:
                access.release_job(db, grant["id"])
            except Problem as exc:
                raise Rejected(exc.status, "file_unavailable") from None
