"""Revalidate the account, workspace and destination on both sides of a durable claim."""
from __future__ import annotations

import asyncio
import json
import sqlite3
import time

from fastapi import HTTPException

from ..research import delivery
from ..research.autonomy import ACCOUNT, Blocked
from ..research.decision_store import digest
from ..research.notifications import NoticeInbox
from .research_access import available, validate_project

_UNAVAILABLE = (ValueError, OSError, LookupError, HTTPException, sqlite3.Error)


def _cards(control, cfg, grants, now, *, read_only=False):
    result = []
    for project in cfg.projects:
        try:
            store, grant = validate_project(control, project, grants, retire_changed=not read_only)
            inbox = NoticeInbox(**store.owner)
            with store.transaction() as db:
                policy = store.policy(db, required=False)
                if policy and (policy["status"] == "stopped" or policy["phase"] == "user_paused"):
                    continue
                items = inbox._select(db, research_id=store.research_id, now=now, time_zone=cfg.timezone)
                for row in items:
                    if row.get("kind") == "history":
                        from ..research import history_access
                        if (not grant.get("history_revision") or not (cfg.mode == "digest" or cfg.daily_digest)
                                or row["watermark"] <= grant["history_cursor"]
                                or history_access.recipient_revision(history_access.current(store)) != grant["history_revision"]):
                            continue
                        row = dict(row, title="历史回顾 · 待核对", summary="有一项研究问题可查看。",
                                   reason="请在应用内核对原件。", level=2, pending=False)
                    # The existing Human Review flow owns its push and resume path.
                    if (row.get("original_channel") == "human_review" or
                            row["watermark"] <= grant["notice_cursor"] or row["muted"] or
                            not (read_only or row["unread"] or row["pending"]) or
                            (row.get("deadline") and row["deadline"] <= now)):
                        continue
                    result.append(dict(row, workspace_id=store.workspace_id))
        except _UNAVAILABLE:
            continue
    return result


def _digest_cards(control, cfg, grants, revision, ident, now):
    """A click can only reveal current, still-authorized versions from this original digest."""
    available(control, reminders=True)
    with control.db() as db:
        row = db and db.execute(f"SELECT * FROM research_deliveries WHERE {ACCOUNT} AND delivery_id=? "
                                "AND purpose='digest' AND state IN ('sending','accepted','displayed','unknown')",
                                (*control.owner, ident)).fetchone()
    if not row or row["revision"] != revision or row["binding"] != digest(grants):
        raise LookupError
    allowed = {digest(ref) for ref in json.loads(row["refs"])}
    return [r for r in _cards(control, cfg, grants, now, read_only=True) if digest(delivery.reference(r)) in allowed]


def brief(identity, control, delivery_id="", *, section="", offset=0, now=None):
    """One read on explicit open. Summaries are deterministic and need no provider."""
    now = time.time() if now is None else now
    zone, usage = "UTC", None
    if control:
        cfg, revision, _, grants = control.preferences("reminder")
        zone = cfg.timezone
        view = control.view(now=now)
        usage = {k: view["usage"][k] for k in ("requests", "tokens", "reserved_tokens", "spent_micros",
                                              "reserved_micros", "unknown_requests")}
        usage.update(timezone=view["settings"]["timezone"], currency=view["settings"]["currency"])
    if delivery_id:
        if not control:
            raise LookupError
        cards = _digest_cards(control, cfg, grants, revision, delivery_id, now)
    else:
        cards = NoticeInbox(**identity).list(now=now, time_zone=zone, for_brief=True)
    buckets = {key: [] for key in ("pending", "impact", "stopped", "progress")}
    for item in cards:
        if item["pending"]:
            key = "pending"
        elif item.get("route_action") == "STOP":
            key = "stopped"
        elif item["level"] >= 3:
            key = "impact"
        else:
            key = "progress"
        buckets[key].append({k: item.get(k) for k in (
            "workspace_id", "research_id", "notice_id", "version", "title", "summary", "watermark", "urgent")})
    groups = []
    for key, items in buckets.items():
        if not items or (section and section != key):
            continue
        items.sort(key=lambda item: (not item["urgent"], -item["watermark"]))
        start = offset if section else 0
        end = start + (20 if section else 3)
        groups.append(dict(key=key, count=len(items), items=items[start:end]))
    return dict(groups=groups, timezone=zone, usage=usage)


