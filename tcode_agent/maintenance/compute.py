"""Offline inventory and local review of individual managed jobs. No HTTP administration."""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sqlite3
from pathlib import Path
from types import SimpleNamespace

from fastapi import HTTPException

from ..protocol.compute import Submission
from ..server.compute.catalog import Catalog, Rejected, require
from ..server.compute.dispatch import Dispatcher
from ..server.compute.station import (
    authority,
    change_state,
    file_access,
    invoke,
    ownership,
    verify_grant,
)
from ..server.compute.storage import (
    GATEWAY,
    JOIN,
    STATION,
    TERMINAL,
    audit,
    find,
    receipts,
)
from . import runtime
from .paths import Blocked, digest, require_root
from .snapshot import immutable, verified


def inventory(root, control, counts, issues):
    """Run on a sealed copy only. Missing, stale or unpaired jobs cannot pass the freeze."""
    try:
        expected = control.scope.get("site_compute")
        if not expected or expected != control.state["instance_id"]:
            raise Blocked("compute_instance_missing")
        actions = control.actions()
        with immutable(root / STATION) as db, immutable(root / GATEWAY) as gateway:
            counts["accepted_jobs"] = audit(db, "station", receipts(actions, "station"), pending=True)
            counts["gateway_jobs"] = audit(gateway, "gateway", receipts(actions, "gateway"), pending=True)
            counts["held_jobs"] = db.execute(
                "SELECT count(*) FROM reservation WHERE released_ms IS NULL"
            ).fetchone()[0]
            counts["job_usage"] = db.execute("SELECT count(*) FROM station_usage").fetchone()[0]
            linked = set()
            for r in db.execute(JOIN):
                if r["instance_id"] != expected:
                    raise Blocked("compute_instance_mismatch")
                spec = json.loads(r["approved_spec_ref"])
                if r["downstream_ref"]:
                    ref = json.loads(r["downstream_ref"])
                    raw = gateway.execute("SELECT data FROM jobs WHERE id=?", (ref["job_id"],)).fetchone()
                    if raw:
                        if json.loads(raw[0])["mapping"] != ref or ref["execution_id"] != r["execution_id"]:
                            raise Blocked("compute_mapping_mismatch")
                        linked.add(ref["job_id"])
                    else:
                        # Preserve an independently recorded handoff gap. Never invent an acceptance.
                        counts["handoff_gaps"] += 1
                grant = spec["grant"]
                if grant:
                    _grant(root, r, spec)
            if len(linked) != counts["gateway_jobs"]:
                raise Blocked("compute_mapping_missing")
    except (OSError, ValueError, KeyError, sqlite3.Error, Rejected, Blocked, TypeError):
        issues.add("compute_receipts_unverified")


def _grant(root, row, spec):
    from ..artifact_sdk import sdk

    sdk()
    from tcode_artifacts.space import fingerprint

    owner = fingerprint(*ownership(row))
    path = root / ".tcode/site-files/owners" / owner / "artifacts.sqlite3"
    with immutable(path) as files:
        verify_grant(files, row, spec)


