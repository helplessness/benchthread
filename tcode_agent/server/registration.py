"""Site enrolment, verified membership and irreversible credential changes."""
from __future__ import annotations

import re
import sqlite3
import uuid

from fastapi import APIRouter, HTTPException, Request, Response

from . import auth
from . import site_identity as identity
from .server_discovery import configured, site
from .site_identity import (actor, authenticated, clear_web, consume_pre, fingerprint, invalidate,
                            issue_web, membership, now, privileged, publish, require, secret, transaction)

router = APIRouter()


def _email(value):
    address = str(value or "").strip().lower()
    require(len(address) <= 320 and re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", address), 400, "请填写有效的邮箱")
    return address


def _credential(value):
    require(isinstance(value, str) and 12 <= len(value) <= 1024, 400, "密码需为 12 到 1024 个字符")
    return auth._hash_password(value)


def _create(db, email, name, password):
    user = "u-" + uuid.uuid4().hex
    at = now()
    try:
        db.execute("""INSERT INTO users (id,email,name,password_hash,status,created_at,updated_at)
            VALUES (?,?,?,?,'active',?,?)""",
                   (user, email, str(name or "").strip()[:120], _credential(password), at, at))
    except sqlite3.IntegrityError as exc:
        raise HTTPException(409, "无法创建账号，请核对资料或先登录") from exc
    return user


def _join(db, tid, uid, role):
    require(not db.execute("SELECT 1 FROM site_removed WHERE tenant=? AND user=?", (tid, uid)).fetchone(),
            409, "原成员资料已隔离，需由有权人员确认恢复范围")
    db.execute("INSERT INTO tenant_memberships VALUES (?,?,?,'active',?,?)", (tid, uid, role, now(), now()))


def _rate(request, purpose):
    # Use only the peer resolved by the trusted proxy boundary.
    identity.throttle(purpose + ":" + request.state.site_source, limit=40)


def _tenant(db, uid, tid):
    ok = membership(db, uid, tid)
    require(ok, 403, "请选择当前账号已加入的可用空间")
    return ok


def _manager(db, request, tid, *, owner=False):
    user = actor(request, db).user
    require(user.tenant_id == tid and user.role in ({"owner"} if owner else {"owner", "admin"}))
    return user


def _rotate(db, response, session, subject):
    if session:
        clear_web(db, session.key)
    return authenticated(db, response, issue_web(db, subject))


@router.get("/api/auth/context")
def context(request: Request, response: Response):
    if not configured():
        return {"site": False}
    p = getattr(request.state, "site_principal", None)
    with transaction() as db:
        if p:
            from .site_policy import isolated, schedules_enabled
            from .site_history import basic_project_reads
            import os
            p.check(db)
            capabilities = {"execution": isolated(), "schedules": schedules_enabled(),
                            "wiki": os.getenv("TCODE_SITE_WIKI") == "1"}
            from ..maintenance.runtime import current
            if basic_project_reads():
                capabilities["chat_guidance"] = True
            from .direct_mcp import available as direct_available
            if direct_available():
                capabilities["site_direct"] = True
            if getattr(current(), "compute", None):
                from .compute.mcp_config import available
                capabilities["compute"] = True
                if available():
                    capabilities["site_mcp"] = True
            if os.getenv("TCODE_SITE_FILES"):
                capabilities["files"] = True
            extra = {"capabilities": capabilities, "user": identity.viewer(db, p),
                     "csrf_token": identity.csrf(p.key if p.workspace_device else request.cookies[identity.COOKIE])}
        else:
            extra = identity.pre_session(db, response, request.cookies.get(identity.PRE_COOKIE))
        if not p or not (p.workspace_device or p.device) or identity.cloud_session(p):
            from .external_identity import account_context
            extra.update(account_context(db, p))
    return {"site": True, "instance_id": site().instance, "display_name": site().name,
            "registration": site().registration, **extra}


def password_spaces(db, payload):
    row = identity.password_user(db, payload.get("email", ""), payload.get("password", ""))
    uid = row["id"]
    active = [r[0] for r in db.execute("""SELECT m.tenant_id FROM tenant_memberships m
        JOIN tenants t ON m.tenant_id=t.id WHERE m.user_id=? AND m.status='active'
        AND t.status='active' ORDER BY t.id""", (uid,))]
    return uid, active


def login(request, payload, response):
    _rate(request, "login")
    with transaction() as db:
        consume_pre(db, request)
        uid, active = password_spaces(db, payload)
        tid = payload.get("tenant_id")
        require(tid is None or isinstance(tid, str), 400)
        if tid is None:
            tid = active[0] if len(active) == 1 else ""
        user = _tenant(db, uid, tid) if tid else membership(db, uid, "", restricted=True)
        db.execute("UPDATE users SET last_login_at=? WHERE id=?", (now(), uid))
        result = _rotate(db, response, None, user)
        publish(db, "login", uid, tid)
    return result


def logout(request, response):
    with transaction() as db:
        session = actor(request, db)
        clear_web(db, session.key)
        publish(db, "logout", session.user.user_id, session.user.tenant_id)
    response.delete_cookie(identity.COOKIE, secure=True, httponly=True, samesite="lax", path="/")
    return {"status": "ok"}


def switch(request, tenant_id, response):
    with transaction() as db:
        value = actor(request, db)
        selected = _tenant(db, value.user.user_id, tenant_id)
        result = _rotate(db, response, value, selected)
        publish(db, "switch", selected.user_id, tenant_id)
    return result


def password(request, payload, response):
    _rate(request, "password")
    with transaction() as db:
        p = actor(request, db, web=False)
        user = p.user
        identity.password_user(db, user.email, payload.get("current_password", ""), signing_in=False)
        hashed = _credential(payload.get("new_password"))
        db.execute("UPDATE users SET password_hash=?,updated_at=? WHERE id=?", (hashed, now(), user.user_id))
        invalidate(db, user=user.user_id)
        db.execute("UPDATE site_invites SET status='revoked' WHERE email=? AND status='open'", (user.email,))
        if p.device:
            from .desktop_authorization import renew_changed_password
            data = renew_changed_password(db, p)
        else:
            data = _rotate(db, response, None, user)
        publish(db, "password", user.user_id, user.user_id)
    return data


def admin_create(request, payload):
    with transaction() as db:
        caller = actor(request, db).user
        require(privileged(db, caller) and caller.role in ("owner", "admin"))
        require(not payload.keys() - {"email", "password", "name", "role"}, 400, "不允许指定站内身份")
        role = payload.get("role", "member")
        require(role == "member" or (role == "admin" and caller.role == "owner"))
        email = _email(payload.get("email"))
        uid = _create(db, email, payload.get("name"), payload.get("password"))
        _join(db, caller.tenant_id, uid, role)
        created = _tenant(db, uid, caller.tenant_id)
        publish(db, "create_account", caller.user_id, uid)
    return {"user": auth.serialize_user(created)}


def create_tenant(request, payload):
    name = str(payload.get("name") or "").strip()[:120]
    slug = str(payload.get("tenant_id") or "").strip()
    require(name and re.fullmatch(r"[a-zA-Z0-9_-]{1,96}", slug), 400, "请填写空间名称和标识")
    tid = "t-" + uuid.uuid4().hex
    with transaction() as db:
        user = actor(request, db).user
        require(privileged(db, user))
        try:
            db.execute("INSERT INTO tenants VALUES (?,?,?,'active',?,?)", (tid, name, slug, now(), now()))
        except sqlite3.IntegrityError as exc:
            raise HTTPException(409, "空间标识已被使用") from exc
        _join(db, tid, user.user_id, "owner")
        publish(db, "create_tenant", user.user_id, tid)
    return {"tenant": _summary(user.user_id, tid)}


def _summary(uid, tid):
    return next(item for item in auth.list_user_tenants(uid) if item["tenant_id"] == tid)


def rename(request, tid, payload):
    name = str(payload.get("name") or "").strip()[:120]
    require(name, 400, "请填写空间名称")
    with transaction() as db:
        user = _manager(db, request, tid)
        db.execute("UPDATE tenants SET name=?,updated_at=? WHERE id=?", (name, now(), tid))
        publish(db, "rename", user.user_id, tid)
    return {"tenant": _summary(user.user_id, tid)}


def edit_member(request, tid, uid, payload=None):
    with transaction() as db:
        caller = _manager(db, request, tid)
        target = _tenant(db, uid, tid)
        require(caller.user_id != uid, 409, "请由另一位所有者操作")
        role = payload.get("role") if payload is not None else None
        require(payload is None or (set(payload) == {"role"} and role in ("member", "admin", "owner")), 400)
        if caller.role != "owner":
            require(target.role == "member" and role in (None, "member"))
        if target.role == "owner" and role != "owner":
            owners = db.execute("""SELECT count(*) FROM tenant_memberships m JOIN users u ON u.id=m.user_id
                WHERE m.tenant_id=? AND m.role='owner' AND u.status='active' AND m.status='active'""", (tid,)).fetchone()[0]
            require(owners > 1, 409, "至少保留一名可用的所有者")
        if role == target.role:
            return {"member": auth.serialize_user(target)}
        invalidate(db, tenant=tid, user=uid)
        if role:
            db.execute("UPDATE tenant_memberships SET role=?,updated_at=? WHERE tenant_id=? AND user_id=?",
                       (role, now(), tid, uid))
            result = {"member": auth.serialize_user(_tenant(db, uid, tid))}
        else:
            db.execute("DELETE FROM tenant_memberships WHERE tenant_id=? AND user_id=?", (tid, uid))
            db.execute("INSERT INTO site_removed VALUES (?,?,?)", (tid, uid, now()))
            db.execute("UPDATE site_invites SET status='revoked' WHERE tenant=? AND email=? AND status='open'",
                       (tid, target.email))
            result = {"status": "removed"}
        db.execute("INSERT OR REPLACE INTO site_member_cleanup VALUES (?,?,?)", (tid, uid, int(not role)))
        publish(db, "role" if role else "remove", caller.user_id, tid + "/" + uid)
    return result


@router.post("/api/tenants/{tenant_id}/invitations")
def invite(tenant_id: str, payload: dict, request: Request):
    require(site().registration == "invite")
    with transaction() as db:
        owner = _manager(db, request, tenant_id)
        require(not payload.keys() - {"email", "role", "expires_in", "recover_private"}, 400)
        role = payload.get("role", "member")
        require(role == "member" or (owner.role == "owner" and role == "admin"))
        email = _email(payload.get("email"))
        former = db.execute("""SELECT r.user FROM site_removed r JOIN users u ON u.id=r.user
            WHERE r.tenant=? AND u.email=?""", (tenant_id, email)).fetchone()
        recover = payload.get("recover_private", False)
        if former:
            require(owner.role == "owner" and role == "member" and recover is True,
                    409, "重新加入须由所有者单独确认恢复本人私有资料，原分享与任务授权不会恢复")
            require(not db.execute("SELECT 1 FROM site_member_cleanup WHERE tenant=? AND user=?",
                                   (tenant_id, former[0])).fetchone(), 409, "原权限清理尚未完成")
        else:
            require(recover is False, 400, "不能指定恢复其他成员的资料")
        seconds = payload.get("expires_in", 86400)
        require(type(seconds) is int and 60 <= seconds <= 604800, 400, "邀请有效期应为 1 分钟到 7 天")
        token, iid = secret(), uuid.uuid4().hex
        expiry = now() + seconds
        db.execute("""INSERT INTO site_invites VALUES (?,?,?,?,?,?,?,'open',NULL,NULL,?,?)""",
                   (iid, fingerprint("invite", token), tenant_id, email, owner.user_id, role, expiry, now(), int(recover)))
        publish(db, "invite", owner.user_id, iid)
    return {"id": iid, "invitation": token, "expires_at": expiry}


@router.get("/api/tenants/{tenant_id}/invitations")
def outstanding(tenant_id: str, request: Request):
    site()
    with auth._connect() as db:
        _manager(db, request, tenant_id)
        return {"invitations": [dict(r) for r in db.execute(
            """SELECT id,email,role,expires FROM site_invites WHERE tenant=? AND status='open'
            AND expires>? ORDER BY created DESC""", (tenant_id, now()))]}


@router.delete("/api/tenants/{tenant_id}/invitations/{invitation_id}")
def cancel(tenant_id: str, invitation_id: str, request: Request):
    site()
    with transaction() as db:
        owner = _manager(db, request, tenant_id)
        require(db.execute("""UPDATE site_invites SET status='revoked'
            WHERE id=? AND status='open' AND tenant=?""", (invitation_id, tenant_id)).rowcount, 404)
        publish(db, "revoke_invite", owner.user_id, invitation_id)
    return {"status": "revoked"}


def accept_invite(db, payload, session=None):
    """Single transaction for the invited address, membership and one-use token."""
    require(site().registration == "invite")
    raw = payload.get("invitation")
    request_id = payload.get("request_id")
    require(isinstance(raw, str) and isinstance(request_id, str)
            and re.fullmatch(r"[A-Za-z0-9_-]{16,128}", request_id), 400, "请核对邀请和请求编号")
    entry = db.execute("SELECT * FROM site_invites WHERE token=?", (fingerprint("invite", raw),)).fetchone()
    if session:
        user = session.check(db)
        uid, email = user.user_id, user.email
        require(not payload.keys() - {"invitation", "request_id", "recover_private"}, 400)
        if (entry and entry["status"] == "consumed" and entry["request_id"] == request_id
                and entry["subject"] == uid and membership(db, uid, entry["tenant"])):
            return _tenant(db, uid, entry["tenant"]), None
    else:
        require(not payload.keys() - {"invitation", "request_id", "email", "name", "password"}, 400)
        email = _email(payload.get("email"))
    require(entry and entry["status"] == "open" and entry["expires"] > now()
            and entry["email"] == email, 403, "邀请无效，请核对站点、收件人和有效期")
    tid = entry["tenant"]
    issuer = membership(db, entry["issuer"], tid)
    require(issuer and issuer.role in ("owner", "admin") and
            (entry["role"] == "member" or issuer.role == "owner"))
    if not session:
        require(not db.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone(),
                409, "请尝试使用本站账号登录后再接受邀请")
        uid = _create(db, email, payload.get("name"), payload.get("password"))
    if entry["recover_private"]:
        require(session and issuer.role == "owner" and payload.get("recover_private") is True,
                409, "请确认恢复本人在此空间的私有资料，旧分享及任务授权不恢复")
        require(not db.execute("SELECT 1 FROM site_member_cleanup WHERE tenant=? AND user=?",
                               (tid, uid)).fetchone(), 409, "原权限清理尚未完成")
        require(db.execute("DELETE FROM site_removed WHERE tenant=? AND user=?", (tid, uid)).rowcount,
                409, "恢复邀请已过期")
        invalidate(db, tenant=tid, user=uid)
    old = auth._tenant_membership(db, tid, uid)
    if old:
        require(old["membership_status"] == "active")
    else:
        _join(db, tid, uid, entry["role"])
    member = _tenant(db, uid, tid)
    changed = db.execute("""UPDATE site_invites SET status='consumed',request_id=?,subject=?
                            WHERE id=? AND status='open' AND expires>?""",
                         (request_id, uid, entry["id"], now()))
    require(changed.rowcount == 1, 409, "邀请已失效")
    return member, entry["id"]


@router.post("/api/invitations/accept")
def accept(payload: dict, request: Request, response: Response):
    require(site().registration == "invite")
    _rate(request, "accept")
    with transaction() as db:
        session = getattr(request.state, "site_principal", None)
        if not session:
            consume_pre(db, request)
        member, invitation = accept_invite(db, payload, session)
        if invitation is None:
            return {"status": "accepted", "tenant_id": member.tenant_id}
        result = _rotate(db, response, session, member)
        publish(db, "accept", member.user_id, invitation)
    return {"status": "accepted", "tenant_id": member.tenant_id, **result}


@router.post("/api/registration/start")
@router.post("/api/registration/complete")
@router.post("/api/auth/recovery")
@router.post("/api/auth/reset")
def unavailable():
    raise HTTPException(403, "本站未开放此操作，请联系部署管理员")