def prepare(control, target, *, now=None):
    cfg, rev, _, grants = control.preferences("reminder")
    if delivery.channel(cfg) != target:
        return None
    available(control, reminders=True)
    now = time.time() if now is None else now
    return delivery.enqueue(control, _cards(control, cfg, grants, now), rev, target, now=now)


def start(control, ident, client, *, now=None):
    available(control, reminders=True)
    cfg, _, _, grants = control.preferences("reminder")
    now = time.time() if now is None else now
    return delivery.begin(control, ident, client, _cards(control, cfg, grants, now), now=now)


def desktop_claim(control, data):
    delivery.presence(control, data, time.time())
    if not data.desktop or data.busy:
        return {"item": None}
    ident = prepare(control, "desktop")
    return {"item": start(control, ident, data.client_id) if ident else None}


def desktop_receipt(control, data):
    return delivery.settle(control, data.delivery_id, data.client_id, data.state)


def _conversation(control, ident):
    from . import feishu_api
    from .agui_api import _workspace_path
    from .auth import require_current_user
    from .feishu_runtime import TCodeBackend
    from .feishu_schedules import ScheduledDelivery, channel_state
    cfg, _, _, grants = control.preferences("reminder")
    manager = feishu_api._manager
    service = manager and manager.services.get(feishu_api.owner_key(*control.owner))
    bound = ScheduledDelivery(service)._binding() if service else None
    if not bound or delivery.channel(cfg) != "feishu":
        raise Blocked("feishu_unbound")
    sender, binding, scope = bound
    if ((binding.tenant_id, binding.user_id) != control.owner or scope != grants.get("feishu_scope")
            or any(p.workspace_id != binding.workspace_id for p in cfg.projects)
            or cfg.feishu_revision != channel_state(*control.owner)["revision"]):
        raise Blocked("feishu_changed")
    conversation = dict(key=service.namespace + "research:" + ident, sender=sender,
                        binding=binding.model_dump_json(), direct=True, notify_open_id=sender)
    if not service.allowed(conversation):
        raise Blocked("feishu_revoked")
    if isinstance(service.backend, TCodeBackend):
        user = require_current_user(service.backend.request(conversation))
        _workspace_path(user, binding.workspace_id)
    return service, conversation, scope


async def _begin_feishu(control, ident):
    try:
        _, _, scope = _conversation(control, ident)
    except _UNAVAILABLE:
        await asyncio.to_thread(delivery.begin, control, ident, "", [], now=time.time())
        return None
    item = await asyncio.to_thread(start, control, ident, scope)
    if not item:
        return None
    try:
        service, conversation, current = _conversation(control, ident)
        if scope != current:
            raise Blocked("feishu_changed")
        return service, conversation, scope, item
    except _UNAVAILABLE:
        await asyncio.to_thread(delivery.settle, control, ident, scope, "cancelled", target="feishu")
        return None


async def send_due(control):
    """Same private recipient, live permission checks and UUID transport as scheduled notifications."""
    try:
        ident = await asyncio.to_thread(prepare, control, "feishu")
        if not ident:
            return "idle"
        bound = await _begin_feishu(control, ident)
        if not bound:
            return "cancelled"
    except _UNAVAILABLE:
        return "unavailable"
    return await send_claimed(control, ident, bound)


async def send_claimed(control, ident, bound):
    service, conversation, scope, item = bound
    state, mid = "unknown", ""
    try:
        async with asyncio.timeout(45):
            mid = await service.transport.status_message(
                conversation, item["title"] + "\n" + item["body"], "research:" + ident)
        if mid:
            state = "accepted"
    except Exception:
        # Never retry an accepted-but-unconfirmed send under a new number.
        pass
    finally:
        await asyncio.to_thread(delivery.settle, control, ident, scope, state, external_id=mid, target="feishu")
    return state
