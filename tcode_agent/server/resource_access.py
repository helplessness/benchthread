"""Optional site resource restrictions. A local role or a link alone conveys no rights.

Only deployment-selected targets and a separate, non-chat model export participate.
Never send prompts, parameters, files, endpoints or device credentials to an issuer.
"""

from __future__ import annotations

import asyncio
from contextlib import nullcontext
from dataclasses import dataclass
import os
from pathlib import Path
import re
from typing import Literal, get_args

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import Field, ValidationError

from ..protocol.inference import ID, SHA, ReasoningEffort, ReasoningPolicy, Strict, decode, digest
from . import auth, site_identity as identity
from .external_provider import Grant, provider, resolve_grant
from .server_discovery import site
from .site_identity import now, require

router = APIRouter(prefix="/resources", include_in_schema=False)
POLICY = "TCODE_SITE_RESOURCE_POLICY"
INVALID = "本站资源策略暂不可用"
CHANGED = "资源目录已变化，请刷新后重新选择"
DENIED = "请使用关联账号登录并确认本站资源授权"
DEVICES = """CREATE TABLE IF NOT EXISTS site_resource_devices(
 device TEXT PRIMARY KEY, session_key TEXT NOT NULL, grant_id TEXT NOT NULL)"""
REFERENCES = """CREATE TABLE IF NOT EXISTS site_inference_catalog(
 tenant TEXT NOT NULL, user TEXT NOT NULL, id TEXT NOT NULL, reference TEXT NOT NULL,
 PRIMARY KEY(tenant,user,id))"""


def enabled():
    return bool(os.getenv(POLICY))


def policy():
    path = os.getenv(POLICY)
    if not path:
        return {}
    try:
        file = Path(path)
        info = file.stat()
        if (
            not file.is_absolute()
            or file.resolve() != file
            or not file.is_file()
            or info.st_nlink != 1
            or info.st_mode & 0o077
            or info.st_size > 1024 * 1024
        ):
            raise ValueError()
        value = decode(file.read_bytes())
        if not isinstance(value, dict) or value.keys() - {"targets", "inference"}:
            raise ValueError()
        targets = value["targets"]
        models = value.get("inference", {})
        if (
            not isinstance(targets, list)
            or len(set(targets)) != len(targets)
            or len(targets) > 256
            or not all(re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,95}", x) for x in targets)
            or not isinstance(models, dict)
            or models.keys() - {"site_inference", "provider"}
            or not isinstance(models.get("site_inference", {}), dict)
        ):
            raise ValueError()
        return value
    except (AttributeError, ValueError, TypeError, KeyError, OSError, RecursionError):
        raise HTTPException(503, INVALID) from None


def protected(kind, name, rules):
    if kind == "compute":
        return name in rules.get("targets", ())
    from .managed_models import reserved
    return reserved(name) or name in rules.get("inference", {}).get("site_inference", {})


def binding(kind, info):
    if kind == "model":
        return dict(
            kind=kind,
            resource=info["id"],
            method="chat",
            resource_version=info["version"],
            contract_digest=info["version"],
        )
    return dict(
        kind=kind,
        resource=info["target_id"],
        method=info["tool"],
        resource_version=info["target_version"],
        contract_digest=info["contract_digest"],
    )


class Device(Strict):
    device: str = Field(pattern=ID)
    enabled: bool


def _table(db):
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='site_resource_devices'"
    ).fetchone()


def _grant(p, db=None):
    if db is None:
        with auth._connect() as conn:
            return _grant(p, conn)
    user = p.check(db)
    if p.external:
        return p.external
    device = p.device or p.workspace_device
    if not device or not _table(db):
        return None
    row = db.execute(
        """SELECT d.session_key,d.grant_id FROM site_resource_devices d
         JOIN auth_sessions s ON s.id=d.session_key
         WHERE d.device=? AND s.tenant_id=? AND s.user_id=? AND s.expires_at>?""",
        (device, user.tenant_id, user.user_id, now()),
    ).fetchone()
    if row:
        grant = resolve_grant(db, row[0], user.tenant_id, user.user_id)
        if grant and grant.grant_id == row[1]:
            return grant
    return None