def approve(service, execution, revision, reviewer, *, absence=None, settle=False):
    """T8 under one exclusive owner. Closing a handoff never creates a sendable row."""
    control = service.owner
    require(getattr(control, "compute_review", False) and reviewer.strip(), 403, "offline_review_required")
    service.writable()
    with service.store.open() as db:
        row = find(db, execution)
        require(row, 404, "not_found")
        service.store.verify(db, execution)
    spec = json.loads(row["approved_spec_ref"])
    ref = service.gateway.reference(row, spec)
    require(not row["downstream_ref"] or json.loads(row["downstream_ref"]) == ref, 409, "receipt_mismatch")
    job = service.gateway.lookup_submission(ref)
    if not row["downstream_ref"]:
        require(not job, 409, "receipt_mismatch")
    stamp = digest([control.state["cycle"], execution, revision, reviewer, absence, settle])
    if any(
        a["scope_id"] == "compute-review" and a["action_id"] == stamp and a["phase"] == "confirmed"
        for a in control.actions()
    ):
        return "lookup_only"
    require(row["revision"] == revision, 409, "version_conflict")
    now = service.clock()
    pending = row["execution_state"] not in TERMINAL or row["publication_state"] == "pending"
    if not pending:
        return "lookup_only"
    service.check(
        row,
        spec,
        before_send=not absence
        and (
            not row["downstream_ref"]
            or bool(job and job["send_phase"] == "prepared" and not row["stop_origin"])
        ),
    )
    if absence:
        require(
            row["downstream_ref"] and not settle and re.fullmatch(r"sha256:[0-9a-f]{64}", absence),
            409,
            "unconfirmed_absence",
        )
        if job is None:
            job = service.gateway.confirm_absent(ref, now, absence, row["stop_origin"])
            service.before("gap_closed", execution)
        require(job.get("evidence") == absence and job["send_phase"] == "not_sent", 409, "already_received")
    elif row["downstream_ref"]:
        require(job, 409, "handoff_unknown")
    if settle:
        # A full site can reclaim a slot only from an independently protected terminal receipt.
        require(job and job["status"] in TERMINAL, 409, "outcome_unknown")
    if not settle:
        require(control.scope["profile"] == "full", 409, "probe_required")
    if spec["grant"] and row["execution_state"] not in ("cancelled", "failed"):
        access = file_access(ownership(row), expected=spec["grant"])
        require(
            invoke(access, "job", id=spec["grant"]["id"])["state"] != "revoked", 403, "authorization_changed"
        )
    with service.store.change(execution) as db:
        fresh = find(db, execution)
        require(fresh["revision"] == revision and fresh["fence"] == row["fence"], 409, "version_conflict")
        uncertain = row["check_state"] == "unknown"
        new_state = "reconcile" if uncertain else "tracking" if row["downstream_ref"] else "ready"
        change_state(
            db,
            fresh,
            now,
            review_cycle=control.state["cycle"],
            queue_state=new_state,
            retries=0,
            handoff_state="unknown" if uncertain or row["stop_origin"] else "verifying",
            holder=None,
            lease_until_ms=None,
            next_ms=now,
            fence=row["fence"] + 1,
        )
    if settle:
        lease = service.claim(only=execution)
        require(lease, 409, "outcome_unknown")
        service.settle(lease, job, spec)
    control.change(action=("compute-review", stamp, "decision", "confirmed", digest(ref)))
    return "confirmed"


class ProbeOwner:
    """Offline T7 uses a designated existing test member. It never mints a browser session."""

    device = None

    def __init__(self, instance, tenant, user):
        self.scope = (instance, tenant, user)
        self.version = authority(self.scope)
        self.user = SimpleNamespace(tenant_id=tenant, user_id=user)

    def check(self):
        require(authority(self.scope) == self.version, 403, "authorization_changed")
        return self.user


