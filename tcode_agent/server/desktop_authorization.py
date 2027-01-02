"""Native station login and bounded, revocable desktop sessions."""
from __future__ import annotations

import asyncio
import re
import uuid

from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect

from . import auth, site_identity as identity
from . import registration
from .server_discovery import cloud_enabled, site
from .site_identity import (actor, cleanup, fingerprint, membership, now, publish, require,
                            revoke_device, secret, transaction)

router = APIRouter()
NATIVE = {"/api/devices/" + path for path in ("login", "register", "refresh", "refresh-receipt", "external")}
RECEIPT_TTL = 180
ACCESS_TTL = 300
MAX_WORKSPACE_TTL = 7 * 86400
DEVICE_TTL = 30 * 86400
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


def _pair(db, user, installation, device="", *, generation=1, expiry=None, workspace=False):
    at = now()
    access, refresh = secret(), secret()
    refresh_until = expiry or at + DEVICE_TTL
    # Only a signed-in Web workspace receives the longer foreground lifetime.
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
    return _grant(user, device, generation, access, refresh, access_until, refresh_until, workspace)


def _grant(user, device, generation, access, refresh, access_until, refresh_until, workspace):
    cfg = site()
    return {"user": auth.serialize_user(user), "instance_id": cfg.instance, "issuer": cfg.origin,
            "audience": cfg.origin, "scope": SCOPE, "device_id": device, "generation": generation,
            "access_token": access, "refresh_token": refresh, "expires_at": access_until,
            "refresh_until": refresh_until, **({"workspace_session": "web"} if workspace else {})}


def _session(db, user, installation, workspace):
    db.execute("""UPDATE site_devices SET access=NULL,refresh=NULL,revoked=?
         WHERE installation=? AND user=? AND tenant=? AND revoked IS NULL""",
               (now(), installation, user.user_id, user.tenant_id))
    db.execute("UPDATE users SET last_login_at=? WHERE id=?", (now(), user.user_id))
    tokens = _pair(db, user, installation, workspace=workspace)
    if workspace:
        db.execute("INSERT INTO site_studio_access(device,workspace) VALUES (?,1)", (tokens["device_id"],))
    publish(db, "login-desktop", user.user_id, tokens["device_id"])
    return tokens


def _credentials(request, payload, purpose):
    _native(request, payload)
    registration._rate(request, purpose)
    allowed = {"issuer", "audience", "instance_id", "installation", "email", "password", "workspace_session"}
    allowed.update({"tenant_id"} if purpose == "login" else {"name", "invitation", "request_id"})
    require(not payload.keys() - allowed and payload.get("workspace_session") in (None, "web"), 400)
    return fingerprint("installation", _token(payload, "installation"))


def _association(request, payload):
    """Explicitly prove an existing membership. Email equality is never a link."""
    registration._rate(request, "login")
    require(isinstance(payload.get("email"), str) and isinstance(payload.get("password"), str)
            and 0 < len(payload["email"]) <= 254 and 0 < len(payload["password"]) <= 1024, 400)
    with transaction() as db:
        uid, active = registration.password_spaces(db, payload)
        spaces = [tid for tid in active if membership(db, uid, tid)]
        require(spaces)
        tid = payload.get("tenant_id")
        if tid is None and len(spaces) > 1:
            return {"spaces": [dict(id=t, name=db.execute("SELECT name FROM tenants WHERE id=?", (t,)).fetchone()[0])
                               for t in spaces]}
        tid = spaces[0] if tid is None else tid
        require(isinstance(tid, str) and tid in spaces)
        user = membership(db, uid, tid)
        return (uid, tid), identity.version(db, "link", user)


@router.post("/api/devices/external", include_in_schema=False)
def external(payload: dict, request: Request):
    from . import external_identity as linked, resource_access
    from .external_provider import Grant, provider

    cfg = _native(request, payload)
    source = provider()
    require(source and resource_access.enabled(), 404)
    require(payload.get("identity_issuer") == source.issuer)
    intent = payload.get("intent")
    fields = {"code", "code_verifier", "state", "nonce", "installation"}
    allowed = fields | {"instance_id", "issuer", "audience", "identity_issuer", "intent"}
    require(intent in ("login", "link"), 400)
    workspace = payload.get("workspace", False)
    require(type(workspace) is bool, 400)
    if workspace:
        require(intent == "login" and cloud_enabled(), 403)
        allowed.add("workspace")
    if intent == "link":
        allowed.update({"email", "password", "tenant_id"})
    require(not payload.keys() - allowed, 400)
    proof = {key: _token(payload, key) for key in fields}
    verified = None
    if intent == "link":
        result = _association(request, payload)
        if isinstance(result, dict):
            return result
        verified, version = result
        proof.update(user_id=verified[0], tenant_id=verified[1])

    if workspace:
        proof["workspace"] = True
    incoming = source.request("desktop", intent=intent, redirect_uri=source.redirect, **proof)
    require(incoming.get("intent") == intent and incoming.get("nonce") == proof["nonce"])
    grant = Grant.validate(incoming, source)
    require(grant.cloud_workspace == workspace)
    with transaction() as db:
        require(provider() == source and resource_access.enabled() and site() == cfg, 409)
        db.execute(linked.LINKS)
        db.execute(linked.GRANTS)
        linked.cleanup_grants(db)
        user = linked.verify_link(db, grant, verified_member=verified)
        if verified:
            require(identity.version(db, "link", user) == version, 409)
            publish(db, "external.link", user.user_id, grant.link_id)
            return {"linked": True}
        installation = "resource." + fingerprint("installation", proof["installation"])
        reply = _session(db, user, installation, False)
        device = reply["device_id"]
        # Existing resource-only devices never gain workspace access. A
        # directory login is bound to the issuer's separate workspace proof.
        namespace = "cloud." if workspace else "resource."
        if workspace:
            require(cloud_enabled(), 409)
            db.execute("INSERT INTO site_studio_access(device,workspace) VALUES (?,1)", (device,))
        require(grant.expires_at > now(), 401)
        db.execute("""UPDATE site_devices SET access=?||access, access_until=?,
                   refresh=NULL, refresh_until=? WHERE id=?""", (namespace, grant.expires_at, grant.expires_at, device))
        db.execute("INSERT INTO site_external_grants VALUES (?,?,?,?)",
                   (namespace + device, grant.link_id, grant.grant_id, grant.expires_at))
        return dict(instance_id=cfg.instance, issuer=cfg.origin, audience=cfg.origin,
                    scope="cloud" if workspace else "resources",
                    access_token=reply["access_token"], expires_at=grant.expires_at, device_id=device,
                    link=grant.link_id, user_id=user.user_id, tenant_id=user.tenant_id)


