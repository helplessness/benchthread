"""Only a registered service may refresh a single already-dispatched job."""

from __future__ import annotations

import hmac
import json
import re
import time
from functools import lru_cache

from fastapi import HTTPException

from ...maintenance.runtime import current
from ...protocol.inference import decode
from ..site_identity import require
from .catalog import Rejected
from .station import file_access, invoke, ownership
from .storage import Confirming, find, station_io


def _active(execution, *, lookup=False):
    service = getattr(current(), "compute", None)
    require(service and service.enabled and not service.paused, 503)
    with service.store.open() as db:
        row = find(db, execution)
        require(row and row["downstream_ref"], 403)
        service.store.verify(db, execution)
    require(row["review_cycle"] == service.owner.state["cycle"], 503)
    spec = json.loads(row["approved_spec_ref"])
    target = service.check(row, spec, read_publication=lookup)
    require(
        spec["grant"]
        and row["publication_state"] in ("pending", "published")
        and row["execution_state"] not in ("failed", "cancelled"),
        403,
    )
    ref = service.gateway.reference(row, spec)
    require(ref == json.loads(row["downstream_ref"]), 403)
    job = service.gateway.lookup_submission(ref)
    require(
        job and job["send_phase"] in ("intent", "ack") and job["status"] not in ("failed", "cancelled"), 403
    )
    # A cancellation request is not evidence of termination. Suspend file
    # access until the original gateway observes a definitive outcome.
    require(not row["stop_origin"] or job["status"] == "succeeded", 503)
    return row, spec["grant"], target.credential(), job


class _GrantPending(Exception):
    """Raised exclusively by the pre-operation worker credential check."""

    def __init__(self, ready):
        super().__init__()
        self.ready = ready


def _after_confirmation(read, *args, **kwargs):
    deadline = time.monotonic() + 1.0
    # A different checkpoint may start while we wait for the first one.
    # Bound both the elapsed wait and the number of fresh snapshots.
    for attempt in range(4):
        try:
            return read(*args, **kwargs)
        except _GrantPending as pending:
            remaining = deadline - time.monotonic()
            if attempt == 3 or remaining <= 0 or not pending.ready.wait(remaining):
                break
    raise HTTPException(503, "receipt_pending")


@lru_cache(maxsize=1)
def worker_access(base):
    # Load the SDK lazily. Access checks the worker before _run or any
    # segment I/O. Unwind that file transaction before waiting, then check
    # the credential, grant and owner again in a fresh transaction.
    class WorkerAccess(base):
        def invoke(self, *args, **kwargs):
            return _after_confirmation(super().invoke, *args, **kwargs)

    return WorkerAccess


def _read_grant(execution, *, lookup=False):
    # A station or gateway proof can be between commit and confirmation.
    # Only re-read the proof and the current authority. Never replay a
    # segment, a rotation or a failed permission check.
    for delay in (0, 0.005, 0.015, 0.035):
        if delay:
            time.sleep(delay)
        try:
            return _active(execution, lookup=lookup)
        except Confirming as exc:
            raise _GrantPending(exc.ready) from None
        except Rejected as exc:
            if exc.status != 503 or exc.code != "recovery_required":
                raise HTTPException(503 if exc.status == 503 else 403) from None
    raise HTTPException(503, "receipt_pending")


def _confirmed(execution, *, lookup=False):
    return _after_confirmation(_read_grant, execution, lookup=lookup)


def guard(scope, execution, job):
    # Earlier SDK jobs and personal-token deployments have no registered site receipt.
    if not re.fullmatch("exec-[0-9a-f]{32}", execution):
        return
    row, grant, _, _ = _read_grant(execution)
    require(grant["id"] == job and ownership(row) == scope, 403)


async def renew(request, signature):
    raw = await request.body()
    require(len(raw) <= 512, 403)
    return await station_io(_renew, raw, signature)


def _renew(raw, signature):
    from ...artifact_sdk import sdk

    sdk()
    from tcode_artifacts.station import proof
    from tcode_artifacts.space import fingerprint
    from .gateway import payload

    try:
        params = decode(raw)
        lookup = isinstance(params, dict) and params.get("lookup") is True
        keys = {"execution", "gateway", "stamp"} | ({"lookup"} if lookup else set())
        require(isinstance(params, dict) and set(params) == keys, 403)
        key = params["execution"]
        require(
            re.fullmatch(r"exec-[0-9a-f]{32}", key)
            and type(params["stamp"]) is int
            and abs(int(time.time()) - params["stamp"]) <= 30,
            403,
        )
        row, grant, credential, job = _confirmed(key, lookup=lookup)
        require(
            abs(int(time.time()) - params["stamp"]) <= 30
            and credential
            and job["job_id"] == params["gateway"]
            and hmac.compare_digest(signature, proof(credential, **params)),
            403,
        )
        spec = json.loads(row["approved_spec_ref"])
        command = payload(row, spec)
        # Pin the assignment to this exact dispatch, without returning the
        # actor's identity, submitter credentials or additional file rights.
        assignment = dict(scope=grant["scope"], service=grant["service"],
                          request=fingerprint(command["target_tool"], command["arguments"]),
                          # A multi-tool server has a separate catalogue id per tool.
                          # The issuer pins the server. The request hash above pins the method.
                          target=spec["target"].get("server", row["target_id"]), version=row["target_version"],
                          attempt=row["attempt"], gateway=job["job_id"],
                          total_deadline_ms=spec["limits"]["total_deadline_ms"],
                          run_deadline_ms=job["run_deadline_ms"],
                          run_ms=spec["limits"]["run_ms"], run_origin=spec["limits"]["run_origin"],
                          budget=grant["reserved_bytes"], members=max(0, grant["objects"] - 1))
        schema = spec["target"]["input_schema"]
        if schema.get("x-tcode-dispatch") == "revision-v1":
            assignment["method_revision"] = schema["x-execution-revision"]
        access = file_access(ownership(row), expected=grant)
        state = invoke(access, "job", id=grant["id"])
        if state["state"] == "published":
            require(state["transfer"]["state"] == "sealed", 403)
            return dict(execution=key, assignment=assignment, state="published", ref=state["transfer"]["ref"])
        require(not lookup and row["publication_state"] == "pending", 403)
        return dict(execution=key, assignment=assignment, **invoke(access, "rotate", id=grant["id"]))
    except (Rejected, ValueError, TypeError, HTTPException) as exc:
        if getattr(exc, "status_code", None) == 503 or getattr(exc, "status", None) == 503:
            raise HTTPException(503) from None
        raise HTTPException(403) from None
