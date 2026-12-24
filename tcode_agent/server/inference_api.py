"""Device-only inference. A receipt never owns a chat, a tool or a file."""
from __future__ import annotations

import asyncio
import json
import re
import uuid
from contextlib import aclosing, suppress

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.routing import APIRoute
from starlette.responses import JSONResponse, StreamingResponse

from ..maintenance import runtime
from ..protocol.inference import (Completion, ID, LIMIT, Permit, ROOT, RequestBody,
                                  canonical, decode, digest)
from ..providers.base import ChatResponse
from ..providers.openai import OpenAIProvider
from ..providers.opencode_go import opencode_go_headers
from . import auth, inference_catalog, site_identity as identity
from .server_discovery import site
from .site_identity import actor, fingerprint, now, require, transaction

# The same envelope is returned by the pre-body gate and by the routes.
# Never forward an exception, request, account name or provider URL.
_FAILURES = {
    400: ("invalid_request", "correct"), 401: ("credential_expired", "reauth"),
    403: ("authorization_revoked", "stop"), 404: ("resource_unavailable", "stop"),
    409: ("context_stale", "refresh"), 413: ("size_limit", "correct"),
    415: ("unsupported_content", "correct"), 422: ("unsupported_capability", "stop"),
    429: ("rate_limited", "wait"), 503: ("temporarily_unavailable", "wait"),
}


def failure(status, detail):
    code, action = _FAILURES.get(status, ("internal_error", "reconcile"))
    if status == 409 and detail == "idempotency_conflict":
        code, action = detail, "reconcile"
    return JSONResponse({"reason_code": code, "next_action": action, "retryable": False},
                        status_code=status, headers={"Cache-Control": "no-store"})


class InferenceRoute(APIRoute):
    def get_route_handler(self):
        run = super().get_route_handler()

        async def handle(request):
            try:
                return await run(request)
            except HTTPException as exc:
                return failure(exc.status_code, exc.detail)

        return handle


router = APIRouter(prefix=ROOT, route_class=InferenceRoute)
KEY = "tenant=? AND user=? AND id=?"
TICKET = "x-tcode-inference"


def _device(request):
    value = actor(request, web=False)
    require(value.device and value.user.tenant_id)
    return value


def _run():
    # Never persist a process capability or treat a previous owner's in-flight
    # receipt as permission to run again after a restart.
    owner = runtime.current()
    require(owner and owner.lease and owner.state["admission"] == "normal", 503)
    if not hasattr(owner, "inference_epoch"):
        owner.inference_epoch = uuid.uuid4().hex
    return owner.inference_epoch


async def _body(request, schema):
    require(request.headers.get("content-type", "").split(";")[0] == "application/json", 415)
    raw = await request.body()
    require(len(raw) <= (4096 if schema is Permit else LIMIT), 413)
    try:
        data = decode(raw)
        return schema.model_validate(data), digest(data)
    except (ValueError, TypeError, RecursionError):
        raise HTTPException(400, "无效的推理请求") from None


def _key(p, rid):
    require(re.fullmatch(ID, rid), 400)
    return p.user.tenant_id, p.user.user_id, rid


def _receipt(db, p, rid, *, signature=None):
    row = db.execute("SELECT * FROM site_inference_calls WHERE " + KEY, _key(p, rid)).fetchone()
    if not row:
        return None
    require(row["device"] == p.device, 404)
    require(not signature or signature == row["digest"], 409, "idempotency_conflict")
    status = row["status"]
    if status == "running" and row["run"] != _run():
        status = "unknown"
    return dict(inference_id=rid, model=row["model"], version=row["version"], status=status,
                reason_code="outcome_unknown" if status == "unknown" else row["reason"],
                usage=json.loads(row["usage"]), retryable=False)


@router.get("/models")
def models(request: Request):
    p = _device(request)
    return {"instance_id": site().instance, "models": [t.public for t in inference_catalog.catalog(p).values()]}