def _owner(request, db=None, *, workspace=False):
    require(enabled(), 404)
    p = identity.actor(request, db)
    require(p.external and (not p.workspace_device or (workspace and identity.cloud_session(p))), 403, DENIED)
    return p


@router.post("/device")
def delegate(request: Request, body: Device):
    # Web CSRF, context, origin and session checks are enforced by the site boundary.
    with identity.transaction() as db:
        p = _owner(request, db)
        require(
            db.execute(
                """SELECT 1 FROM site_devices WHERE id=? AND user=? AND tenant=?
                AND revoked IS NULL AND refresh_until>? AND access NOT LIKE 'resource.%' AND access NOT LIKE 'cloud.%'""",
                (body.device, p.user.user_id, p.user.tenant_id, now()),
            ).fetchone(),
            404,
        )
        db.execute(DEVICES)
        db.execute(
            "DELETE FROM site_resource_devices WHERE device=? OR session_key NOT IN (SELECT id FROM auth_sessions)",
            (body.device,),
        )
        if body.enabled:
            db.execute(
                "INSERT INTO site_resource_devices VALUES(?,?,?)", (body.device, p.key, p.external.grant_id)
            )
        identity.publish(
            db, "resource_device_on" if body.enabled else "resource_device_off", p.user.user_id, body.device
        )
    return {"enabled": body.enabled}


def _devices(p):
    with auth._connect() as db:
        user = p.check(db)
        rows = db.execute(
            """SELECT id,created FROM site_devices WHERE user=? AND tenant=?
            AND revoked IS NULL AND refresh_until>? AND access NOT LIKE 'resource.%' AND access NOT LIKE 'cloud.%' ORDER BY created DESC, id""",
            (user.user_id, user.tenant_id, now()),
        ).fetchall()
        active = set()
        if _table(db):
            active = {
                r[0]
                for r in db.execute(
                    """SELECT d.device FROM site_resource_devices d
                JOIN auth_sessions s ON s.id=d.session_key JOIN site_external_grants g ON g.session_key=s.id
                WHERE g.grant_id=d.grant_id AND s.user_id=? AND s.tenant_id=? AND s.expires_at>? AND g.expires_at>?""",
                    (user.user_id, user.tenant_id, now(), now()),
                )
            }
        return [dict(r, enabled=r["id"] in active) for r in rows]


class Payer(Strict):
    kind: Literal["organization", "account"]
    id: str = Field(pattern=r"^[a-f0-9-]{36}$")
    name: str = Field(min_length=1, max_length=200)


def managed_compute():
    return os.getenv("TCODE_SITE_REPORT_CAPACITY") == "1"


class Placement(Strict):
    site: str = Field(min_length=1, max_length=128)
    label: str = Field(min_length=1, max_length=64)
    ref: str = Field(pattern=SHA)
    deployment: str = Field(pattern=SHA)
    pool: str = Field(pattern=SHA)
    profile: str = Field(pattern=SHA)
    station_revision: int = Field(gt=0)
    method_revision: int = Field(gt=0)
    allocation_revision: int = Field(gt=0)


class Quote(Strict):
    selection: Placement | None = None
    quote_id: str = Field(pattern=SHA)
    price_version: int = Field(ge=1)
    cost: int | None = Field(default=None, ge=1, le=10**9)
    input_rate: int | None = Field(default=None, ge=1, le=10**9)
    output_rate: int | None = Field(default=None, ge=1, le=10**9)
    ceiling: int = Field(ge=1, le=10**9)
    expires_at: int = Field(gt=0, le=253402300799)
    unit: Literal["test_unit"]
    basis: Literal["execution", "token", "specification", "quantity", "cpu_ms", "gpu_ms"]
    unit_rate: int | None = Field(default=None, ge=1, le=10**9)
    unit_size: int | None = Field(default=None, ge=1, le=10**9)
    specification: str | None = Field(default=None, min_length=1, max_length=64)


class Tokens(Strict):
    percent: int = Field(ge=0, le=100)
    low: bool
    settling: bool


