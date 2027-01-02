"""Identity decisions for an authenticated, single-owner Web deployment.

The existing users, tenants, memberships and login sessions remain authoritative.
One opaque stamp in the P0 control store fences a rollback of the account DB.
An old copy cannot be used to mint sessions, even after a process restart.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import hashlib
import os
import secrets
import sqlite3
import time

from fastapi import HTTPException

from ..maintenance.paths import Blocked, digest
from ..maintenance.runtime import current
from . import auth
from .server_discovery import cloud_enabled, configured, site

COOKIE = "__Host-tcode_session"
PRE_COOKIE = "__Host-tcode_pre"
CONTEXT = "x-tcode-context-version"
CSRF = "x-tcode-csrf"
PENDING = "membership_required"
INFERENCE_SCHEMA = """
CREATE TABLE IF NOT EXISTS site_inference_calls(
 tenant TEXT NOT NULL, user TEXT NOT NULL, id TEXT NOT NULL, device TEXT NOT NULL,
 model TEXT NOT NULL, version TEXT NOT NULL, digest TEXT NOT NULL, status TEXT NOT NULL,
 run TEXT NOT NULL, created REAL NOT NULL, reason TEXT NOT NULL DEFAULT '', usage TEXT NOT NULL DEFAULT '{}',
 PRIMARY KEY(tenant,user,id))"""
STUDIO_SCHEMA = "CREATE TABLE IF NOT EXISTS site_studio_access(device TEXT PRIMARY KEY, workspace INTEGER NOT NULL DEFAULT 0)"
CLIENT_SCHEMA = """
CREATE TABLE IF NOT EXISTS site_clients(
 id TEXT PRIMARY KEY, tenant TEXT NOT NULL, user TEXT NOT NULL, name TEXT NOT NULL,
 token TEXT UNIQUE, version TEXT NOT NULL, targets TEXT NOT NULL, permissions TEXT NOT NULL,
 expires INTEGER NOT NULL, revoked INTEGER)"""
SCHEMA = STUDIO_SCHEMA + ";\n" + CLIENT_SCHEMA + ";\n" + INFERENCE_SCHEMA + ";\n" + """
CREATE TABLE IF NOT EXISTS site_identity(
 singleton INTEGER PRIMARY KEY CHECK(singleton=1), instance TEXT NOT NULL, origin TEXT NOT NULL,
 administrator TEXT NOT NULL, stamp TEXT NOT NULL, revision INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS site_authority(
 tenant TEXT NOT NULL, user TEXT NOT NULL, generation INTEGER NOT NULL,
 PRIMARY KEY(tenant,user));
CREATE TABLE IF NOT EXISTS site_decisions(
 revision INTEGER PRIMARY KEY, kind TEXT NOT NULL, actor TEXT NOT NULL,
 subject TEXT NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS site_ephemeral(
 id TEXT PRIMARY KEY, purpose TEXT NOT NULL, session TEXT NOT NULL, expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS site_invites(
 id TEXT PRIMARY KEY, token TEXT NOT NULL UNIQUE, tenant TEXT NOT NULL, email TEXT NOT NULL,
 issuer TEXT NOT NULL, role TEXT NOT NULL, expires REAL NOT NULL, status TEXT NOT NULL,
 request_id TEXT, subject TEXT, created REAL NOT NULL, recover_private INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS site_devices(
 id TEXT PRIMARY KEY, installation TEXT NOT NULL, user TEXT NOT NULL, tenant TEXT NOT NULL,
 access TEXT UNIQUE, access_until REAL NOT NULL, refresh TEXT UNIQUE, refresh_until REAL NOT NULL,
 generation INTEGER NOT NULL, created REAL NOT NULL, revoked REAL);
CREATE INDEX IF NOT EXISTS site_devices_subject ON site_devices(user,tenant);
CREATE TABLE IF NOT EXISTS site_pauses(
 tenant TEXT PRIMARY KEY, operation TEXT NOT NULL, status TEXT NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS site_removed(
 tenant TEXT NOT NULL, user TEXT NOT NULL, removed REAL NOT NULL, PRIMARY KEY(tenant,user));
CREATE TABLE IF NOT EXISTS site_member_cleanup(
 tenant TEXT NOT NULL, user TEXT NOT NULL, revoke_shares INTEGER NOT NULL, PRIMARY KEY(tenant,user));
CREATE TABLE IF NOT EXISTS site_skill_choices(
 owner TEXT NOT NULL, name TEXT NOT NULL, agent TEXT NOT NULL, package TEXT NOT NULL,
 PRIMARY KEY(owner,name,agent));
CREATE TABLE IF NOT EXISTS site_limits(
 bucket TEXT PRIMARY KEY, attempts INTEGER NOT NULL, expires REAL NOT NULL);
"""


def now():
    return time.time()


def secret():
    return secrets.token_urlsafe(32)


def fingerprint(kind: str, token: str) -> str:
    return hashlib.sha256((kind + "\0" + token).encode()).hexdigest()


def require(ok, status=403, detail="无权执行此操作"):
    if not ok:
        raise HTTPException(status, detail)


def _seal(row):
    return digest([row["instance"], row["origin"], row["stamp"], row["revision"]])


def verify_db(db):
    control = current()
    if not control or not control.lease or control.state["admission"] != "normal":
        raise Blocked("site_offline")
    try:
        data = db.execute("SELECT * FROM site_identity WHERE singleton=1").fetchone()
    except sqlite3.Error as exc:
        raise Blocked("site_identity_unavailable") from exc
    cfg = site()
    if (not data or data["instance"] != cfg.instance or data["origin"] != cfg.origin
            or control.scope.get("site_auth") != _seal(data)):
        raise Blocked("site_identity_mismatch")
    return data


def setup(db, *, new: bool):
    cfg = site()
    control = current()
    if not control or not control.lease or not control.fd or control.scope.get("desktop"):
        raise Blocked("site_owner_required")
    if control.scope.get("site_auth"):
        verify_db(db)
        db.execute(INFERENCE_SCHEMA)
        db.execute(CLIENT_SCHEMA)
        db.execute(STUDIO_SCHEMA)
        if not any(row[1] == "workspace" for row in db.execute("PRAGMA table_info(site_studio_access)")):
            # Prior narrow account grants must never become full workspaces.
            db.execute("ALTER TABLE site_studio_access ADD COLUMN workspace INTEGER NOT NULL DEFAULT 0")
        return
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='site_identity'").fetchone():
        raise Blocked("site_reenrollment_refused")
    # For an already populated Web deployment the operator must identify the
    # administrator explicitly. An ordinary tenant owner cannot self-enrol.
    admin = os.getenv("TCODE_SITE_ADMIN_ID", "").strip()
    if new:
        admin = db.execute("SELECT id FROM users").fetchone()["id"]
    if not admin or not db.execute("SELECT 1 FROM users WHERE id=? AND status='active'", (admin,)).fetchone():
        raise Blocked("site_administrator_required")
    db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)
    db.execute("INSERT INTO site_identity VALUES (1,?,?,?,?,0)", (cfg.instance, cfg.origin, admin, secret()))
    db.execute("DELETE FROM auth_sessions")
    publish(db, "enroll", admin, cfg.instance)
    db.commit()


def publish(db, kind, actor, subject):
    """Fence the next commit before it becomes visible. A half-publish stops service."""
    current().change(scope={"site_auth": record_decision(db, kind, actor, subject)})


def record_decision(db, kind, actor, subject):
    """Also used to prepare the isolated destination of an approved offline move."""
    if not db.in_transaction:
        raise Blocked("site_transaction_required")
    row = db.execute("UPDATE site_identity SET revision=revision+1,stamp=? WHERE singleton=1 RETURNING *",
                     (secret(),)).fetchone()
    db.execute("INSERT INTO site_decisions VALUES (?,?,?,?,?)",
               (row["revision"], kind, actor or "", subject or "", now()))
    return _seal(row)


@contextmanager
def transaction():
    with auth._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        verify_db(db)
        yield db


def throttle(key: str, *, limit=18, window=60):
    """Count before checking any secret, including malformed and unknown accounts."""
    with transaction() as db:
        at = now()
        db.execute("DELETE FROM site_limits WHERE expires<=?", (at,))
        value = db.execute("""INSERT INTO site_limits VALUES (?,1,?)
            ON CONFLICT(bucket) DO UPDATE SET attempts=attempts+1 RETURNING attempts""",
                           (fingerprint("limit", key), at + window)).fetchone()[0]
    require(value <= limit, 429, "尝试过于频繁，请稍后重试")


def cleanup(db):
    at = now()
    db.execute("DELETE FROM site_ephemeral WHERE expires<=?", (at,))
    db.execute("DELETE FROM auth_sessions WHERE expires_at<=?", (at,))


def generation(db, tenant, user):
    row = db.execute("SELECT generation FROM site_authority WHERE tenant=? AND user=?", (tenant, user)).fetchone()
    return int(row[0]) if row else 1


def membership(db, user_id, tenant_id, *, restricted=False):
    u = db.execute("SELECT id,email,name FROM users WHERE id=? AND status='active'", (user_id,)).fetchone()
    if not u:
        return None
    if tenant_id and db.execute("SELECT 1 FROM site_member_cleanup WHERE tenant=? AND user=?",
                                (tenant_id, user_id)).fetchone():
        return None
    if not tenant_id and restricted:
        return auth.CurrentUserContext(user_id, "", u["email"], u["name"], "none", PENDING)
    m = auth._tenant_membership(db, tenant_id, user_id)
    if not m or m["membership_status"] != "active" or m["tenant_status"] != "active":
        return None
    return auth.CurrentUserContext(user_id, tenant_id, u["email"], u["name"], m["role"])


def privileged(db, user):
    return bool(user and user.tenant_id and verify_db(db)["administrator"] == user.user_id
                and membership(db, user.user_id, user.tenant_id))


def is_admin(user):
    if not configured():
        return bool(user and user.role in {"owner", "admin"} and user.tenant_id == auth.workdir_utils.default_tenant_id())
    with auth._connect() as db:
        return privileged(db, user)


def version(db, sid, user):
    return digest([site().instance, sid, user.user_id, user.tenant_id, user.role,
                   generation(db, user.tenant_id, user.user_id), generation(db, user.tenant_id, ""),
                   generation(db, "", user.user_id)])


def csrf(value):
    return fingerprint("csrf", value)


def web_key(raw):
    # Separate namespace prevents older runtimes from treating a linked grant
    # as a password session after the optional provider has been disabled.
    prefix = "external." if raw.startswith("external.") else ""
    return prefix + fingerprint("web", raw)


def issue_web(db, user, *, grant=None):
    raw = ("external." if grant else "") + secret()
    at = now()
    until = at + (auth._SESSION_TTL_SECONDS if user.tenant_id else 600)
    if grant:
        until = min(until, grant.expires_at)
        db.execute("INSERT INTO site_external_grants VALUES (?,?,?,?)",
                   (web_key(raw), grant.link_id, grant.grant_id, grant.expires_at))
    db.execute("INSERT INTO auth_sessions VALUES (?,?,?,?,?,?)",
               (web_key(raw), user.user_id, user.tenant_id, until, at, at))
    return raw


def clear_web(db, sid):
    if sid.startswith("external."):
        db.execute("DELETE FROM site_external_grants WHERE session_key=?", (sid,))
    db.execute("DELETE FROM auth_sessions WHERE id=?", (sid,))
    db.execute("DELETE FROM site_ephemeral WHERE session=?", (sid,))


def revoke_device(db, device_id):
    db.execute("UPDATE site_devices SET access=NULL, refresh=NULL, revoked=? WHERE id=? AND revoked IS NULL",
               (now(), device_id))


def invalidate(db, *, tenant="", user=""):
    """Invalidate every previously issued capability for precisely this subject."""
    require(tenant or user)
    db.execute("""INSERT INTO site_authority VALUES (?,?,2)
                  ON CONFLICT(tenant,user) DO UPDATE SET generation=generation+1""", (tenant, user))
    predicate = "(?='' OR tenant_id=?) AND (?='' OR user_id=?)"
    args = (tenant, tenant, user, user)
    db.execute("DELETE FROM auth_sessions WHERE "+predicate, args)
    args = (tenant, tenant, user, user)
    db.execute("""UPDATE site_clients SET token=NULL,revoked=?
                  WHERE revoked IS NULL AND (?='' OR tenant=?) AND (?='' OR user=?)""", (now(), *args))
    db.execute("""UPDATE site_devices SET access=NULL,refresh=NULL,revoked=?
                  WHERE revoked IS NULL AND (?='' OR tenant=?) AND (?='' OR user=?)""", (now(), *args))
    db.execute("""UPDATE site_invites SET status='revoked'
                  WHERE status='open' AND (?='' OR tenant=?) AND (?='' OR issuer=?)""", args)


@dataclass(frozen=True)
class Principal:
    user: auth.CurrentUserContext
    key: str
    context: str
    device: str = ""
    workspace_device: str = field(default="", kw_only=True)
    external: object | None = field(default=None, kw_only=True, repr=False)

    def valid(self, db=None):
        if db is None:
            with auth._connect() as conn:
                return self.valid(conn)
        if self.workspace_device:
            return workspace_principal(db, self.workspace_device, self.key) == self
        actual = resolve(db, self.key, device=bool(self.device))
        return actual == self

    def check(self, db=None):
        require(self.valid(db), 401, "授权已失效")
        return self.user


job_owner: ContextVar[tuple[str, str, str] | None] = ContextVar("site_job_owner", default=None)
principal: ContextVar[Principal | None] = ContextVar("site_principal", default=None)


def cloud_session(actor):
    # Linked Web sessions already hold workspace rights. A native workspace
    # must also prove its explicit, audience-bound desktop grant on every read.
    return bool(cloud_enabled() and actor.external and not actor.device
                and (not actor.workspace_device or actor.external.cloud_workspace))


def resolve(db, key, *, device=False):
    if not key:
        return None
    if device:
        row = db.execute("""SELECT user,tenant,id,access FROM site_devices
             WHERE access IN (?,?,?) AND access_until>? AND refresh_until>? AND revoked IS NULL""",
                         (key, "resource." + key, "cloud." + key, now(), now())).fetchone()
    else:
        row = db.execute("SELECT user_id,tenant_id FROM auth_sessions WHERE id=? AND expires_at>?",
                         (key, now())).fetchone()
    if not row:
        return None
    user = membership(db, row[0], row[1], restricted=not device)
    if user:
        grant = None
        resource = device and row[3].startswith(("resource.", "cloud."))
        if resource and row[3].startswith("cloud.") and not cloud_enabled():
            return None
        if resource or (not device and key.startswith("external.")):
            from .external_provider import resolve_grant
            grant = resolve_grant(db, row[3].partition(".")[0] + "." + row[2] if resource else key,
                                  row[1], row[0])
            if not grant:
                return None
        return Principal(user, key, version(db, key, user), row[2] if device else "", external=grant)


def workspace_granted(db, device):
    return db.execute("""SELECT 1 FROM site_studio_access a JOIN site_devices d ON a.device=d.id
        WHERE a.device=? AND a.workspace=1 AND d.revoked IS NULL AND d.refresh_until>?""",
        (device, now())).fetchone() is not None


def check_workspace(request):
    principal = actor(request, web=False)
    if principal.device:
        with auth._connect() as db:
            require(workspace_granted(db, principal.device), 403, "当前设备没有工作区权限")
    return principal


def workspace_principal(db, device, key):
    """A page lives across token rotation, never across revocation or re-pairing."""
    if not workspace_granted(db, device):
        return None
    row = db.execute("""SELECT user,tenant,access FROM site_devices WHERE id=? AND revoked IS NULL
        AND access IS NOT NULL AND access_until>? AND refresh_until>?""", (device, now(), now())).fetchone()
    user = membership(db, row[0], row[1]) if row else None
    if user:
        grant = None
        if row[2].startswith("resource."):
            return None
        if row[2].startswith("cloud."):
            from .external_provider import resolve_grant
            grant = resolve_grant(db, "cloud." + device, row[1], row[0])
            if not grant or not cloud_enabled():
                return None
        return Principal(user, key, version(db, key, user), workspace_device=device, external=grant)


def identify_workspace(raw, page):
    """Authenticate each HTTP request / socket handshake with the current device."""
    with auth._connect() as db:
        device = resolve(db, fingerprint("access", raw), device=True)
        require(device, 401, "设备登录已失效")
        key = fingerprint("workspace-page", device.device + ":" + page)
        participant = workspace_principal(db, device.device, key)
        require(participant and participant.user == device.user, 403, "请重新授权桌面工作区")
    if participant.external:
        require(participant.external.active(report_outage=True), 401, "设备授权已失效")
    return participant


def identify(raw, *, device=False):
    if not raw:
        return None
    with auth._connect() as db:
        result = resolve(db, fingerprint("access", raw) if device else web_key(raw), device=device)
    # Only explicit issuer grants make a network check, outside the database lock.
    if result and result.external and not result.external.active(report_outage=bool(result.device)):
        return None
    return result


def actor(request, db=None, *, web=True):
    value = getattr(request.state, "site_principal", None)
    require(value, 401, "请先登录")
    require(not web or not value.device)
    value.check(db)
    return value


def viewer(db, value):
    user = value.user
    tenant = db.execute("SELECT name FROM tenants WHERE id=?", (user.tenant_id,)).fetchone()
    return {**auth.serialize_user(user), "context_version": value.context,
            "tenant_name": tenant[0] if tenant else "",
            "instance_id": site().instance,
            "site_admin": not value.external and not value.workspace_device and privileged(db, user),
            "registration": site().registration, "device_id": value.device,
            "password_mode": "change" if user.tenant_id and not value.workspace_device and not value.external else None}


def authenticated(db, response, raw):
    value = resolve(db, web_key(raw))
    require(value, 401)
    response.set_cookie(COOKIE, raw, secure=True, httponly=True, samesite="lax", path="/",
                        max_age=auth._SESSION_TTL_SECONDS if value.user.tenant_id else 600)
    response.delete_cookie(PRE_COOKIE, secure=True, httponly=True, samesite="lax", path="/")
    return {"user": viewer(db, value), "csrf_token": csrf(raw)}


def pre_session(db, response, existing=""):
    cleanup(db)
    if existing and db.execute("SELECT 1 FROM site_ephemeral WHERE id=? AND purpose='pre' AND expires>?",
                               (fingerprint("pre", existing), now()+30)).fetchone():
        return {"csrf_token": csrf(existing)}
    raw = secret()
    db.execute("INSERT INTO site_ephemeral VALUES (?,?,?,?)",
               (fingerprint("pre", raw), "pre", "", now() + 600))
    response.set_cookie(PRE_COOKIE, raw, secure=True, httponly=True, samesite="lax", path="/", max_age=600)
    return {"csrf_token": csrf(raw), "registration": site().registration}


def consume_pre(db, request):
    raw = request.cookies.get(PRE_COOKIE, "")
    require(raw and db.execute("DELETE FROM site_ephemeral WHERE id=? AND purpose='pre' AND expires>?",
                               (fingerprint("pre", raw), now())).rowcount == 1,
            403, "登录页面已失效，请刷新")


def password_user(db, email, password, *, signing_in=True):
    # A wrong current password on an authenticated page is a validation
    # failure. A 401 there would invalidate the page and discard user input.
    failure = (401, '邮箱或密码不正确') if signing_in else (400, '当前密码不正确')
    row = db.execute("SELECT * FROM users WHERE email=? AND status='active'",
                     (str(email).strip().lower(),)).fetchone()
    require(isinstance(password, str) and 0 < len(password) <= 1024, *failure)
    valid = auth._verify_password(password, row["password_hash"] if row else _DUMMY)
    require(row and valid, *failure)
    return row


_DUMMY = "pbkdf2_sha256$260000$unknown$" + "0"*64
