"""Site HTTP facade. All GETs project stored facts; only the lifespan owns the dispatcher."""

import asyncio
import logging
import os
import re
import sqlite3
from importlib.util import find_spec
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from ...maintenance.paths import Blocked
from ...maintenance.runtime import current
from ...protocol.compute import ROOT, Action, Submission, accepts
from ...protocol.inference import SHA, decode
from .. import site_identity
from .catalog import CONFIG, Catalog, FieldError, Rejected, require
from .dispatch import Dispatcher
from .mcp_config import registry

router = APIRouter()
log = logging.getLogger(__name__)


def start(stack):
    control = current()
    if not (os.getenv(CONFIG) or registry()) or control.scope["profile"] != "full":
        return
    try:
        Catalog()
        available = find_spec("fastmcp") is not None
        if available:
            # Cold imports can exceed the read-only discovery deadline. An
            # admitted station should be ready before its very first submit.
            from ..job_protocol import _client_dependencies

            try:
                _client_dependencies()
            except (ImportError, OSError) as error:
                log.error("Site compute client unavailable: %s", type(error).__name__)
                available = False
        if not available and not control.scope.get("site_compute"):
            log.error("Site compute disabled: FastMCP client unavailable")
            return
        dispatcher = Dispatcher(control)
        if not available:
            dispatcher.paused = True
    except (ImportError, OSError, ValueError, sqlite3.Error, Blocked, Rejected) as err:
        log.error("Site compute disabled: %s", type(err).__name__)
        return
    control.compute = dispatcher
    tasks = [asyncio.create_task(dispatcher.run(), name="site-compute")]
    from .. import resource_access, site_metering
    if available and resource_access.managed_compute() and site_metering.enabled():
        from .capacity import publish
        tasks.append(asyncio.create_task(publish(dispatcher), name="site-capacity"))

    async def stop():
        dispatcher.enabled = False
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        control.compute = None

    stack.push_async_callback(stop)


async def perform(service, actor, request, route):
    query = dict(request.query_params)
    require(len(query) == len(request.query_params.multi_items()))
    parts = route.split("/")
    if request.method == "POST":
        require(
            not query and request.headers.get("content-type", "").split(";")[0].strip() == "application/json"
        )
        raw = await request.body()
        require(len(raw) <= 256 * 1024, 413, "too_large")
        data = decode(raw)
        if route == "jobs":
            # The station checks the reference separately. Preserve the strict Job Protocol
            # submission and its canonical checksum for existing clients and receipts.
            refs = request.headers.getlist("x-tcode-catalog-ref")
            require(not refs or (len(refs) == 1 and re.fullmatch(SHA, refs[0])))
            links = request.headers.getlist("x-tcode-session")
            require(len(links) <= 1 and not (links and actor.device))
            return await service.submit(
                actor, Submission.model_validate(data), session=links[0] if links else None,
                catalog_ref=refs[0] if refs else None, window=getattr(request.state, "resource_window", None)
            )
        action = Action.model_validate(data)
        return await service.request_action(actor, parts[1], action), 200
    return await asyncio.to_thread(_read, service, actor, route, parts, query)


def _read(service, actor, route, parts, query):
    # Include single receipts and authorization probes. These can read a
    # publication, the registry and the authentication DB as well as the job.
    if route == "jobs":
        after = int(query.pop("after", "0"))
        limit = int(query.pop("limit", "30"))
        q = query.pop("q", "")
        require(not query and 0 <= after < 2**53 and 0 < limit <= 100 and len(q) <= 128)
        return service.jobs(actor, q=q, after=after, limit=limit), 200
    if parts[0] == "jobs" and parts[2:] == ["events"]:
        cursor = int(query.pop("after", "0"))
        require(cursor >= 0 and not query)
        return service.events(actor, parts[1], cursor), 200
    require(not query)
    if parts[0] == "targets":
        return service.targets(actor, parts[1] if len(parts) > 1 else None), 200
    key = parts[1]
    if parts[0] == "requests":
        return service.job(actor, key, request=True), 200
    if parts[2:] == ["artifacts"]:
        row = service.job(actor, key)
        require(row.get("result_available"), 404, "not_found")
        return row["artifact"], 200
    if len(parts) == 4:
        return service.action(actor, key, parts[3]), 200
    require(len(parts) == 2, 404, "not_found")
    return service.job(actor, key), 200


# Never project internal diagnostics, addresses or a different user's identifiers.
PUBLIC_ERRORS = {
    202: ("protection_pending", "lookup"),
    400: ("invalid_request", "correct"),
    401: ("authentication_required", "reauth"),
    403: ("access_denied", "stop"),
    404: ("resource_unavailable", "stop"),
    409: ("version_conflict", "refresh"),
    413: ("size_limit", "correct"),
    415: ("unsupported_content", "correct"),
    422: ("invalid_contract", "correct"),
    429: ("capacity_exceeded", "wait"),
    500: ("internal_error", "reconcile"),
    503: ("temporarily_unavailable", "wait"),
}


def failure(status, reason=None, *, request_id=None, argument_error=None):
    if status == 507:
        status = 429
    if status not in PUBLIC_ERRORS:
        status = 500
    code, action = PUBLIC_ERRORS[status]
    if status == 409:
        if reason in ("idempotency_conflict", "resource_in_use", "lease_lost"):
            code, action = reason, "reconcile"
        elif reason in ("contract_changed", "admission_paused"):
            code = reason
        elif reason == "cursor_invalid":
            code = "cursor_stale"
    elif status == 422 and reason in ("unsupported_capability", "integrity_mismatch"):
        code, action = reason, "stop"
    elif status == 503 and reason == "recovery_required":
        code = "maintenance_restricted"
    body = dict(reason_code=code, next_action=action, retryable=False, trace_id=uuid4().hex)
    if argument_error is not None:
        body["argument_error"] = argument_error
    if status == 503 and reason in {"target_unavailable", "session_busy"} and request_id:
        body.update(acceptance="rejected", request_id=request_id)
    if status == 202:
        body.update(acceptance="pending", handoff_state="unknown", request_id=request_id)
    return JSONResponse(body, status_code=status, headers={"Cache-Control": "no-store"})


@router.api_route(ROOT + "/{route:path}", methods=["GET", "POST"], include_in_schema=False)
async def api(request: Request, route: str):
    try:
        require((os.getenv(CONFIG) or registry()) and accepts(request.url.path, request.method), 404, "not_found")
        service = getattr(current(), "compute", None)
        require(service and service.enabled, 503, "site_unavailable")
        actor = site_identity.actor(request, web=False)
        data, status = await perform(service, actor, request, route)
        return JSONResponse(data, status_code=status)
    except Rejected as e:
        return failure(e.status, e.code, request_id=getattr(e, "request_id", None),
                       argument_error=e.public() if isinstance(e, FieldError) else None)
    except HTTPException as exc:
        return failure(exc.status_code)
    except (ValueError, TypeError, RecursionError, OverflowError):
        status, code = 400, "invalid_request"
    except (OSError, sqlite3.Error, Blocked, ImportError):
        status, code = 503, "site_unavailable"
    return failure(status, code)
