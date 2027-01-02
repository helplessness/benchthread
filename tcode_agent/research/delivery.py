"""Deterministic single-channel policy and cross-device claim/receipt journal."""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import Field

from .agenda import civil_time
from .autonomy import ACCOUNT, Blocked, within
from . import wake
from .decision_models import Contract, Key
from .decision_store import Conflict, digest
from .models import canonical_json
from .notifications import due_soon, timestamp


class Presence(Contract):
    client_id: Key
    busy: bool = False
    viewing: str = Field(default="", max_length=200)
    desktop: bool = False


class DeliveryReceipt(Contract):
    delivery_id: Key
    client_id: Key
    state: Literal["displayed", "suppressed", "unsupported", "failed", "unknown"]


def channel(cfg):
    if cfg.mode == "silent":
        return ""
    if cfg.desktop and cfg.feishu:
        return cfg.preferred
    return "desktop" if cfg.desktop else "feishu" if cfg.feishu else ""


def presence(control, data, now):
    cfg, _, _, _ = control.preferences("reminder")
    if not channel(cfg):
        return
    with control.db(write=True) as db:
        db.execute("INSERT OR REPLACE INTO research_presence VALUES(?,?,?,?,?,?)", (
            *control.owner, digest(data.client_id), int(data.busy), data.viewing, now+45))


def reference(card):
    return {k: card[k] for k in ("workspace_id", "research_id", "notice_id", "version")}


def choose(cards, cfg, rows, now, *, viewing=(), busy=False):
    """Pure policy. Returns only durable identifiers, never evidence, messages or recipient IDs."""
    if not channel(cfg) or busy:
        return None
    local = datetime.fromtimestamp(now, ZoneInfo(cfg.timezone))
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    day = local.date().isoformat()
    due = civil_time(local, cfg.digest_time)
    digest_due = now >= due
    next_digest = civil_time(local + timedelta(days=1), cfg.digest_time) if digest_due else due
    quiet = cfg.quiet_start != cfg.quiet_end and within(local, cfg.quiet_start, cfg.quiet_end)
    used, last, nonurgent, digest_claimed = set(), {}, 0, False
    for row in rows:
        if row["state"] == "cancelled":
            continue
        if row["created"] > now:
            return None
        if row["day"] == day or row["created"] >= midnight.timestamp():
            if row["purpose"] == "digest":
                digest_claimed = True
            elif not row["urgent"]:
                nonurgent += 1
        for ref in json.loads(row["refs"]):
            key = ref["notice_id"]
            used.add((key, ref["version"]))
            if row["purpose"] == "instant":
                last[key] = max(last.get(key, 0), row["created"])
    summary, alerts = [], []
    for card in cards:
        key = card["notice_id"]
        deadline = card.get("deadline", 0)
        age = now - timestamp(card["updated_at"])
        if (card.get("muted") or card.get("viewed") or key in viewing or card["level"] < 2 or
                not (card["unread"] or card["pending"]) or age < 0 or (deadline and deadline <= now) or
                (key, card["version"]) in used):
            continue
        if card.get("kind") == "history" and age >= 86400:
            continue
        urgent = due_soon(deadline, now) and card["level"] >= 3
        exception = urgent and cfg.urgent_exception
        if (quiet or (key in last and now-last[key] < 86400)) and not exception:
            continue
        if card["level"] < 4 and age < 900 and not urgent:
            continue
        # Delayed progress can still enter one digest after time offline.
        affects_choice = (deadline and deadline <= next_digest) or (card["level"] == 4 and card["pending"])
        if (cfg.mode in ("involved", "smart") and card["level"] >= 3 and age < 86400 and
                (affects_choice or cfg.mode == "involved") and (urgent or (
                    card.get("feedback") != "frequent" and nonurgent < cfg.daily_limit))):
            alerts.append((urgent, card))
        elif not quiet:
            summary.append(card)
    if alerts:
        urgent, card = max(alerts, key=lambda pair: (pair[0], pair[1]["level"], -timestamp(pair[1]["updated_at"])))
        return dict(day=day, purpose="instant", urgent=urgent, refs=[reference(card)])
    if summary and not digest_claimed and digest_due and (cfg.mode == "digest" or cfg.daily_digest):
        summary.sort(key=lambda c: (-c["level"], c["notice_id"]))
        return dict(day=day, purpose="digest", urgent=False, refs=list(map(reference, summary)))
    return None


