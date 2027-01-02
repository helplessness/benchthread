"""Bind to a verified local member. External profile fields never create site authority."""
from __future__ import annotations

from base64 import urlsafe_b64encode
from hashlib import sha256
import json
from urllib.parse import urlencode

from fastapi import APIRouter, Request, Response
from fastapi.responses import HTMLResponse

from . import site_identity as identity
from . import resource_access, web_inference
from .external_provider import Grant, PREFIX, PROOF, provider
from .server_discovery import site
from .site_identity import fingerprint, now, require, secret, transaction

router = APIRouter(prefix=PREFIX, include_in_schema=False)
router.include_router(resource_access.router)
router.include_router(web_inference.router)
FLOW = "__Host-tcode_identity"
LINKS = """CREATE TABLE IF NOT EXISTS site_external_links(
    link_id TEXT PRIMARY KEY, issuer TEXT NOT NULL, subject TEXT NOT NULL, audience TEXT NOT NULL,
    tenant_id TEXT NOT NULL, user_id TEXT NOT NULL, UNIQUE(issuer,subject,audience),
    UNIQUE(audience,tenant_id,user_id))"""
GRANTS = """CREATE TABLE IF NOT EXISTS site_external_grants(
    session_key TEXT PRIMARY KEY, link_id TEXT NOT NULL, grant_id TEXT NOT NULL UNIQUE, expires_at INTEGER NOT NULL)"""


def _source():
    value = provider()
    require(value, 404, "未启用外部账号")
    return value


def _local(db, p, source):
    return db.execute("""SELECT * FROM site_external_links WHERE audience=? AND tenant_id=?
                         AND user_id=? AND issuer=?""",
                      (site().instance, p.user.tenant_id, p.user.user_id, source.issuer)).fetchone()


def account_context(db, principal):
    source = provider()
    if not source:
        return {}
    linked = False
    if principal and db.execute("SELECT 1 FROM sqlite_master WHERE name='site_external_links'").fetchone():
        linked = bool(_local(db, principal, source))
    optional = {"resources": True} if resource_access.enabled() else {}
    if principal and identity.cloud_session(principal):
        optional["cloud_workspace"] = True
    return {"external_identity": {"issuer": source.issuer, "linked": linked, **optional,
                                  "external_session": bool(principal and principal.external)}}


def _actor(request, db, *, login):
    p = getattr(request.state, "site_principal", None)
    if login:
        require(not p, 409, "请先退出当前账号")
        pre = fingerprint("pre", request.cookies.get(identity.PRE_COOKIE, ""))
        require(db.execute("SELECT 1 FROM site_ephemeral WHERE purpose='pre' AND id=? AND expires>?",
                           (pre, now())).fetchone(), 403, "登录页面已失效，请刷新")
        return pre, ""
    p = identity.actor(request, db)
    require(p.user.tenant_id and not p.workspace_device and not p.external)
    return p.key, p.context


def _proof(source, state, nonce, verifier, context):
    return fingerprint("external-flow", json.dumps(
        [source.issuer, source.redirect, site().instance, state, nonce, verifier, context]))


def _reauth(request, db, password):
    p = identity.actor(request, db)
    require(not p.workspace_device and not p.external and p.user.tenant_id)
    checked = identity.password_user(db, p.user.email, password, signing_in=False)
    require(checked["id"] == p.user.user_id)
    return p


@router.post("/start")
def start(request: Request, response: Response, payload: dict):
    source = _source()
    intent = payload.get("intent")
    require(intent in ("link", "login") and set(payload) == (
        {"intent", "password"} if intent == "link" else {"intent"}), 400)
    identity.throttle("external:" + request.state.site_source)
    state, nonce, verifier = secret(), secret(), secret()
    with transaction() as db:
        key, context = _actor(request, db, login=intent == "login")
        if intent == "link":
            _reauth(request, db, payload["password"])
        db.execute(LINKS)
        db.execute(GRANTS)
        cleanup_grants(db)
        db.execute("DELETE FROM site_ephemeral WHERE session=? AND purpose LIKE 'external.%'", (key,))
        db.execute("INSERT INTO site_ephemeral VALUES (?,?,?,?)",
                   (_proof(source, state, nonce, verifier, context), "external." + intent, key, now() + 300))
    response.set_cookie(FLOW, nonce + "." + verifier, max_age=300, httponly=True, secure=True,
                        path="/", samesite="lax")
    params = dict(client_id=site().instance, redirect_uri=source.redirect, state=state, nonce=nonce,
                  intent=intent, code_challenge_method="S256",
                  code_challenge=urlsafe_b64encode(sha256(verifier.encode()).digest()).decode().rstrip("="))
    return {"authorize": source.issuer + "/authorize?" + urlencode(params)}