@router.post("/authorize")
async def authorize(request: Request):
    """Exchange an account credential for a short, single-use, body-bound permit."""
    p = _device(request)
    intent, _ = await _body(request, Permit)
    token = identity.secret()
    with transaction() as db:
        p.check(db)
        prior = _receipt(db, p, intent.inference_id, signature=intent.digest)
        if prior:
            return {"receipt": prior}
        inference_catalog.resolve(p, intent)
        identity.cleanup(db)
        require(db.execute("SELECT count(*) FROM site_ephemeral WHERE session=? AND purpose LIKE 'infer:%'",
                           (p.key,)).fetchone()[0] < 12, 429)
        db.execute("INSERT INTO site_ephemeral VALUES (?,?,?,?)",
                   (fingerprint("inference", token), "infer:" + intent.model_dump_json(), p.key, now() + 45))
    return {"permit": token, "expires_in": 45, "inference_id": intent.inference_id}


def _inspect(db, p, headers):
    raw = headers.get(TICKET, "")
    require(re.fullmatch(r"[A-Za-z0-9_-]{43}", raw))
    key = fingerprint("inference", raw)
    row = db.execute("""SELECT purpose FROM site_ephemeral
                        WHERE id=? AND session=? AND expires>?""", (key, p.key, now())).fetchone()
    require(row and row[0].startswith("infer:"))
    return key, Permit.model_validate_json(row[0][6:])


def verify_permit(p, headers):
    # Called by the ASGI gate before reading the payload and after reception.
    with auth._connect() as db:
        _, permit = _inspect(db, p, headers)
    inference_catalog.resolve(p, permit)


@router.get("/requests/{rid}")
def lookup(request: Request, rid: str):
    p = _device(request)
    with auth._connect() as db:
        receipt = _receipt(db, p, rid)
        require(receipt, 404)
        return receipt


@router.post("/requests/{rid}/cancel")
def cancel(request: Request, rid: str):
    p = _device(request)
    with transaction() as db:
        p.check(db)
        receipt = _receipt(db, p, rid)
        require(receipt, 404)
        if receipt["status"] == "running":
            db.execute("UPDATE site_inference_calls SET status='cancelled' WHERE " + KEY,
                       _key(p, rid))
        return _receipt(db, p, rid)


def _live(p, body, expected):
    target = inference_catalog.resolve(p, body)
    require(target == expected, 409)
    with auth._connect() as db:
        receipt = _receipt(db, p, body.inference_id)
    require(receipt and receipt["status"] == "running", 409)


def _finish(p, body, status, usage, reason=""):
    with transaction() as db:
        return db.execute(
            "UPDATE site_inference_calls SET status=?,usage=?,reason=? WHERE " + KEY +
            " AND run=? AND status='running'",
            (status, json.dumps(usage), reason, *_key(p, body.inference_id), _run()),
        ).rowcount == 1


async def _upstream(target, body, live):
    """Exactly one Chat Completions request. Never retry without tools or media."""
    messages, tools = OpenAIProvider._to_openai_payload(
        [m.chat_message() for m in body.messages], [t.definition() for t in body.tools])
    payload = dict(model=target.model, messages=messages, max_tokens=body.max_tokens,
                   stream=True, stream_options={"include_usage": True})
    if tools:
        payload["tools"] = tools
    headers = {"Accept": "text/event-stream", **opencode_go_headers(target.url)}
    if target.key:
        headers["Authorization"] = "Bearer " + target.key
    async with target.client() as client:
        async def ready(_request):
            live()
        client.event_hooks["request"].append(ready)
        async with client.stream("POST", target.url + "/chat/completions", headers=headers,
                                 json=payload, timeout=120) as response:
            if response.status_code == 429:
                raise HTTPException(429)
            if response.status_code != 200 or not response.headers.get("content-type", "").startswith("text/event-stream"):
                raise ValueError("invalid provider response")
            remaining = 8 * 1024 * 1024
            pending = b""
            async for chunk in response.aiter_bytes():
                remaining -= len(chunk)
                if remaining < 0:
                    raise ValueError("oversize stream")
                pending += chunk
                while b"\n" in pending:
                    line, pending = pending.split(b"\n", 1)
                    if not line.startswith(b"data:"):
                        if line.strip() and not line.startswith((b":", b"event:")):
                            raise ValueError("invalid SSE")
                        continue
                    data = line[5:].strip()
                    if data == b"[DONE]":
                        return
                    event = decode(data)
                    if not isinstance(event, dict) or "error" in event:
                        raise ValueError("invalid delta")
                    choices = event.get("choices", [])
                    if not choices and event.get("usage"):
                        yield ChatResponse("", usage=event["usage"])
                        continue
                    choice, = choices
                    if choice.get("index", 0) != 0:
                        raise ValueError("invalid choice")
                    d = choice["delta"]
                    yield ChatResponse(d.get("content") or "", tool_calls=d.get("tool_calls"),
                                       usage=event.get("usage"), finish_reason=choice.get("finish_reason"))
            raise ValueError("missing stream terminator")


