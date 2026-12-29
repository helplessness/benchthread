"""A member's private files on this deployment. No shared credential fallback."""
from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request

from ..artifact_sdk import sdk
from ..maintenance.runtime import current
from . import auth, site_identity as identity
from .server_discovery import configured, site
from .site_identity import require

ROOT = "/api/v1/space/"
router = APIRouter()
_INIT = threading.Lock()
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_DEVICE = frozenset({"open", "list", "stat", "read", "verify", "reserve", "part", "seal",
                     "receipt", "abandon", "delete"})
_WORKER = frozenset({"exchange", "renew", "open", "job", "stat", "read", "verify", "part", "finish", "complete", "seal", "receipt", "revoke"})


def accepts(path, method, *, worker=False):
    return method == "POST" and path.startswith(ROOT) and path[len(ROOT):] in (_WORKER if worker else _DEVICE)


def _service():
    service = os.environ.get("TCODE_SITE_FILES", "")
    require(configured() and _NAME.fullmatch(service), 404, "本站未启用个人文件")
    try:
        sdk()
    except ImportError:
        raise HTTPException(503, "本站文件组件不可用") from None
    return service


def _repo(service):
    from tcode_artifacts.server import DEFAULT_FILE_LIMIT, DEFAULT_STORE_LIMIT
    from tcode_artifacts.space_http import Repository

    control = current()
    require(control and control.lease and control.state["admission"] == "normal", 503)
    with _INIT:
        cached = getattr(control, "file_space", None)
        if cached:
            require(cached.service_id == service, 503)
            return cached
        path = control.root / ".tcode/site-files"
        require(path.resolve() == path, 503)
        with auth._connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS site_file_identity (
                        singleton INTEGER PRIMARY KEY CHECK (singleton=1), service TEXT NOT NULL,
                        instance TEXT NOT NULL)""")
            known = db.execute("SELECT service,instance FROM site_file_identity WHERE singleton=1").fetchone()
            if known:
                require(tuple(known) == (service, site().instance) and (path / ".file-service").is_file()
                        and (path / "service/artifacts.sqlite3").is_file(),
                        503, "请核对原文件服务和数据目录")
            else:
                require(not path.exists(), 503, "请先核对原文件目录")
            repo = Repository(path, service, DEFAULT_FILE_LIMIT, DEFAULT_STORE_LIMIT)
            if not known:
                db.execute("INSERT INTO site_file_identity VALUES (1,?,?)", (service, site().instance))
                db.commit()
        control.file_space = repo
        return repo


def _policy(tenant, user):
    """Optional operator file, re-read for each segment. Missing a configured policy denies access."""
    raw = os.environ.get("TCODE_SITE_FILE_POLICY")
    if not raw:
        return "owner", "1"
    path = Path(raw)
    require(path.is_absolute() and not path.is_symlink() and path.is_file() and path.stat().st_size <= 512_000,
            503, "请核对本站文件策略")
    data = json.loads(path.read_bytes())
    require(isinstance(data, dict) and isinstance(data.get(tenant, {}), dict), 503)
    entry = data.get(tenant, {}).get(user, {})
    require(isinstance(entry, dict), 503)
    mode, revision = entry.get("access"), entry.get("revision")
    require(mode in ("list", "read", "owner") and isinstance(revision, str)
            and _NAME.fullmatch(revision), 403, "本站未授予个人文件权限")
    return mode, revision


def _authority(service, tenant, user, principal, *, observe=False):
    """Bind transfers to the observed permission epoch, including a denied interval."""
    from tcode_artifacts.space import fingerprint
    require(service == _service(), 409)
    failure = None
    with auth._connect() as db:
        if principal:
            principal.check(db)
        require(identity.membership(db, user, tenant), 403)
        try:
            mode, revision = _policy(tenant, user)
        except (OSError, ValueError, HTTPException) as exc:
            failure = exc
            mode, revision = "unavailable", ""
        # Replacing the policy with a prior version must not revive old tickets.
        # This is file-local. Login sessions and other members are unaffected.
        if observe:
            known = db.execute("SELECT service,instance FROM site_file_identity WHERE singleton=1").fetchone()
            require(known and tuple(known) == (service, site().instance), 503)
        else:
            db.execute("""CREATE TABLE IF NOT EXISTS site_file_permissions (
                tenant TEXT, user TEXT, policy TEXT NOT NULL, epoch TEXT NOT NULL,
                PRIMARY KEY (tenant, user))""")
        row = db.execute("SELECT policy,epoch FROM site_file_permissions WHERE tenant=? AND user=?",
                         (tenant, user)).fetchone()
        policy = fingerprint(mode, revision, bool(os.getenv("TCODE_SITE_FILE_POLICY")))
        if not row or row[0] != policy:
            require(not observe, 403)
            epoch = secrets.token_hex(16)
            db.execute("INSERT OR REPLACE INTO site_file_permissions VALUES (?,?,?,?)",
                       (tenant, user, policy, epoch))
        else:
            epoch = row[1]
        version = fingerprint(site().origin, site().instance, tenant, user, service, epoch,
                              identity.generation(db, tenant, ""), identity.generation(db, tenant, user),
                              identity.generation(db, "", user))
    # Commit the denial before propagating the error.
    if failure:
        raise failure
    return mode, version


def _resolve(principal, token="", *, scheduler=False, task_owner=None, listing=False):
    service = _service()
    from tcode_artifacts.space import ACTIONS, PERSONAL, Problem, fingerprint
    from tcode_artifacts.space_access import Access
    from tcode_artifacts.space_http import worker_owner
    issuer = site()
    if token:
        owner = worker_owner(token)
        require(owner, 403)
        repo = _repo(service)
        tenant, user = json.loads(repo.context(owner))
    elif task_owner:
        require(scheduler and not principal, 403)
        tenant, user = task_owner
        owner = fingerprint(issuer.instance, tenant, user)
    else:
        require(principal and principal.user.tenant_id, 403)
        tenant, user = principal.user.tenant_id, principal.user.user_id
        owner = fingerprint(issuer.instance, tenant, user)
    require(owner == fingerprint(issuer.instance, tenant, user), 403)
    mode, auth_version = _authority(service, tenant, user, principal)
    if token or scheduler:
        require(mode == "owner", 403)
    if not token:
        repo = _repo(service)
    scope = fingerprint(issuer.origin, issuer.instance, tenant, user, service)
    context = json.dumps([tenant, user], separators=(",", ":"))
    store = repo.store(owner, context, create=not token)
    rights = {"open", "list", "stat"}
    if mode == "read":
        rights.update(("read", "verify"))
    if mode == "owner":
        rights = ACTIONS if scheduler else PERSONAL

    def check():
        require(_authority(service, tenant, user, principal) == (mode, auth_version), 403, "文件授权已变化")

    # A restored desktop page has a new CSRF key but is still the same login.
    # Scope its transfers to that device, separately from native transfers.
    if token or task_owner:
        channel = "job"
    elif getattr(principal, "workspace_device", ""):
        channel = "studio:" + principal.workspace_device
    else:
        channel = principal.device or principal.key
    def check_job(execution, job):
        from .compute.worker import guard
        guard((issuer.instance, tenant, user), execution, job)

    from .compute.clients import Client
    limit = isinstance(principal, Client)
    if limit:
        require("files" in principal.permissions)
        if not scheduler:
            rights = rights - {"list", "delete"}
            if "submit" not in principal.permissions:
                rights = rights & {"open", "stat", "read", "verify", "receipt"}

    def check_object(row, binding):
        if not row["job"] and row["channel"] != binding:
            raise Problem(403, "input_denied")

    # Validate the catalog once per list page. Never carry a snapshot across
    # requests, or reuse it across the pre/post checks on a file read.
    page_catalog = None

    def check_publication(execution, transfer, ref):
        nonlocal page_catalog
        from .compute.catalog import Catalog, Rejected
        if not re.fullmatch("exec-[0-9a-f]{32}", execution):
            # Non-station SDK jobs belong to the personal namespace only.
            if limit:
                raise Problem(403, "input_denied")
            return
        station = getattr(current(), "compute", None)
        try:
            if not station or not station.enabled:
                raise Rejected(404)
            if listing and page_catalog is None:
                page_catalog = Catalog()
            station.check_publication((issuer.instance, tenant, user), principal, execution,
                                      transfer, ref, auth_version, catalog=page_catalog)
        except Rejected as exc:
            if exc.status >= 500:
                raise Problem(503, "storage_unavailable") from None
            if limit:
                raise Problem(403, "input_denied") from None
            raise Problem(404, "object_unavailable") from None

    access_type = Access
    if token:
        from .compute.worker import worker_access

        access_type = worker_access(Access)
    return access_type(
        store, scope=scope, authority=auth_version, channel=channel, check=check,
        permissions=rights, worker=token, check_job=check_job if token else None,
        check_object=check_object if limit else None, check_publication=check_publication,
    )


def local_task(principal):
    """For a trusted submitter only. Neither browser nor device can mint task tokens."""
    return _resolve(principal, scheduler=True)


def background_task(tenant, user):
    """Trusted site supervisor only. Recheck membership and file policy independently of login."""
    return _resolve(None, scheduler=True, task_owner=(tenant, user))


def _output_binding(principal, task_owner=None):
    service = _service()
    from tcode_artifacts.space import fingerprint
    issuer = site()
    if principal is None:
        require(task_owner is not None, 403)
        tenant, user = task_owner
    else:
        tenant, user = principal.user.tenant_id, principal.user.user_id
    mode, epoch = _authority(service, tenant, user, principal, observe=True)
    require(mode == "owner", 403)
    scope = fingerprint(issuer.origin, issuer.instance, tenant, user, service)
    owner = fingerprint(issuer.instance, tenant, user)
    context = json.dumps([tenant, user], separators=(",", ":"))
    return current().root / ".tcode/site-files", service, owner, context, scope, epoch


def _inspect_output(binding, grant, publication):
    from tcode_artifacts.space import Problem
    from tcode_artifacts.space_http import observed_publication

    root, service, owner, context, scope, epoch = binding
    require(service == grant["service"] and epoch == grant["authority"] and scope == grant["scope"], 403)
    try:
        return observed_publication(root, service, owner, context, scope, grant["id"], epoch, publication)
    except Problem:
        raise HTTPException(404) from None


def inspect_output(principal, grant, publication, *, task_owner=None):
    """Inspect a sealed receipt for the caller or the dispatcher's recorded owner."""
    return _inspect_output(_output_binding(principal, task_owner), grant, publication)