async def probe(service, snapshot, tenant, user, target, reviewer):
    """One fixed synthetic sum under the real queue, after the retained chat recovery."""
    owner = service.owner
    require(
        getattr(owner, "compute_review", False)
        and reviewer.strip()
        and snapshot
        and snapshot == owner.state["snapshot_ref"],
        403,
        "offline_review_required",
    )
    recovery = owner.scope.get("recovery")
    require(recovery and recovery["boundary"] == owner.state["boundary_ref"], 409, "probe_required")
    _, manifest = verified(owner, snapshot)
    require(
        not manifest["inventory"]["issues"]
        and manifest["cycle"] == owner.state["cycle"]
        and digest(manifest) == owner.state["boundary_ref"],
        409,
        "recovery_required",
    )
    actor = ProbeOwner(service.instance, tenant, user)
    key = "probe-" + snapshot
    declaration = Catalog().get(target, actor.scope, False)
    info = declaration.info
    require(
        info["output"]["contract"] == "json" and not declaration.files and info["tool"] == "sum_numbers",
        422,
        "unsupported_capability",
    )
    req = Submission(
        request_id=key,
        digest_profile="jcs-v1",
        target_id=target,
        target_version=info["target_version"],
        contract_digest=info["contract_digest"],
        output_contract="json",
        parameters={"numbers": [2, 3]},
        origin_ref="recovery",
        inputs=[],
    )
    plan = dict(
        snapshot=snapshot,
        checksum=req.checksum(actor.scope),
        authority=actor.version,
        reviewer=digest(reviewer),
    )
    previous = owner.scope.get("compute_probe")
    if previous and previous["snapshot"] == snapshot:
        require(previous == plan, 409, "probe_conflict")
    else:
        require(owner.scope["profile"] == "chat", 409, "already_open")
        owner.change(scope={"compute_probe": plan})
    row, _ = await service.submit(actor, req)
    execution = row["execution_id"]
    for _ in range(80):
        row = service.job(actor, execution)
        if row["execution_state"] in TERMINAL:
            break
        lease = service.claim(only=execution)
        if lease:
            # Re-entering after an interruption can follow an intent, never send it again.
            await service.work(lease)
        else:
            await asyncio.sleep(0.15)
        if row["check_state"] == "unknown" and row["reason_code"] == "handoff_unknown":
            break
    require(row["execution_state"] == "succeeded" and row.get("result") == {"sum": 5}, 409, "probe_unconfirmed")
    with service.store.open() as db:
        require(
            db.execute(
                """SELECT 1 FROM station_usage JOIN reservation USING(execution_id)
                    WHERE execution_id=? AND executions=1 AND released_ms IS NOT NULL""",
                (execution,),
            ).fetchone(),
            409,
            "probe_unconfirmed",
        )
    actor.check()
    if owner.scope["profile"] == "chat":
        owner.change(
            action=("compute-probe", key, "decision", "confirmed", digest([plan, execution])),
            scope={"profile": "full"},
        )
    return {"execution_id": execution, "request_id": key, "decision": "confirmed"}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("command", choices=["probe", "release", "not-sent", "settle"])
    parser.add_argument("--entry", choices=["web", "script", "direct"], default="web")
    parser.add_argument("--workdir", required=True, type=Path)
    parser.add_argument("--reviewer", required=True)
    for name in ("snapshot", "tenant", "user", "target", "execution", "evidence"):
        parser.add_argument("--" + name)
    parser.add_argument("--revision", type=int)
    args = parser.parse_args(argv)
    if args.command == "probe":
        if not all([args.snapshot, args.tenant, args.user, args.target]) or any(
            [args.execution, args.evidence, args.revision]
        ):
            parser.error("probe requires snapshot, tenant, user and target")
    elif (
        not args.execution
        or not args.revision
        or bool(args.evidence) != (args.command == "not-sent")
        or any([args.snapshot, args.tenant, args.user, args.target])
    ):
        parser.error("specify execution and revision, and evidence only for not-sent")
    try:
        from .__main__ import _configure

        root = require_root(args.workdir)
        require((root / STATION).is_file() and (root / GATEWAY).is_file(), 503, "recovery_required")
        _configure(args.entry, root)
        # Same exclusive startup lease. Do not start ASGI, listeners, watchers or any other queue.
        with runtime.running(root) as owner:
            try:
                require(owner.scope.get("site_compute") and not owner.scope.get("desktop"), 403, "forbidden")
                owner.compute_review = True
                service = Dispatcher(owner)
                if args.command == "probe":
                    result = asyncio.run(
                        probe(service, args.snapshot, args.tenant, args.user, args.target, args.reviewer)
                    )
                else:
                    result = {
                        "decision": approve(
                            service,
                            args.execution,
                            args.revision,
                            args.reviewer,
                            absence=args.evidence,
                            settle=args.command == "settle",
                        )
                    }
                print(json.dumps(result))
                return 0
            except (Blocked, OSError, sqlite3.Error, ValueError, TypeError, Rejected, HTTPException) as exc:
                print(
                    json.dumps({"reason_code": exc.code if isinstance(exc, Rejected) else "recovery_required"})
                )
                return 2
    except (Blocked, OSError, sqlite3.Error, ValueError, Rejected):
        print(json.dumps({"reason_code": "recovery_required"}))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
