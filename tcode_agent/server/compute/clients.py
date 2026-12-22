"""Revocable, site-local delegation. A client is neither a device nor a Web session."""
from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request
from pydantic import Field

from ...protocol.compute import Key
from ...protocol.inference import Strict
from .. import auth, site_identity as identity
from ..server_discovery import site
from ..site_identity import require
from .catalog import Catalog, Rejected

ROOT = "/api/v1/integrations"
MCP = "/api/v1/mcp"
router = APIRouter()


class Grant(Strict):
    name: str = Field(min_length=1, max_length=60)
    targets: list[Key] = Field(min_length=1, max_length=32)
    permissions: list[Literal["submit", "files", "cancel"]] = Field(max_length=3)
    days: int = Field(ge=1, le=30)


@dataclass(frozen=True)
class Client(identity.Principal):
    client_id: str = ""
    permissions: tuple[str, ...] = ()
    targets: tuple[str, ...] = ()

    def valid(self, db=None):
        if db is None:
            with auth._connect() as conn:
                return self.valid(conn)
        return _resolve(db, self.key) == self

    def allows(self, target):
        return (_eligible(target) and target.info["target_id"] in self.targets
                and (not target.storage_required or "files" in self.permissions))

    def can_read(self, row, target):
        return (self.allows(target) and json.loads(row["approved_spec_ref"]).get("client_id") == self.client_id)


def _eligible(target):
    # Existing desktop grants alone do not opt a deployment into a new API.
    return target.info["external"] and target.config.get("integrations") is True


def _resolve(db, token_hash):
    identity.verify_db(db)
    row = db.execute("SELECT * FROM site_clients WHERE token=? AND revoked IS NULL AND expires>?",
                     (token_hash, identity.now())).fetchone()
    if row:
        user = identity.membership(db, row["user"], row["tenant"])
        if user and row["version"] == identity.version(db, row["id"], user):
            return Client(user, token_hash, row["version"], "client-" + row["id"], row["id"],
                          tuple(json.loads(row["permissions"])), tuple(json.loads(row["targets"])))
    return None


def identify(raw):
    require(re.fullmatch(r"tc1\.[A-Za-z0-9_-]{43}", raw), 401)
    with auth._connect() as db:
        value = _resolve(db, identity.fingerprint("client", raw))
    require(value, 401)
    return value


def check_dispatch(client_id, scope, target):
    """Rotation preserves an approved task. Revocation fences a new dispatch."""
    with auth._connect() as db:
        row = db.execute("SELECT token FROM site_clients WHERE id=?", (client_id,)).fetchone()
        client = row and row[0] and _resolve(db, row[0])
        require(client and (site().instance, client.user.tenant_id, client.user.user_id) == scope
                and "submit" in client.permissions and client.allows(target))


def _expose(row):
    return dict(id=row["id"], name=row["name"], expires=row["expires"],
                targets=json.loads(row["targets"]), permissions=json.loads(row["permissions"]))


@router.get(ROOT, include_in_schema=False)
def index(request: Request):
    principal = identity.actor(request)
    u = principal.user
    with auth._connect() as db:
        rows = db.execute("""SELECT * FROM site_clients WHERE tenant=? AND user=? AND revoked IS NULL
                             AND expires>? ORDER BY rowid DESC""", (u.tenant_id, u.user_id, identity.now()))
        selected = [_expose(row) for row in rows if row["version"] == identity.version(db, row["id"], u)]
    scope = (site().instance, u.tenant_id, u.user_id)
    try:
        available = [dict(id=t.info["target_id"], label=t.info["label"], files=t.storage_required,
                          cancel="cancel" in t.info["actions"])
                     for t in Catalog().entries.values() if _eligible(t) and t.permits(scope, True)]
    except (Rejected, OSError):
        available = []
    return {"clients": selected, "targets": available, "endpoint": site().origin + MCP}