def enqueue(control, cards, revision, target, *, now):
    if not cards:
        return None
    with control.db(write=True) as db:
        cfg, rev, _, grants = control._prefs(db, "reminder")
        if revision != rev or target != channel(cfg) or not grants:
            return None
        recent = db.execute(f"SELECT * FROM research_deliveries WHERE {ACCOUNT} AND (created>=? OR state IN "
                            "('queued','sending','unknown'))", (*control.owner, now-3*86400)).fetchall()
        # Retain history for old but still-unread cards, too: downtime cannot cause a resend.
        if any(timestamp(c["updated_at"]) < now-3*86400 for c in cards):
            recent = db.execute(f"SELECT * FROM research_deliveries WHERE {ACCOUNT}", control.owner).fetchall()
        devices = db.execute(f"SELECT busy,viewing FROM research_presence WHERE {ACCOUNT} AND expires>?",
                             (*control.owner, now)).fetchall()
        selected = choose(cards, cfg, recent, now, busy=any(r["busy"] for r in devices),
                          viewing={r["viewing"] for r in devices})
        if not selected:
            return None
        purpose, day, refs = selected["purpose"], selected["day"], selected["refs"]
        ident = digest([control.owner, purpose, day if purpose == "digest" else refs[0]])
        first = refs[0]
        row = db.execute(f"SELECT state FROM research_deliveries WHERE {ACCOUNT} AND delivery_id=?",
                         (*control.owner, ident)).fetchone()
        if row and row["state"] != "cancelled":
            return None
        db.execute("""INSERT OR REPLACE INTO research_deliveries(
                      tenant_id,user_id,delivery_id,workspace_id,research_id,notice_id,version,purpose,
                      channel,revision,binding,state,day,urgent,created,updated,refs)
                      VALUES(?,?,?,?,?,?,?,?,?,?,?,'queued',?,?,?,?,?)""",
                   (*control.owner, ident, *first.values(), purpose, target, rev, digest(grants),
                    day, int(selected["urgent"]), now, now, canonical_json(refs)))
        wake.stage(db, "ledger", control.owner)
        return ident


def begin(control, ident, client, current_cards, *, now):
    with control.db(write=True) as db:
        cfg, rev, _, grants = control._prefs(db, "reminder")
        row = db.execute(f"SELECT * FROM research_deliveries WHERE {ACCOUNT} AND delivery_id=?",
                         (*control.owner, ident)).fetchone()
        if not row or row["state"] != "queued":
            return None
        refs = json.loads(row["refs"])
        # Feedback changes the delivery policy without changing the evidence version.
        known = {canonical_json(reference(card)) for card in current_cards
                 if row["purpose"] == "digest" or row["urgent"] or card.get("feedback") != "frequent"}
        devices = db.execute(f"SELECT busy,viewing FROM research_presence WHERE {ACCOUNT} AND expires>?",
                             (*control.owner, now)).fetchall()
        local = datetime.fromtimestamp(now, ZoneInfo(cfg.timezone))
        quiet = cfg.quiet_start != cfg.quiet_end and within(local, cfg.quiet_start, cfg.quiet_end)
        can_send = (rev == row["revision"] and channel(cfg) == row["channel"] and digest(grants) == row["binding"]
                    and local.date().isoformat() == row["day"] and 0 <= now-row["created"] < 120
                    and (not quiet or (cfg.urgent_exception and row["urgent"]))
                    and all(canonical_json(r) in known for r in refs)
                    and not any(d["busy"] or any(d["viewing"] == r["notice_id"] for r in refs) for d in devices))
        db.execute(f"UPDATE research_deliveries SET state=?,updated=?,receipt=? WHERE {ACCOUNT} AND delivery_id=?",
                   ("sending" if can_send else "cancelled", now, digest(client), *control.owner, ident))
        if not can_send:
            return None
        summary = row["purpose"] == "digest"
        # Only this constant template may appear on a lock screen or in an external chat.
        return dict(delivery_id=ident, purpose=row["purpose"], **({} if summary else refs[0]),
                    title="科研简报" if summary else "科研动态",
                    body=(f"有 {len(refs)} 项变化可供核对。" if summary else "有一项重要变化待核对。")
                    + "请回到 BenchThread 的科研动态查看。")


def settle(control, ident, client, state, *, external_id="", now=None, target="desktop"):
    if state not in {"accepted", "displayed", "suppressed", "unsupported", "failed", "unknown", "cancelled"}:
        raise ValueError("未知的投递状态")
    with control.db(write=True) as db:
        row = db.execute(f"SELECT * FROM research_deliveries WHERE {ACCOUNT} AND delivery_id=?",
                         (*control.owner, ident)).fetchone()
        if not row or row["channel"] != target or row["receipt"] not in {digest(client), digest([client, external_id])}:
            raise Blocked("receipt_mismatch")
        if row["state"] == state:
            return dict(state=state)
        if row["state"] not in {"sending", "unknown"}:
            raise Conflict("原投递已结算")
        db.execute(f"UPDATE research_deliveries SET state=?,receipt=?,updated=? WHERE {ACCOUNT} AND delivery_id=?",
                   (state, digest([client, external_id]) if external_id else digest(client),
                    time.time() if now is None else now, *control.owner, ident))
        wake.stage(db, "ledger", control.owner)
        return dict(state=state)