def _consume(request, payload, source):
    require(set(payload) in ({"state", "issuer", "code"}, {"state", "issuer", "cancel"})
            and payload["issuer"] == source.issuer and isinstance(payload["state"], str)
            and PROOF.fullmatch(payload["state"]), 400, "授权响应无效")
    nonce, _, verifier = request.cookies.get(FLOW, "").partition(".")
    require(PROOF.fullmatch(nonce) and PROOF.fullmatch(verifier), 403, "请在发起授权的浏览器中继续")
    login = not getattr(request.state, "site_principal", None)
    intent = "login" if login else "link"
    with transaction() as db:
        key, context = _actor(request, db, login=login)
        used = db.execute("""DELETE FROM site_ephemeral WHERE id=? AND purpose=? AND session=? AND expires>?""",
                          (_proof(source, payload["state"], nonce, verifier, context), "external." + intent,
                           key, now())).rowcount
        require(used, 403, "本次授权已失效，请重新开始")
        target = {}
        if not login:
            user = identity.actor(request, db).user
            target = {"user_id": user.user_id, "tenant_id": user.tenant_id}
    return intent, nonce, verifier, target


def _remove(db, link_id):
    db.execute("DELETE FROM auth_sessions WHERE id IN (SELECT session_key FROM site_external_grants WHERE link_id=?)",
               (link_id,))
    db.execute("DELETE FROM site_external_grants WHERE link_id=?", (link_id,))
    db.execute("DELETE FROM site_external_links WHERE link_id=?", (link_id,))


def cleanup_grants(db):
    db.execute("""DELETE FROM site_external_grants WHERE expires_at<=? OR
                  (session_key NOT IN (SELECT id FROM auth_sessions) AND session_key NOT IN
                   (SELECT 'resource.'||id FROM site_devices WHERE revoked IS NULL AND access LIKE 'resource.%'
                    UNION ALL SELECT 'cloud.'||id FROM site_devices WHERE revoked IS NULL AND access LIKE 'cloud.%'))""",
               (now(),))


def verify_link(db, grant, *, verified_member=None):
    """Only a fresh proof of local credentials may update the issuer mapping."""
    uid, tid = grant.user_id, grant.tenant_id
    user = identity.membership(db, uid, tid)
    require(user, 403, "本站成员资格已失效")
    match = (grant.link_id, grant.issuer, grant.subject, grant.audience, tid, uid)
    if verified_member:
        require((uid, tid) == verified_member)
        previous = db.execute("""SELECT link_id FROM site_external_links WHERE audience=?
            AND ((tenant_id=? AND user_id=?) OR (issuer=? AND subject=?))""",
            (grant.audience, tid, uid, grant.issuer, grant.subject)).fetchall()
        for old in previous:
            if old[0] != grant.link_id:
                _remove(db, old[0])
        db.execute("INSERT OR IGNORE INTO site_external_links VALUES (?,?,?,?,?,?)", match)
    require(db.execute("""SELECT 1 FROM site_external_links WHERE link_id=? AND issuer=? AND subject=?
                        AND audience=? AND tenant_id=? AND user_id=?""", match).fetchone(),
            403, "该账号尚未关联本站成员，请先用本站密码登录")
    return user