def _targets(u, targets, permissions):
    try:
        catalog = Catalog()
        for name in targets:
            target = catalog.get(name, (site().instance, u.tenant_id, u.user_id), True)
            require(_eligible(target), 403, "该工具未开放第三方访问")
            require(not target.storage_required or "files" in permissions, 422, "该工具需要独立文件授权")
    except (KeyError, Rejected):
        raise HTTPException(403, "工具未获准开放") from None


@router.post(ROOT, include_in_schema=False)
def issue(request: Request, grant: Grant):
    require(grant.name.isprintable() and grant.name.strip() and len(set(grant.targets)) == len(grant.targets)
            and len(set(grant.permissions)) == len(grant.permissions), 422)
    token, key = "tc1." + identity.secret(), uuid4().hex
    with identity.transaction() as db:
        u = identity.actor(request, db).user
        _targets(u, grant.targets, grant.permissions)
        now = int(identity.now())
        require(db.execute("""SELECT count(*) FROM site_clients WHERE tenant=? AND user=?
                 AND revoked IS NULL AND expires>?""", (u.tenant_id, u.user_id, now)).fetchone()[0] < 32, 429)
        db.execute("INSERT INTO site_clients VALUES (?,?,?,?,?,?,?,?,?,NULL)",
                   (key, u.tenant_id, u.user_id, grant.name.strip(), identity.fingerprint("client", token),
                    identity.version(db, key, u), json.dumps(grant.targets), json.dumps(grant.permissions),
                    now + 86400 * grant.days))
        identity.publish(db, "client-issued", u.user_id, key)
    return dict(id=key, token=token, endpoint=site().origin + MCP)


@router.delete(ROOT + "/{key}", include_in_schema=False)
@router.post(ROOT + "/{key}/rotate", include_in_schema=False)
def change(request: Request, key: str):
    with identity.transaction() as db:
        u = identity.actor(request, db).user
        row = db.execute("SELECT * FROM site_clients WHERE id=? AND tenant=? AND user=?",
                         (key, u.tenant_id, u.user_id)).fetchone()
        require(row, 404)
        if request.method == "DELETE":
            if row["revoked"] is None:
                db.execute("UPDATE site_clients SET token=NULL,revoked=? WHERE id=?", (int(identity.now()), key))
                identity.publish(db, "client-revoked", u.user_id, key)
            return {"revoked": True}
        require(row["revoked"] is None and row["expires"] > identity.now()
                and row["version"] == identity.version(db, key, u), 403)
        _targets(u, json.loads(row["targets"]), json.loads(row["permissions"]))
        token = "tc1." + identity.secret()
        db.execute("UPDATE site_clients SET token=? WHERE id=?", (identity.fingerprint("client", token), key))
        identity.publish(db, "client-rotated", u.user_id, key)
    return dict(id=key, token=token, endpoint=site().origin + MCP)


def validate_object(client, transfer, binding):
    """Client tokens can only read their own uploads and credited job outputs."""
    from tcode_artifacts.space import require as permitted
    if not transfer["job"]:
        permitted(transfer["channel"] == binding, 403, "input_denied")
        return
    from ...maintenance.runtime import current
    from .storage import JOIN
    service = getattr(current(), "compute", None)
    permitted(service and service.enabled, 403)
    u = client.user
    with service.store.open() as db:
        row = db.execute(JOIN + """WHERE r.instance_id=? AND r.tenant_id=? AND r.user_id=?
                       AND json_extract(r.approved_spec_ref,'$.grant.id')=?""",
                         (site().instance, u.tenant_id, u.user_id, transfer["job"])).fetchone()
        permitted(row and row["publication_state"] == "published" and row["result_ref"]
                  and json.loads(row["result_ref"]).get("publication") == transfer["id"], 403, "input_denied")
        try:
            current_row = service.read(db, client, row["execution_id"])
            permitted(current_row["protected"], 403)
        except Rejected:
            permitted(False, 403, "input_denied")