class Entry(Strict):
    reasoning: ReasoningPolicy | None = None
    binding_label: str | None = Field(default=None, min_length=1, max_length=64)
    quote: Quote | None = None
    tokens: Tokens | None = None
    balance: Tokens | None = None
    shared_credit: bool = False
    kind: Literal["model", "compute"]
    resource: str = Field(min_length=1, max_length=200)
    method: str = Field(min_length=1, max_length=128)
    site: str
    product: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,47}$")
    label: str = Field(min_length=1, max_length=64)
    version: int = Field(ge=1)
    resource_version: str = Field(pattern=r"^(v1-|sha256:)[a-f0-9]{64}$")
    contract_digest: str = Field(pattern=SHA)
    available: bool
    reason: str | None
    catalog_ref: str | None = Field(default=None, pattern=SHA)
    expires_at: int | None = Field(default=None, gt=0, le=253402300799)
    remaining: int | None = Field(default=None, ge=0)


class Directory(Strict):
    subject: str
    payer: Payer
    catalog_version: int = Field(ge=0)
    resources: list[Entry] = Field(max_length=512)

    def balances(self):
        # V6 station replies carry a percentage alongside each metered entry.
        # Collapse identical readings once, never add them or pick an arbitrary
        # product when talking to an older issuer with differing allowances.
        result = {}
        for kind, field in (("model", "tokens"), ("compute", "balance")):
            values = [getattr(r, field) for r in self.resources if r.kind == kind and getattr(r, field)]
            if values and all(value == values[0] for value in values):
                result[kind] = values[0].model_dump()
        return result


def _request(grant, name, **payload):
    source = provider()
    require(
        source
        and grant
        and grant.issuer == source.issuer
        and grant.audience == site().instance
        and grant.expires_at > now(),
        403,
        DENIED,
    )
    return source.request(
        name if name in ("admissions/check", "reservations") else "resources/" + name,
        grant_id=grant.grant_id,
        subject=grant.subject,
        link_id=grant.link_id,
        tenant_id=grant.tenant_id,
        user_id=grant.user_id,
        **payload,
    )


def _directory(p):
    grant = _grant(p)
    try:
        result = Directory.model_validate(_request(grant, "catalog"))
    except ValidationError:
        raise HTTPException(503, INVALID) from None
    require(
        result.subject == grant.subject
        and all(x.site == grant.audience for x in result.resources)
        and len({(x.kind, x.resource) for x in result.resources}) == len(result.resources),
        503,
        INVALID,
    )
    require(_grant(p) == grant, 403, DENIED)
    return result


def _reason(entry, info):
    if not entry.available:
        return entry.reason or "not_entitled"
    if not info:
        return "site_denied"
    selected = entry.quote and entry.quote.selection
    if (bool(selected) != (entry.kind == "compute" and managed_compute())
            or (selected and selected.site != entry.site)):
        return "contract_changed"
    if entry.quote:
        from . import site_metering
        if not site_metering.enabled():
            return "credit_disabled"
        if (entry.quote.quote_id != entry.catalog_ref or entry.quote.expires_at != entry.expires_at
                or not valid_price(entry.quote, entry.kind)):
            return "contract_changed"
        t = entry.tokens
        if entry.kind == "model" and (not t or entry.remaining is not None or
                (t.low and t.percent != 0) or (not t.low and not t.percent)):
            return "contract_changed"
    if entry.shared_credit and (entry.kind != "compute" or not entry.quote or not entry.balance or
                                entry.remaining is not None or entry.tokens):
        return "contract_changed"
    if entry.tokens and (entry.kind != "model" or not entry.quote):
        return "contract_changed"
    if (not entry.catalog_ref or not entry.expires_at or entry.expires_at <= now()
            or not (entry.tokens or entry.shared_credit or entry.remaining)):
        return "expired"
    if any(getattr(entry, k) != v for k, v in binding(entry.kind, info).items()):
        return "contract_changed"
    return None


def public_terms(entry, reason=None):
    # Model quotas belong to the payer, never to a model selection.
    if entry.kind == "model":
        return dict(reasoning=entry.reasoning.model_dump()) if entry.reasoning else {}
    terms = (dict(shared_credit=True, balance=entry.balance.model_dump())
             if entry.shared_credit and entry.balance else
             dict(remaining=0 if reason == "limit_reached" else entry.remaining))
    if entry.quote and entry.quote.basis != "token":
        terms["quote"] = entry.quote.model_dump(exclude={"selection"})
        if entry.quote.selection:
            terms["quote"]["selection"] = entry.quote.selection.model_dump(include={"site", "label", "ref"})
    return terms


