"""Review-only project cards, shared read/snooze state and atomic manual adoption."""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import UTC, datetime
from typing import Literal
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from pydantic import Field

from . import history_access as access
from . import (
    finding_journey,
    history_index,
    history_review,
    history_science,
    notifications,
    provenance,
    questions,
    wake,
)
from .autonomy import ACCOUNT, Blocked
from .decision_models import QuestionDraft, Write
from .decision_schema import SCOPE_WHERE
from .decision_store import (
    Conflict,
    digest,
    insert,
    prior,
    receipt,
    require_version,
    uid,
)
from .history_sources import Reader
from .models import canonical_json, utc_now_iso
from .schema import schema_version

TABLE = "research_discoveries"
_INVALID = (LookupError, ValueError, OSError, RuntimeError, sqlite3.Error, HTTPException)
_LABEL = {"project": "课题记录", "chat": "研究对话", "knowledge": "工作区知识"}


class Action(Write):
    action: Literal["track", "snooze", "ignore", "known", "incorrect", "restore", "follow"]
    later: Literal["tomorrow", "week", "change"] = "tomorrow"
    preview_digest: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")


def _root():
    from ..server.state import ServerState

    return ServerState.get_workdir()


def _quota(control, s, signature, now, *, generation=None):
    """A single transaction for every project/device. Count a retried projection once."""
    with control.db(write=True) as db:
        cfg, _, _, grants = control._prefs(db)
        h = grants.get(access.scope_key(s), {}).get("history")
        if not h or (generation is not None and generation != h["generation"]):
            raise Blocked("revoked")
        db.execute("""CREATE TABLE IF NOT EXISTS research_history_alerts(
                   tenant_id TEXT NOT NULL,user_id TEXT NOT NULL,subject TEXT NOT NULL,
                   signature TEXT NOT NULL,day TEXT NOT NULL,created REAL NOT NULL,
                   PRIMARY KEY(tenant_id,user_id,subject,signature))""")
        db.execute("""CREATE INDEX IF NOT EXISTS idx_research_history_day
                   ON research_history_alerts(tenant_id,user_id,day)""")
        key = digest(s.scope)
        day = datetime.fromtimestamp(now, ZoneInfo(cfg.timezone)).date().isoformat()
        # A crashed projection can reclaim its own slot. A new permission window cannot replay it.
        prefix = digest(signature) + ":"
        signature = prefix + access.recipient_revision(h)
        prior = db.execute(
            f"""SELECT signature FROM research_history_alerts WHERE {ACCOUNT} AND subject=?
                             AND signature GLOB ? LIMIT 1""",
            (*control.owner, key, prefix + "*"),
        ).fetchone()
        if prior:
            return prior[0] == signature
        rows = list(
            db.execute(
                f"SELECT subject FROM research_history_alerts WHERE {ACCOUNT} AND day=? LIMIT 3",
                (*control.owner, day),
            )
        )
        if len(rows) >= 3 or any(r[0] == key for r in rows):
            return False
        db.execute(
            "INSERT INTO research_history_alerts VALUES(?,?,?,?,?,?)",
            (*control.owner, key, signature, day, now),
        )
        return True


def _match(db, s, question):
    for q in db.execute(
        f"SELECT question_id,text FROM research_questions WHERE sequence IN ("
        f"SELECT max(sequence) FROM research_questions WHERE {SCOPE_WHERE} GROUP BY question_id)",
        s.scope,
    ):
        if history_review.overlaps(q["text"], question):
            return q["question_id"]
    return ""