@router.post("/complete")
def complete(request: Request, response: Response, payload: dict):
    source = _source()
    intent, nonce, verifier, target = _consume(request, payload, source)
    response.delete_cookie(FLOW, secure=True, httponly=True, samesite="lax", path="/")
    if payload.get("cancel") is True:
        return {"cancelled": True}
    code = payload.get("code")
    require(isinstance(code, str) and PROOF.fullmatch(code), 400, "无效授权码")
    # The one-use state has committed before calling the issuer. A lost response
    # is resolved by a fresh authorization, never by guessing a local identity.
    incoming = source.request("exchange", intent=intent, state=payload["state"], code=code,
                              nonce=nonce, code_verifier=verifier, redirect_uri=source.redirect, **target)
    require(incoming.get("intent") == intent and incoming.get("nonce") == nonce, 403, "本次授权不匹配")
    grant = Grant.validate(incoming, source)
    with transaction() as db:
        require(provider() == source, 409, "身份配置已变化")
        verified = None
        if intent == "link":
            p = identity.actor(request, db)
            verified = p.user.user_id, p.user.tenant_id
        user = verify_link(db, grant, verified_member=verified)
        if intent == "login":
            identity.consume_pre(db, request)
            raw = identity.issue_web(db, user, grant=grant)
            result = identity.authenticated(db, response, raw)
        else:
            result = {"linked": True}
        identity.publish(db, "external." + intent, user.user_id, grant.link_id)
        return result


@router.post("/unlink")
def unlink(request: Request, payload: dict):
    source = _source()
    require(set(payload) == {"password"}, 400)
    identity.throttle("external:" + request.state.site_source)
    with transaction() as db:
        p = _reauth(request, db, payload["password"])
        db.execute(LINKS)
        row = _local(db, p, source)
        require(row, 404, "尚未关联外部账号")
    result = source.request("revoke", link_id=row["link_id"], user_id=row["user_id"], tenant_id=row["tenant_id"])
    require(result.get("revoked") is True, 503, "尚未收到解除确认")
    with transaction() as db:
        require(provider() == source, 409, "身份配置已变化")
        identity.actor(request, db)
        _remove(db, row["link_id"])
        identity.publish(db, "external.unlink", p.user.user_id, row["link_id"])
    return {"linked": False}


@router.get("/callback")
def callback():
    _source()
    # Receive the short-lived result in the fragment, outside query strings,
    # server access logs and referrers. Only the station can redeem it.
    return HTMLResponse("""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>返回工作台</title><style>
body{margin:12vh auto;padding:24px;max-width:32rem;font:16px/1.65 system-ui;color:#192e40}
a{color:#006b70}p{overflow-wrap:anywhere}</style>
<main><h1>返回工作台</h1><p role="status">正在核对本次授权…</p><a href="/">返回本站</a></main>
<script>
(async () => {
  const params = new URLSearchParams(location.hash.slice(1))
  history.replaceState(null, '', location.pathname)
  try {
    const expected = params.has('cancel') ? 'cancel' : 'code'
    if (params.size !== 3 || !['state','issuer',expected].every(k => params.getAll(k).length === 1) ||
        (expected === 'cancel' && params.get('cancel') !== '1')) throw Error('授权响应无效，请重新开始。')
    const ctx = await (await fetch('/api/auth/context', {cache:'no-store'})).json()
    const headers = {'Content-Type':'application/json', 'X-TCode-CSRF':ctx.csrf_token}
    if (ctx.user) headers['X-TCode-Context-Version'] = ctx.user.context_version
    const body = {state:params.get('state'), issuer:params.get('issuer')}
    if (params.get('cancel') === '1') body.cancel = true
    else body.code = params.get('code')
    const res = await fetch('/api/auth/external/complete', {method:'POST', headers,
      body:JSON.stringify(body), redirect:'error', cache:'no-store'})
    if (!res.ok) {
      const error = await res.json()
      throw Error(typeof error.detail === 'string' ? error.detail : '授权未完成，请从本站重新开始。')
    }
    if (!body.cancel && typeof BroadcastChannel !== 'undefined') {
      const channel = new BroadcastChannel('tcode-site-identity')
      channel.postMessage('changed')
      channel.close()
    }
    location.replace('/')
  } catch (error) {
    document.querySelector('p').textContent = error.message || '未能连接本站，请稍后重试。'
  }
})()
</script></html>""")