@contextmanager
def publication_page(principal):
    """Share identity work within one read, never grants, receipts or file contents."""
    binding = None

    def inspect(grant, publication):
        nonlocal binding
        if binding is None:
            binding = _output_binding(principal)
        return _inspect_output(binding, grant, publication)

    yield inspect
    # Discard the full page if access changed during receipt validation.
    if binding is not None:
        require(_output_binding(principal) == binding, 403)


def published_output(principal, job):
    from ..artifact_delivery import publication
    return publication(local_task(principal), job=job, issuer=site(), tenant=principal.user.tenant_id,
                       user=principal.user.user_id)


def preflight(scope, principal):
    from starlette.datastructures import Headers

    _service()
    from tcode_artifacts.space import parse_header, Problem
    headers = Headers(scope=scope)
    try:
        access = _resolve(principal, scope["state"].get("file_worker", ""))
        access.invoke("part", parse_header(headers.get("x-artifact-part", "")), preview=True)
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
        raise HTTPException(503, "文件服务不可用") from None
    except Problem as exc:
        raise HTTPException(exc.status, str(exc)) from None


@router.post(ROOT + "{action}", include_in_schema=False)
async def files(action: str, request: Request):
    _service()
    from tcode_artifacts.space_http import respond
    token = getattr(request.state, "file_worker", "")
    require(accepts(request.url.path, request.method, worker=bool(token)), 403)
    if token and action == "renew":
        from .compute.worker import renew
        return await renew(request, token)
    principal = None if token else identity.actor(request, web=False)
    exchange = None
    if token and action in ("open", "exchange") and os.getenv("TCODE_SITE_EXCHANGE_ID"):
        from tcode_artifacts.exchange import Exchange
        from tcode_artifacts.space import Problem
        try:
            exchange = Exchange(_service(), os.environ["TCODE_SITE_EXCHANGE_ID"],
                                Path(os.environ["TCODE_SITE_EXCHANGE_ROOT"]))
        except (Problem, KeyError, ValueError):
            raise HTTPException(503, "站内文件挂载配置无效") from None
    response = await respond(request, action, lambda: _resolve(principal, token, listing=action == "list"),
                             exchange=exchange)
    if token and action == "seal" and response.status_code == 200:
        station = getattr(current(), "compute", None)
        if station is not None:
            station.publication_changed()
    return response