def _edges(db, s, refs, consumer):
    for ref in refs:
        provenance.edge(db, s, ("history_source", ref["id"], ref["version"]), consumer, "depends", "历史依据")
        source = s.one(db, history_index.SOURCES, "source_id=?", ref["id"])
        loc = json.loads(source["locator"])
        if loc["kind"] in ("input", "observation", "experiment", "batch", "hypothesis", "finding"):
            kind = {"observation": "dataset", "batch": "experiment"}.get(loc["kind"], loc["kind"])
            version = ref["version"]
            if kind == "experiment":
                version = s.one(db, "research_experiments", "experiment_id=?", loc["id"])[
                    "hypothesis_revision"
                ]
            elif kind == "dataset":
                obs = s.one(
                    db, "research_observations", "dataset_id=?", loc["id"], columns="protocol_id,sequence"
                )
                version = db.execute(
                    f"""SELECT count(*) FROM research_observations WHERE {SCOPE_WHERE}
                    AND protocol_id=? AND sequence<=?""",
                    (*s.scope, *obs),
                ).fetchone()[0]
            elif kind == "finding":
                version = s.one(db, "research_findings", "finding_id=?", loc["id"])["current_revision"]
            if kind == "input":
                version = s.one(db, "research_decision_inputs", "input_id=?", loc["id"])["source_version"]
            if not s.one(
                db,
                "research_dependencies",
                "source_type=? AND source_id=? AND consumer_type=? AND consumer_id=? AND consumer_version=?",
                kind,
                loc["id"],
                *consumer,
                required=False,
            ):
                provenance.edge(db, s, (kind, loc["id"], version), consumer, "depends", "历史依据")


def _stamp(db, s, key, rev):
    return receipt(
        db,
        s.scope,
        f"@history:{key}:{rev}",
        "history_revision",
        key,
        {"finding_id": key, "revision": rev},
        round_key=key,
    )


def save(db, s, h, control, row, card, sources, now, request_id=""):
    if not access.plan_allows(db, s):
        raise Blocked("paused")
    history_index.require_current(db, s, h, control.root)
    refs = [src.ref() for src in sources]
    if refs != json.loads(row["refs"]) or h["generation"] != json.loads(row["coverage"])["generation"]:
        raise Blocked("source_changed")
    relation = json.loads(row["coverage"]).get("relation", "")
    linked = _match(db, s, card["question"])
    if linked or (
        relation
        and s.one(
            db, TABLE, "kind<>'history' AND json_extract(body,'$.signature')=?", relation, required=False
        )
    ):
        return "known", ""
    rating = history_science.assess(card, sources)
    signature = digest(
        [
            "history",
            row["purpose"],
            sources[0].group or history_review.topic(sources[0].text, sources[0].record.get("metric")),
        ]
    )
    existing = s.one(db, TABLE, "kind='history' AND signature=?", signature, required=False)
    if not existing:
        overlaps = db.execute(
            f"SELECT * FROM {TABLE} WHERE {SCOPE_WHERE} AND kind='history' ORDER BY sequence DESC LIMIT 100",
            s.scope,
        )
        existing = next(
            (
                r
                for r in overlaps
                if history_review.overlaps(json.loads(r["body"]).get("question", ""), card["question"])
            ),
            None,
        )
    if existing:
        previous = json.loads(existing["body"])
        if previous.get("tracked") or previous["check"] == row["check_id"]:
            return "known", existing["finding_id"]
        if existing["state"] != "stale":
            try:
                with Reader(db, s, h, control.root, now) as reader:
                    original = reader.verify(previous["refs"])
                if (
                    row["purpose"] != "composition"
                    or request_id
                    or not history_science.refines_totals(original, sources)
                ):
                    return "known", existing["finding_id"]
            except (ValueError, LookupError):
                pass
    key = existing["finding_id"] if existing else uid("insight")
    revision = existing["revision"] + 1 if existing else 1
    body = dict(
        **card,
        origin_revision=revision,
        generation=h["generation"],
        refs=refs,
        check=row["check_id"],
        purpose=row["purpose"],
        relation=relation,
        request_id=request_id,
        ranking=rating,
        watermark=_stamp(db, s, key, revision),
        evidence_status="unverified",
        scope="本课题已授权的记录",
        tracked="",
        previous="",
        via="model" if request_id else "local",
    )
    stamp = datetime.fromtimestamp(now, UTC).isoformat()
    if existing:
        db.execute(
            f"UPDATE {TABLE} SET revision=?,state='proposed',body=?,updated_at=? "
            f"WHERE {SCOPE_WHERE} AND finding_id=?",
            (revision, canonical_json(body), stamp, *s.scope, key),
        )
    else:
        insert(
            db,
            TABLE,
            s.scope,
            finding_id=key,
            signature=signature,
            kind="history",
            revision=revision,
            state="proposed",
            body=canonical_json(body),
            created_at=stamp,
            updated_at=stamp,
        )
    _edges(db, s, refs, ("history", key, str(revision)))
    finding_journey.observe(db, s, key, body, revision, "selected")
    provenance.edge(
        db,
        s,
        ("history_check", row["check_id"], digest(refs)),
        ("history", key, str(revision)),
        "depends",
        "历史核对",
    )
    if rating["notify"] and _quota(control, s, row["check_id"], now, generation=h["generation"]):
        # Only a generic description goes into the recoverable change journal.
        # Resolve the actual question under live permission at display time.
        notifications.publish(
            db,
            s,
            {
                "kind": "history",
                "finding_id": key,
                "event_id": f"{key}:{revision}",
                "committed": True,
                "verified": False,
                "important": True,
                "pending": False,
                "source_checked": True,
                "sources_checked": True,
                "scientific_status": "unverified",
                "facts": [key, revision],
                "title": "历史回顾 · 待核对",
                "summary": "旧资料里有一个值得核对的问题。",
                "reason": "查看依据后再决定是否跟踪。",
            },
            now=stamp,
        )
    return "candidate", key