def discover(p, kind, rows, *, group=None):
    """Keep local entries usable even during an issuer outage. Never cache a permission."""
    if not enabled():
        return rows
    rules = policy()
    local, controlled = [], {}
    for row in rows:
        key = binding(kind, row)["resource"]
        if protected(kind, key, rules):
            controlled[key] = row
        else:
            local.append(row)
    if not controlled:
        return local
    try:
        directory = _directory(p)
    except HTTPException:
        return local
    if group is not None and (balance := directory.balances().get(kind)):
        group["balance"] = balance
    for entry in directory.resources:
        row = controlled.get(entry.resource)
        if entry.kind != kind or not row or _reason(entry, row):
            continue
        local.append(
            dict(
                row,
                catalog=dict(
                    ref=entry.catalog_ref,
                    product=entry.product,
                    label=entry.label,
                    version=entry.version,
                    revision=directory.catalog_version,
                    payer=directory.payer.name,
                    expires_at=entry.expires_at,
                    **({"binding_label": entry.binding_label} if kind == "model" and entry.binding_label else {}),
                    **public_terms(entry),
                ),
            )
        )
    return local


def _actual(p, rules):
    from ..maintenance.runtime import current
    from . import inference_catalog
    from .compute.catalog import Catalog, Rejected

    actual = {}
    station = getattr(current(), "compute", None)
    if station and station.enabled and not station.paused and rules.get("targets"):
        scope = (site().instance, p.user.tenant_id, p.user.user_id)
        try:
            for key, target in Catalog().entries.items():
                if protected("compute", key, rules) and target.accepting and target.permits(scope, False):
                    actual[("compute", key)] = target.info
        except Rejected:
            pass
    try:
        _, models = inference_catalog.exports(p, rules.get("inference", {}))
        actual.update({("model", key): target.public for key, target in models.items()})
    except HTTPException:
        pass
    return actual


@router.post("/model-admin")
async def manage_model(request: Request):
    from .managed_models import manage
    return await manage(request)


@router.get("/bindings")
def bindings(request: Request):
    """An administrator can compare technical versions, never issue a grant or list a product."""
    require(enabled(), 404)
    p = identity.actor(request)
    require(not p.external and not p.workspace_device and identity.is_admin(p.user))
    actual = _actual(p, policy())
    return {"site": site().instance, "bindings": [binding(kind, info) for (kind, _), info in actual.items()]}


@router.get("")
def overview(request: Request, response: Response):
    p = _owner(request)
    response.headers["Cache-Control"] = "private, no-store"
    return resource_view(p, _devices(p))


def resource_view(p, devices):
    rules = policy()
    directory = _directory(p)
    actual = _actual(p, rules)
    resources = []
    for entry in directory.resources:
        reason = _reason(entry, actual.get((entry.kind, entry.resource)))
        resources.append(
            dict(
                kind=entry.kind,
                resource=entry.resource,
                product=entry.product,
                version=entry.version,
                label=entry.label,
                available=not reason,
                reason=reason,
                expires_at=entry.expires_at,
                **public_terms(entry, reason),
            )
        )
    return dict(
        payer=directory.payer.model_dump(exclude={"id"}),
        balances=directory.balances(),
        catalog_version=directory.catalog_version,
        resources=resources,
        devices=devices,
        session_expires_at=p.external.expires_at,
    )


@dataclass(frozen=True)
class Decision:
    grant: Grant
    authorization: dict
    reference: dict
    reservation: dict | None = None
    reasoning_effort: ReasoningEffort | None = None


async def review(p, kind, info, ref, key, signature, *, check=False, window=None, reasoning_effort=None):
    if not enabled() and ref is None:
        require(reasoning_effort is None, 422)
        return None
    async with window() if window else nullcontext():
        return await asyncio.to_thread(authorize, p, kind, info, ref, key, signature, check=check,
                                       reasoning_effort=reasoning_effort)