@router.get("/api/devices/resources", include_in_schema=False)
def resources(request: Request):
    from . import resource_access
    p = actor(request, web=False)
    require(p.device and p.external and resource_access.enabled())
    return resource_access.resource_view(p, []) | {"device": p.device, "link": p.external.link_id,
             **({"cloud_workspace": True} if p.external.cloud_workspace else {})}


@router.post("/api/devices/login")
def login(payload: dict, request: Request):
    installation = _credentials(request, payload, "login")
    with transaction() as db:
        uid, active = registration.password_spaces(db, payload)
        spaces = [tid for tid in active if membership(db, uid, tid)]
        require(spaces, 403, "账号尚未加入可用空间，请联系站点管理员")
        tid = payload.get("tenant_id")
        if tid is None and len(spaces) > 1:
            return {"spaces": [dict(id=t, name=db.execute("SELECT name FROM tenants WHERE id=?", (t,)).fetchone()[0])
                               for t in spaces]}
        tid = spaces[0] if tid is None else tid
        require(isinstance(tid, str) and tid in spaces, 403, "请选择当前账号已加入的可用空间")
        return _session(db, membership(db, uid, tid), installation, payload.get("workspace_session") == "web")


@router.post("/api/devices/register")
def register(payload: dict, request: Request):
    installation = _credentials(request, payload, "accept")
    details = {k: payload[k] for k in ("email", "password", "name", "invitation", "request_id") if k in payload}
    with transaction() as db:
        user, invitation = registration.accept_invite(db, details)
        identity.record_decision(db, "accept", user.user_id, invitation)
        return _session(db, user, installation, payload.get("workspace_session") == "web")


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
                401, "站点登录已失效")
        user = membership(db, row["user"], row["tenant"])
        require(user, 401)
        workspace = payload.get("workspace_session") == "web" and identity.workspace_granted(db, row["id"])
        result = _pair(db, user, row["installation"], row["id"], workspace=workspace,
                       generation=row["generation"]+1, expiry=row["refresh_until"])
        if workspace and "receipt_key" in payload:
            # Only the initiating desktop keeps this random per-attempt key, in
            # memory. A lost reply can be read without accepting an old token.
            key = _token(payload, "receipt_key")
            ref = fingerprint("refresh-receipt", key)
            cleanup(db)
            pair = (result["access_token"] + "." + result["refresh_token"]).encode()
            sealed = Fernet(key + "=").encrypt(pair).decode()
            saved = db.execute("""INSERT OR IGNORE INTO site_ephemeral VALUES (?, 'rotation', ?, ?)""",
                               (ref, sealed, min(now() + RECEIPT_TTL, result["expires_at"])))
            require(saved.rowcount == 1, 409)
        publish(db, "rotate", user.user_id, row["id"])
    return result


@router.post("/api/devices/refresh-receipt")
def refresh_receipt(payload: dict, request: Request):
    """Read the exact current Web grant. Never rotate or extend its lifetime."""
    _native(request, payload)
    key = _token(payload, "receipt_key")
    require(isinstance(payload.get("device_id"), str) and type(payload.get("generation")) is int
            and 1 < payload["generation"] <= 2**53 and "refresh_token" not in payload, 400)
    with transaction() as db:
        at = now()
        row = db.execute("""SELECT * FROM site_devices WHERE id=? AND generation=? AND installation=?
            AND access_until>? AND refresh_until>? AND revoked IS NULL""",
                         (payload["device_id"], payload["generation"],
                          fingerprint("installation", _token(payload, "installation")), at, at)).fetchone()
        require(row and row["user"] == payload.get("user_id") and row["tenant"] == payload.get("tenant_id")
                and identity.workspace_granted(db, row["id"]), 401)
        user = membership(db, row["user"], row["tenant"])
        receipt = db.execute("""SELECT session FROM site_ephemeral
            WHERE id=? AND purpose='rotation' AND expires>?""", (fingerprint("refresh-receipt", key), at)).fetchone()
        require(user and receipt, 401)
        try:
            access, refresh = Fernet(key + "=").decrypt(receipt[0].encode()).decode().split(".")
        except (InvalidToken, ValueError):
            raise HTTPException(401, "站点登录已失效") from None
        require(row["access"] == fingerprint("access", access) and row["refresh"] == fingerprint("refresh", refresh), 401)
        return _grant(user, row["id"], row["generation"], access, refresh, row["access_until"], row["refresh_until"], True)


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