def retract_invalid(db, s):
    """Keep the audit links and user's tracking decision, discard invalid derived text."""
    invalid = db.execute(
        f"""SELECT finding_id,revision,body FROM {TABLE} AS card
            WHERE {SCOPE_WHERE} AND kind='history' AND state<>'stale'
            AND EXISTS (
              SELECT 1 FROM json_each(card.body,'$.refs') AS ref
              WHERE NOT EXISTS (
                SELECT 1 FROM {history_index.SOURCES}
                WHERE {SCOPE_WHERE} AND status='active'
                AND source_id=json_extract(ref.value,'$.id')
                AND source_version=json_extract(ref.value,'$.version')
              )
            )""",
        (*s.scope, *s.scope),
    ).fetchall()
    for row in invalid:
        body = json.loads(row["body"])
        key = row["finding_id"]
        revision = row["revision"] + 1
        kept = {
            k: body[k]
            for k in ("origin_revision", "generation", "tracked", "check", "request_id", "refs")
            if k in body
        }
        kept["watermark"] = _stamp(db, s, key, revision)
        db.execute(
            f"UPDATE {TABLE} SET state='stale',revision=?,body=?,updated_at=? WHERE {SCOPE_WHERE} AND finding_id=?",
            (revision, canonical_json(kept), utc_now_iso(), *s.scope, key),
        )
        wake.stage(db, "notice", s.scope)


def _load(db, s, key, h, *, allow_linked=False):
    row = s.one(db, TABLE, "kind='history' AND finding_id=?", key)
    body = json.loads(row["body"])
    if body["generation"] != h["generation"] or (body.get("linked_finding") and not allow_linked):
        raise LookupError()
    return row, body


def _resolve(db, s, row, body, h, now):
    if row["state"] == "stale":
        raise Conflict("依据已失效")
    with Reader(db, s, h, _root(), now) as reader:
        return reader.verify(body["refs"])


def _status(db, s, key, row, body, now):
    if row["state"] != "proposed":
        return row["state"]
    notice = s.one(db, "research_notices", "merge_key=?", "history:" + key, required=False)
    read = notice and s.one(
        db,
        "research_notice_state",
        "notice_id=? AND recipient=?",
        notice["notice_id"],
        s.user_id,
        required=False,
    )
    until = read["snoozed_until"] if read else body.get("until", "")
    if until == "next_change" or notifications.timestamp(until) > now:
        return "snoozed"
    return "proposed"