def valid_price(term, kind):
    if kind == "model":
        return (term.basis == "token" and term.cost is None and term.input_rate and term.output_rate
                and max(term.input_rate, term.output_rate) <= term.ceiling)
    if term.input_rate or term.output_rate or bool(term.specification) != (term.basis == "specification"):
        return False
    if term.basis in ("execution", "specification"):
        return not (term.unit_rate or term.unit_size) and term.cost and term.cost <= term.ceiling
    return (term.basis in ("quantity", "cpu_ms", "gpu_ms") and term.cost is None
            and term.unit_size and term.unit_rate and term.unit_rate <= term.ceiling)


def authorize(p, kind, info, ref, key, signature, *, check=False, reasoning_effort=None):
    selected = binding(kind, info)
    if not protected(kind, selected["resource"], policy()):
        require(reasoning_effort is None, 422)
        require(ref is None, 409, CHANGED)
        return None
    require(ref, 403, DENIED)
    grant = _grant(p)
    request = dict(
        action="check" if check else "authorize",
        catalog_ref=ref,
        request_key=digest([kind, key]),
        request_digest=signature,
    )
    if reasoning_effort is not None:
        require(kind == "model" and reasoning_effort in get_args(ReasoningEffort), 422)
        request["reasoning_effort"] = reasoning_effort
    from . import site_metering
    mode = site_metering.enabled()
    managed = kind == "compute" and managed_compute()
    require(not managed or mode, 409, CHANGED)
    if mode:
        data = _request(grant, "admissions/check", **selected, **(request | {"action": "check"}))
        require(not managed or data.get("quote"), 409, CHANGED)
        if not data.get("quote") and not check:
            data = _request(grant, "authorize", **selected, **request)
    else:
        data = _request(grant, "authorize", **selected, **request)
    expected = request | {"action": "check"} if mode and data.get("quote") else request
    require(
        data.get("authorized") is True
        and all(data.get(k) == v for k, v in expected.items())
        and type(data.get("expires_at")) is int
        and data["expires_at"] > now()
        and type(data.get("catalog_version")) is int
        and type(data.get("version")) is int
        and isinstance(data.get("product"), str)
        and re.fullmatch(r"[a-z][a-z0-9_-]{0,47}", data["product"]),
        403,
        DENIED,
    )
    try:
        payer = Payer.model_validate(data.get("payer"))
    except ValidationError:
        raise HTTPException(503, INVALID) from None
    reference = dict(
        product=data["product"],
        version=data["version"],
        revision=data["catalog_version"],
        ref=ref,
        payer=payer.id,
        audience=payer.kind,
    )
    # Validate against the issuer's live grant, never a client-supplied catalog.
    effort = data.get("reasoning_effort")
    if effort is not None:
        require(kind == "model" and effort in get_args(ReasoningEffort), 503, INVALID)
        request["reasoning_effort"] = effort
    hold = None
    if mode and data.get("quote"):
        try:
            term = Quote.model_validate(data["quote"])
        except ValidationError:
            raise HTTPException(503, INVALID) from None
        require(term.quote_id == ref and valid_price(term, kind)
                and term.expires_at == data["expires_at"], 409, CHANGED)
        require(bool(term.selection) == managed, 409, CHANGED)
        if term.selection:
            require(term.selection.site == grant.audience, 409, CHANGED)
            reference["selection"] = term.selection.model_dump()
        if not check:
            hold = site_metering.reserve(grant, term, _request, selected | request, payer.id)
            reference["reservation_id"] = hold["reservation_id"]
            reference["price_version"] = term.price_version
    return Decision(grant, dict(selected, expires_at=data["expires_at"]), reference, hold, effort)


def verify(p, kind, info, decision, db=None):
    """Recheck the local actor and binding at commit without contacting a remote service."""
    if not enabled() and decision is None:
        return
    selected = binding(kind, info)
    require(protected(kind, selected["resource"], policy()) == bool(decision), 409, CHANGED)
    if decision:
        if kind == "compute":
            require(bool(decision.reference.get("selection")) == managed_compute(), 409, CHANGED)
        if decision.reservation:
            from . import site_metering
            require(site_metering.enabled() and decision.reservation["expires_at"] > now()
                    and decision.reservation["state"] == "held", 409, CHANGED)
        require(decision.grant == _grant(p, db) and decision.authorization["expires_at"] > now(), 403, DENIED)
        require(all(decision.authorization[k] == v for k, v in selected.items()), 409, CHANGED)
