"""Browser consent and single-use native authorization. The Electron renderer never
receives an authorization code, verifier, refresh secret or browser cookie."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import re
import uuid

from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect

from . import auth, site_identity as identity
from .server_discovery import AUTHORIZATION, site
from .site_identity import (actor, cleanup, fingerprint, membership, now, publish, require,
                            resolve, revoke_device, secret, transaction, viewer)

router = APIRouter()
NATIVE = {"/api/devices/" + path for path in ("begin", "inspect", "exchange", "refresh", "cancel")}
ACCESS_TTL = 300
MAX_WORKSPACE_TTL = 7 * 86400
DEVICE_TTL = 30 * 86400
REQUEST_TTL = 300
CODE_TTL = 60
SCOPE = "account"
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")


def _token(payload, name):
    value = payload.get(name)
    require(isinstance(value, str) and TOKEN.fullmatch(value), 400, "无效的授权请求")
    return value


def _native(request, payload):
    cfg = site()
    identity.throttle("native:" + request.state.site_source, limit=120)
    require(payload.get("instance_id") == cfg.instance and payload.get("issuer") == cfg.origin
            and payload.get("audience") == cfg.origin)
    return cfg


def _challenge(verifier):
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode().rstrip("=")


def _request_key(payload):
    return fingerprint("request", _token(payload, "request_id"))


@router.post("/api/devices/begin")
def begin(payload: dict, request: Request):
    _native(request, payload)
    redirect = str(payload.get("redirect_uri", ""))
    m = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{3,4})/tcode/return/[a-zA-Z0-9_-]{32}", redirect)
    require(m and 1024 <= int(m[1]) <= 65535 and payload.get("method") == "S256"
            and payload.get("scope") == SCOPE, 400)
    challenge, state, req = _token(payload, "challenge"), _token(payload, "state"), secret()
    with transaction() as db:
        cleanup(db)
        require(not db.execute("SELECT 1 FROM site_codes WHERE state=?", (state,)).fetchone(), 409)
        db.execute("INSERT INTO site_codes VALUES (?,?,?,'','','',?,?)",
                   (fingerprint("request", req), challenge, redirect, now()+REQUEST_TTL, state))
    return {"request_id": req, "authorization_path": AUTHORIZATION, "expires_in": REQUEST_TTL}


@router.post("/api/devices/approve")
def approve(payload: dict, request: Request):
    cfg = site()
    with transaction() as db:
        p = actor(request, db)
        require(p.user.tenant_id and payload.get("tenant_id") == p.user.tenant_id)
        record = db.execute("DELETE FROM site_codes WHERE id=? AND expires>? AND session='' RETURNING *",
                            (_request_key(payload), now())).fetchone()
        require(record, 409, "此请求已结束，请回到桌面重新连接")
        # Delivered only through the browser's one-time form POST to the exact loopback URI.
        fields = {"iss": cfg.origin, "state": record["state"]}
        if payload.get("allow") is True:
            code = secret()
            fields["code"] = code
            grant = "code"
            if payload.get("workspace_access") is True:
                grant = "web-studio-code" if payload.get("web_workspace") is True else "studio-code"
            db.execute("INSERT INTO site_codes VALUES (?,?,?,?,?,?,?,?)", (
                fingerprint(grant, code), record["challenge"], record["redirect"], p.key,
                p.user.user_id, p.user.tenant_id, min(now()+CODE_TTL, record["expires"]), record["state"]))
        else:
            fields["error"] = "access_denied"
        publish(db, "consent" if "code" in fields else "deny", p.user.user_id, p.user.tenant_id)
    return {"redirect_uri": record["redirect"], "fields": fields}


def _bound(row, payload):
    require(row and row["expires"] > now() and row["redirect"] == payload.get("redirect_uri")
            and hmac.compare_digest(row["state"], _token(payload, "state"))
            and hmac.compare_digest(row["challenge"], _challenge(_token(payload, "verifier"))),
            401, "本次授权已失效")


@router.post("/api/devices/cancel")
def cancel(payload: dict, request: Request):
    _native(request, payload)
    with transaction() as db:
        row = db.execute("SELECT * FROM site_codes WHERE state=?", (_token(payload, "state"),)).fetchone()
        if row:
            _bound(row, payload)
            db.execute("DELETE FROM site_codes WHERE id=?", (row["id"],))
            publish(db, "cancel", row["user"], row["tenant"])
    return {"cancelled": True}


def _authorized(db, payload):
    code = _token(payload, "code")
    for name in ("code", "studio-code", "web-studio-code"):
        key = fingerprint(name, code)
        row = db.execute("SELECT * FROM site_codes WHERE id=? AND session<>''", (key,)).fetchone()
        if row:
            break
    _bound(row, payload)
    web = resolve(db, row["session"])
    require(web and web.user.user_id == row["user"] and web.user.tenant_id == row["tenant"], 401)
    return key, web.user


@router.post("/api/devices/inspect")
def inspect(payload: dict, request: Request):
    _native(request, payload)
    with auth._connect() as db:
        _, user = _authorized(db, payload)
        return {"user": auth.serialize_user(user)}


def _pair(db, user, installation, device="", *, generation=1, expiry=None, workspace=False):
    at = now()
    cfg = site()
    access, refresh = secret(), secret()
    refresh_until = expiry or at + DEVICE_TTL
    # This access token stays in the desktop main process. The same approval
    # as a Web workspace is required, even on refresh of a saved device.
    lifetime = min(auth._SESSION_TTL_SECONDS, MAX_WORKSPACE_TTL) if workspace else ACCESS_TTL
    access_until = min(at + lifetime, refresh_until)
    params = (fingerprint("access", access), access_until, fingerprint("refresh", refresh), refresh_until, generation)
    if not device:
        device = uuid.uuid4().hex
        db.execute("INSERT INTO site_devices VALUES (?,?,?,?,?,?,?,?,?,?,NULL)",
                   (device, installation, user.user_id, user.tenant_id, *params, at))
    else:
        db.execute("""UPDATE site_devices SET access=?,access_until=?,refresh=?,refresh_until=?,generation=?,
                      revoked=NULL WHERE id=?""", (*params, device))
    return {"user": auth.serialize_user(user), "instance_id": cfg.instance, "issuer": cfg.origin,
            "audience": cfg.origin, "scope": SCOPE, "device_id": device, "generation": generation,
            "access_token": access, "refresh_token": refresh, "expires_at": access_until,
            "refresh_until": refresh_until, **({"workspace_session": "web"} if workspace else {})}


@router.post("/api/devices/exchange")
def exchange(payload: dict, request: Request):
    _native(request, payload)
    installation = fingerprint("installation", _token(payload, "installation"))
    with transaction() as db:
        key, user = _authorized(db, payload)
        require(payload.get("user_id") == user.user_id and payload.get("tenant_id") == user.tenant_id)
        db.execute("DELETE FROM site_codes WHERE id=?", (key,))
        db.execute("""UPDATE site_devices SET access=NULL,refresh=NULL,revoked=?
             WHERE installation=? AND user=? AND revoked IS NULL""", (now(), installation, user.user_id))
        workspace = key == fingerprint("web-studio-code", payload["code"])
        tokens = _pair(db, user, installation,
                       workspace=workspace and payload.get("workspace_session") == "web")
        if workspace or key == fingerprint("studio-code", payload["code"]):
            db.execute("INSERT INTO site_studio_access VALUES (?)", (tokens["device_id"],))
        if workspace:
            device = tokens["device_id"]
            db.execute("INSERT INTO site_ephemeral VALUES (?,?,?,?)",
                       (fingerprint("web-workspace", device), "web-workspace", device, tokens["refresh_until"]))
        publish(db, "bind", user.user_id, tokens["device_id"])
    return tokens


def renew_changed_password(db, p):
    row = db.execute("SELECT * FROM site_devices WHERE id=?", (p.device,)).fetchone()
    require(row and row["user"] == p.user.user_id and row["tenant"] == p.user.tenant_id)
    return _pair(db, p.user, row["installation"], p.device, generation=row["generation"]+1)


@router.post("/api/devices/refresh")
def refresh(payload: dict, request: Request):
    _native(request, payload)
    with transaction() as db:
        require(isinstance(payload.get("device_id"), str) and type(payload.get("generation")) is int
                and 0 < payload["generation"] < 2**53, 400)
        row = db.execute("""SELECT * FROM site_devices WHERE refresh=? AND id=? AND generation=?
            AND installation=? AND refresh_until>? AND revoked IS NULL""",
                         (fingerprint("refresh", _token(payload, "refresh_token")), payload.get("device_id"),
                          payload.get("generation"), fingerprint("installation", _token(payload, "installation")), now())).fetchone()
        require(row and row["user"] == payload.get("user_id") and row["tenant"] == payload.get("tenant_id"),
                401, "设备授权已失效")
        user = membership(db, row["user"], row["tenant"])
        require(user, 401)
        workspace = payload.get("workspace_session") == "web" and identity.workspace_granted(db, row["id"])
        result = _pair(db, user, row["installation"], row["id"], workspace=workspace,
                       generation=row["generation"]+1, expiry=row["refresh_until"])
        publish(db, "rotate", user.user_id, row["id"])
    return result


@router.get("/api/devices")
def devices(request: Request):
    with auth._connect() as db:
        user = actor(request, db, web=False).user
        rows = db.execute("""SELECT id,tenant AS tenant_id,created,refresh_until,revoked
               FROM site_devices WHERE user=? AND tenant=? ORDER BY created DESC""", (user.user_id, user.tenant_id))
        return {"devices": [dict(row) | {"active": row["revoked"] is None and row["refresh_until"] > now()}
                            for row in rows]}


@router.delete("/api/devices/{device_id}")
def revoke(device_id: str, request: Request):
    with transaction() as db:
        p = actor(request, db, web=False)
        require(not p.device or p.device == device_id)
        require(db.execute("SELECT id FROM site_devices WHERE id=? AND user=? AND tenant=?",
                           (device_id, p.user.user_id, p.user.tenant_id)).fetchone(), 404)
        revoke_device(db, device_id)
        publish(db, "revoke", p.user.user_id, device_id)
    return {"revoked": True}


@router.post("/api/auth/socket")
def socket_ticket(request: Request):
    with transaction() as db:
        p = actor(request, db)
        cleanup(db)
        token = secret()
        db.execute("INSERT INTO site_ephemeral VALUES (?,?,?,?)",
                   (fingerprint("socket", token), "socket", p.key, now()+30))
    return {"ticket": token, "context_version": p.context}


@router.websocket("/ws/device")
async def device_events(websocket: WebSocket):
    value = getattr(websocket.state, "site_principal", None)
    if not value or not value.device:
        return await websocket.close(code=4403)
    await websocket.accept()
    try:
        while True:
            await websocket.send_json({"device_id": value.device, "active": True})
            await asyncio.sleep(2)
    except (WebSocketDisconnect, OSError):
        return