def notice(db, s, item, now, *, detail=False):
    """Called for an inbox projection or before dispatch. Missing permission hides all fields."""
    try:
        h = access.current(s)
        row, body = _load(db, s, item["finding_id"], h, allow_linked=True)
        _resolve(db, s, row, body, h, now)
        if row["state"] != "proposed":
            # An old link can show the disposition while it is still readable.
            # Completed discoveries never return to the queue or a delivery.
            if not detail or row["state"] not in {"tracked","ignored","known","incorrect"}:
                return False
            item.update(muted=True, unread=False)
            if row["state"] == "tracked" and body.get("tracked"):
                item.update(question_id=body["tracked"],original_channel="follow_review")
        if body.get("linked_finding"):
            linked = s.one(db, TABLE, "finding_id=? AND kind<>'history'", body["linked_finding"])
            if linked["state"] != "proposed":
                return False
            item.update(finding_id="", question_id=body["linked_question"])
        item.update(
            title=body["question"],
            summary=body["minimum_check"],
            verified=False,
            scientific_status="unverified",
            important=True,
            urgent=False,
            pending=False,
            level=2,
        )
        return True
    except _INVALID:
        return False


def visible(db, s, row, h, now, *, detail=False):
    key = row["finding_id"]
    body = json.loads(row["body"])
    if body["generation"] != h["generation"]:
        raise LookupError()
    item = {
        "finding_id": key,
        "revision": row["revision"],
        "watermark": body["watermark"],
        "updated_at": row["updated_at"],
        "state": _status(db, s, key, row, body, now),
        "scientific_status": "unverified",
        "tracked": body.get("tracked", ""),
    }
    try:
        sources = _resolve(db, s, row, body, h, now)
    except _INVALID:
        return dict(
            item, state="stale", question="原始依据已变化，暂不可采纳", decision_at_stake="请先核对原件。"
        )
    item.update(
        question=body["question"],
        decision_at_stake=body["decision_at_stake"],
        via=body["via"],
        minimum_check=body["minimum_check"],
        important=body["ranking"]["notify"],
    )
    if detail:
        if usage := finding_journey.project(db, s, row, body, h):
            item["usage"] = usage
        if item["state"] == "proposed":
            from .followups import for_finding
            preview = for_finding(db, s, row, body, sources)
            if preview:
                item["follow_preview"] = preview
        from .history_reasoning import why
        item["why_now"] = why(body.get("purpose")) or (
            "前一次核对的依据已更新，按新记录重新比较后仍有需要区分的解释。"
            if body["origin_revision"] > 1
            else {
                "composition": "回顾两次评测时发现，整体表现和样本占比一起变化。分组核对可以区分两种解释。",
                "contrast": "回顾时发现可比较的记录给出了不同方向，值得核对其适用条件。",
                "measured": "已有记录和实测结果可以相互核对，可能影响下一步选择。",
            }.get(body.get("purpose"), "本轮首次把这些记录放在一起核对，发现了可以用现有资料区分的两种解释。")
        )
        item.update(
            {
                k: body[k]
                for k in (
                    "claims",
                    "alternatives",
                    "stop_when",
                    "unknowns",
                    "counter_refs",
                    "scope",
                    "request_id",
                )
            }
        )
        item["sources"] = [
            {
                "ref_id": f"R{i}",
                "source_id": src.ident,
                "kind": src.role,
                "domain": src.domain,
                "label": _LABEL[src.domain],
                "version": src.version,
            }
            for i, src in enumerate(sources, 1)
        ]
    return item


def _last_usage(db, s, control):
    current = db.execute(
        f"SELECT request_id FROM {history_index.CHECKS} WHERE {SCOPE_WHERE} "
        "AND request_id<>'' AND state<>'retired' ORDER BY updated DESC LIMIT 1",
        s.scope,
    ).fetchone()
    if not current:
        return None
    with control.db() as ledger:
        if not ledger:
            return None
        entry = ledger.execute(
            f"""SELECT request_id,created,state,tokens,reserved_tokens FROM research_usage WHERE {ACCOUNT}
               AND workspace_id=? AND research_id=? AND material LIKE 'history:%'
               AND request_id=? AND state<>'void'""",
            (*s.scope, current[0]),
        ).fetchone()
        return dict(entry) if entry else None