async def _checked_parts(stream, live):
    # A silent upstream must also stop on a device/membership revocation or Cancel.
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 180
    async with aclosing(stream):
        while True:
            task = asyncio.create_task(anext(stream))
            try:
                while not task.done():
                    await asyncio.wait([task], timeout=0.25)
                    live()
                    if loop.time() > deadline:
                        raise TimeoutError
                try:
                    yield task.result()
                except StopAsyncIteration:
                    return
            finally:
                if not task.done():
                    task.cancel()
                    with suppress(asyncio.CancelledError, StopAsyncIteration):
                        await task


async def _generate(p, body, target):
    rid = body.inference_id
    seq = 0

    def frame(kind, **fields):
        nonlocal seq
        seq += 1
        return canonical(dict(inference_id=rid, seq=seq, type=kind, **fields)) + b"\n"

    def live():
        _live(p, body, target)

    result = Completion(t.name for t in body.tools)
    done = False
    try:
        live()
        yield frame("accepted")
        upstream = _upstream(target, body, live)
        async with aclosing(_checked_parts(upstream, live)) as parts:
            async for part in parts:
                result.feed(part)
                if part.content:
                    yield frame("text", text=part.content)
        live()
        suggestions = result.finish()
        require(_finish(p, body, "completed", result.usage), 409)
        done = True
        if suggestions:
            yield frame("suggestions", calls=suggestions)
        yield frame("end", finish_reason=result.reason, usage=result.usage)
    except (asyncio.CancelledError, GeneratorExit):
        raise
    except Exception as exc:
        code = {401: "credential_expired", 403: "authorization_revoked", 409: "context_stale",
                429: "rate_limited"}.get(getattr(exc, "status_code", None), "outcome_unknown")
        if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)) and seq == 1:
            # Connection failed before a request could reach the provider.
            code = "upstream_unavailable"
        failed = code in {"rate_limited", "upstream_unavailable"}
        if _finish(p, body, "failed" if failed else "interrupted", result.usage, code):
            done = True
        else:
            code = "cancelled"
        yield frame("error", reason_code=code, retryable=False)
    finally:
        if not done:
            _finish(p, body, "interrupted", result.usage, "outcome_unknown")


@router.post("/requests")
async def submit(request: Request):
    p = _device(request)
    body, signature = await _body(request, RequestBody)
    with transaction() as db:
        p.check(db)
        ticket, permit = _inspect(db, p, request.headers)
        require(permit.digest == signature and permit.inference_id == body.inference_id
                and (permit.model, permit.version) == (body.model, body.version))
        db.execute("DELETE FROM site_ephemeral WHERE id=?", (ticket,))
        prior = _receipt(db, p, body.inference_id, signature=signature)
        if prior:
            return {"receipt": prior}
        target = inference_catalog.resolve(p, body)
        require(not body.tools or target.public["tools"], 422)
        require(not any(m.image for m in body.messages) or "png" in target.public["inputs"], 422)
        key = _key(p, body.inference_id)
        count, recent = db.execute("""SELECT COUNT(*) FILTER (WHERE status='running' AND run=?),
            COUNT(*) FILTER (WHERE created>?) FROM site_inference_calls WHERE tenant=? AND user=?""",
                                   (_run(), now() - 60, *key[:2])).fetchone()
        require(count < 2 and recent < 30, 429)
        db.execute("""INSERT INTO site_inference_calls(tenant,user,id,device,model,version,digest,status,run,created)
            VALUES(?,?,?,?,?,?,?,'running',?,?)""",
                   (*key, p.device, body.model, body.version, signature, _run(), now()))
        identity.publish(db, "inference", p.user.user_id, body.inference_id)
    return StreamingResponse(_generate(p, body, target), media_type="application/x-ndjson")