def overview(s, *, after=0, before=0, limit=20, now=None):
    now = time.time() if now is None else now
    from ..server import research_access, research_authority

    control = research_authority.account_for(s)
    with s.transaction() as db:
        if schema_version(db) < 30:
            return {"enabled": False, "status": "off", "items": [], "watermark": 0}
        try:
            h = access.current(s)
        except Blocked as exc:
            if str(exc) == "history_disabled":
                cfg, _, _, _ = control.preferences()
                selected = any((p.workspace_id, p.research_id) == s.scope[2:] for p in cfg.projects)
                return {
                    "enabled": False,
                    "status": "off",
                    "items": [],
                    "watermark": 0,
                    "available": access.capabilities()["available"],
                    "configured": selected and cfg.frequency != "never",
                    "workspace_id": s.workspace_id,
                    "title": s.one(db, "research_projects", "1", columns="title")["title"]
                    if selected
                    else "",
                }
            raise LookupError() from None
        state = history_index.progress(db, s)
        status = state["phase"] if state else "pending"
        cfg, _, _, _ = control.preferences()
        if not access.plan_allows(db, s) or cfg.paused_until > now:
            status = "paused"
        usage = _last_usage(db, s, control)
        project = research_access.project_status(control, s) or {}
        rows = db.execute(
            f"SELECT * FROM {TABLE} WHERE {SCOPE_WHERE} AND kind='history' "
            "AND json_extract(body,'$.linked_finding') IS NULL "
            "AND json_extract(body,'$.generation')=? AND json_extract(body,'$.watermark')>? "
            "AND json_extract(body,'$.watermark')<? ORDER BY json_extract(body,'$.watermark') DESC LIMIT ?",
            (*s.scope, h["generation"], after, before or 2**63 - 1, limit + 1),
        ).fetchall()
        items = [visible(db, s, r, h, now) for r in rows[:limit]]
        counts = list(
            db.execute(
                f"SELECT state,reason,count(*) AS n FROM {history_index.CHECKS} WHERE {SCOPE_WHERE} "
                "AND state<>'retired' GROUP BY state,reason",
                s.scope,
            )
        )
        active = sum(r["n"] for r in counts if r["state"] in ("selected", "reserved", "submitted"))
        remaining = active + sum(r["n"] for r in counts if r["state"] in ("queued", "waiting"))
        model_at = access.model_floor(control, s.scope[2:], project.get("next_check"))
        due = history_index.next_due(db, s, h, now, model_at=model_at)
        earliest = None
        if due is not None:
            from .autonomy import next_check

            target = next((p for p in cfg.projects if (p.workspace_id, p.research_id) == s.scope[2:]), None)
            if target:
                earliest = next_check(cfg, max(due, now), 0, target)
        stats = state["stats"] if state else {}
        reasons = {}
        for r in counts:
            if r["reason"]:
                reasons[r["reason"]] = reasons.get(r["reason"], 0) + r["n"]
        access.current(s, expected=h["generation"])
        # Completing the index does not finish the analysis. In particular the
        # in-flight lease deadline is not a date for another model request.
        if active and status != "paused":
            status, earliest = "reviewing", None
        elif status == "idle":
            if remaining:
                status = "waiting"
            elif not rows and not before and not after:
                status = "exhausted" if stats.get("coverage") else "empty"
        return {
            "enabled": True,
            "workspace_id": s.workspace_id,
            "title": s.one(db, "research_projects", "1", columns="title")["title"],
            "grant_revision": access.recipient_revision(h),
            "status": status,
            "coverage": stats.get("coverage", {}),
            "errors": stats.get("errors", {}),
            "excluded": stats.get("excluded", 0),
            "excluded_by_reason": stats.get("excluded_by_reason", {}),
            "scanned": stats.get("scanned", 0),
            "items": items,
            "remaining": remaining,
            "last_scan": stats.get("completed"),
            "next_check": earliest,
            "blocked": project.get("blocked"),
            "reasons": reasons,
            "latest_usage": usage,
            "budget": project or None,
            "timezone": project.get("timezone"),
            "watermark": items[0]["watermark"] if items else after,
            "next_before": items[-1]["watermark"] if len(rows) > limit else 0,
        }


def _access(s):
    try:
        return access.current(s)
    except _INVALID:
        raise LookupError("此课题未开启历史回顾") from None


def detail(s, key, *, ref_id=None):
    h = _access(s)
    now = time.time()
    with s.transaction() as db:
        row, body = _load(db, s, key, h)
        if ref_id is not None:
            data = _resolve(db, s, row, body, h, now)
            for i, src in enumerate(data, 1):
                if f"R{i}" == ref_id:
                    return {
                        "ref_id": ref_id,
                        "text": src.text,
                        "domain": src.domain,
                        "kind": src.role,
                        "version": src.version,
                    }
            raise LookupError()
        return visible(db, s, row, h, now, detail=True)


def act(s, key, cmd, *, now=None):
    h = _access(s)
    now = time.time() if now is None else now
    req = dict(finding_id=key, **cmd.model_dump(exclude_none=True))
    if (cmd.action == "follow") != bool(cmd.preview_digest):
        raise ValueError("请先查看本次复查条件")
    with s.transaction(write=True) as db:
        row, body = _load(db, s, key, h)
        sources = _resolve(db, s, row, body, h, now)
        replay = prior(db, s.scope, cmd.operation_id, "history_action", req)
        if replay:
            return replay
        require_version(row["revision"], cmd.expected_revision)
        if row["state"] == "tracked":
            raise Conflict("这个问题已经跟踪")
        action = cmd.action
        if action in {"track", "follow"} and row["state"] != "proposed":
            raise Conflict("请先恢复这条发现")
        state = {
            "ignore": "ignored",
            "known": "known",
            "incorrect": "incorrect",
            "restore": "proposed",
            "track": "tracked",
            "follow": "tracked",
            "snooze": "proposed",
        }[action]
        body["until"] = ""
        if action in {"track", "follow"}:
            qid = _match(db, s, body["question"])
            if qid and action == "follow":
                raise Conflict("已有相关问题，请打开原问题核对跟踪方式")
            if not qid:
                ids = {
                    src.locator["id"]
                    for src in sources
                    if src.locator["kind"] in ("input", "experiment", "batch", "hypothesis", "finding")
                }
                draft = QuestionDraft(
                    text=body["question"],
                    purpose=body["decision_at_stake"],
                    missing_info=body["minimum_check"],
                    origin_refs=sorted(ids),
                )
                q = questions._write(db, s, draft, state="tracking")
                qid = q["question_id"]
                _edges(db, s, body["refs"], ("question", qid, str(q["revision"])))
                provenance.edge(
                    db,
                    s,
                    ("history", key, str(body.get("origin_revision", 1))),
                    ("question", qid, str(q["revision"])),
                    "depends",
                    "本人跟踪",
                    manual=True,
                )
                if action == "follow":
                    from .followups import start_finding
                    start_finding(db, s, q, row, body, sources, cmd, now)
            body["tracked"] = qid
        elif action == "snooze":
            from ..server.research_authority import account_for
            from .agenda import same_local_time

            if cmd.later == "change":
                body["until"] = "next_change"
            else:
                settings, _, _, _ = account_for(s).preferences()
                stamp = same_local_time(now, settings.timezone, 7 if cmd.later == "week" else 1)
                body["until"] = datetime.fromtimestamp(stamp, UTC).isoformat()
        new = row["revision"] + 1
        body["watermark"] = _stamp(db, s, key, new)
        notice_row = s.one(db, "research_notices", "merge_key=?", "history:" + key, required=False)
        if notice_row:
            version = 0 if action in ("snooze", "restore") else notice_row["version"]
            notifications.NoticeInbox(**s.owner)._mark(db, notice_row, version)
            db.execute(
                f"UPDATE research_notice_state SET snoozed_until=?,revision=revision+1 WHERE {SCOPE_WHERE} "
                "AND notice_id=? AND recipient=?",
                (body["until"], *s.scope, notice_row["notice_id"], s.user_id),
            )
            wake.stage(db, "notice", s.scope)
        db.execute(
            f"UPDATE {TABLE} SET revision=?,state=?,body=?,updated_at=? WHERE {SCOPE_WHERE} AND finding_id=?",
            (new, state, canonical_json(body), utc_now_iso(), *s.scope, key),
        )
        access.current(s, expected=h["generation"])
        result = {
            "finding_id": key,
            "state": state if action != "snooze" else "snoozed",
            "revision": new,
            "tracked": body["tracked"],
        }
        finding_journey.observe(db, s, key, body, new, action)
        receipt(db, s.scope, cmd.operation_id, "history_action", req, result)
        return result
