"""Opt-in follow-ups. A follow-up never replaces an independently registered Recheck."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path

from fastapi import HTTPException

from . import history_access, history_science, wake
from .decision_models import Recheck
from .decision_schema import SCOPE_COLUMNS, SCOPE_WHERE
from .decision_store import Conflict, digest, receipt, require_version
from .history_sources import Reader, normalize
from .models import canonical_json
from .notifications import timestamp
from .schema import schema_version

TABLE = "research_followups"
VERSION = "follow-1"
UNAVAILABLE = (
    LookupError,
    ValueError,
    OSError,
    sqlite3.Error,
    RuntimeError,
    HTTPException,
)
TITLES = {
    "composition": "等两批按来源统计的正确数，按第一批的构成复算。",
    "source_changed": "只在相关原件更新或出现可比记录时提醒核对。",
    "paired_count": "按已登记的同批样本、标签版本和门槛复核配对计数。",
    "independent_batch": "等新的独立测量批次。",
    "prediction_failed": "核对已登记的预测与后来记录的偏差。",
    "discriminate": "按登记的预测核对新证据，能分清解释时停止追加检查。",
}


def enabled(stage=13):
    # Deployment rollback, never a user preference or an execution grant.
    return os.getenv(f"TCODE_RESEARCH_R{stage}_DISABLED", "").lower() not in {
        "1",
        "true",
        "yes",
    }


def get(db, s, qid):
    if schema_version(db) < 31:
        return None
    return s.one(db, TABLE, "question_id=?", qid, required=False)


def _bound(s, *, work=False, now=None):
    from ..server import research_access, research_authority
    from .autonomy import next_check

    ctl = research_authority.account_for(s)
    cfg, _, _, grants = ctl.preferences()
    if cfg.frequency == "never":
        raise Conflict("未开启后台研究")
    p = next(
        (p for p in cfg.projects if (p.workspace_id, p.research_id) == s.scope[2:]),
        None,
    )
    if not p:
        raise Conflict("课题未获准后台分析")
    if work and next_check(cfg, now, 0, p) != now:
        raise Conflict("当前研究已暂停")
    research_access.available(ctl)
    other, grant = research_access.validate_project(ctl, p, grants)
    if Path(other.workdir).resolve() != Path(s.workdir).resolve():
        raise Conflict("工作区已变化")
    return digest(
        [grant["binding"], grant.get("input_cursor"), grants.get("model_revision")]
    )


def authority(s, row, *, work=False, now=None):
    if not enabled():
        raise Conflict("已暂停持续跟踪")
    if row["finding_id"]:
        return history_access.current(s, expected=row["generation"], work=work, now=now)
    if _bound(s, work=work, now=now) != row["generation"]:
        raise Conflict("本次授权已变化")
    return {}


def _original(db, s, key, now):
    from .history_findings import _load, _resolve

    h = history_access.current(s)
    card, body = _load(db, s, key, h)
    return card, body, _resolve(db, s, card, body, h, now)


def _kind(q, body, sources):
    if q:
        registered = Recheck.model_validate_json(q["revisit_when"])
        if registered.type != "manual":
            return registered.type
    if (
        body.get("purpose") == "composition"
        and len(sources) >= 2
        and all(history_science._counts(src) for src in sources[:2])
    ):
        return "composition"
    if sources or (q and json.loads(q["origin_refs"])):
        return "source_changed"
    return ""


def _forecast(body):
    return {
        key: body.get(key)
        for key in (
            "decision_at_stake",
            "alternatives",
            "minimum_check",
            "stop_when",
            "unknowns",
        )
    }


def _proposal(db, s, *, q=None, card=None, body=None, sources=()):
    if not enabled() or schema_version(db) < 31:
        return
    body = body or {}
    if q and q["tracking_state"] != "tracking":
        return
    old = get(db, s, q["question_id"]) if q else None
    if old and old["state"] == "active":
        return
    kind = _kind(q, body, sources)
    if not kind:
        return
    generation = body.get("generation") or _bound(s)
    label = TITLES.get(kind)
    if kind == "field_available":
        label = (
            "等已指定的字段「"
            + Recheck.model_validate_json(q["revisit_when"]).field
            + "」。"
        )
    if not label:
        return
    key = card["finding_id"] if card else ""
    qid = q["question_id"] if q else ""
    revision = q["revision"] if q else 0
    prior = old["revision"] if old else 0
    from . import history_relations

    matcher = (
        history_relations.comparison_term
        if kind == "composition"
        else history_relations.identity
    )
    baseline = {
        "refs": [src.ref() for src in sources],
        "relations": sorted({term for src in sources if (term := matcher(src))}),
        "origin": body.get("origin_revision", 0),
        "forecast_digest": digest(_forecast(body)),
        "prediction": digest(
            [
                body.get("alternatives"),
                body.get("stop_when"),
                q["revisit_when"] if q else "",
            ]
        ),
    }
    rule = {"kind": kind, "version": VERSION}
    if (
        key and schema_version(db) >= 33 and enabled(17) and enabled(19)
        and kind in {"composition", "source_changed"}
        and history_access.current(s, expected=generation).get("inquiry") is True
    ):
        rule["inquiry"] = True
        if kind == "composition":
            # Same-titled routine reports are not new readings. Match the exact
            # totals or a counterexample key, as the evidence reader does.
            opposite = {
                history_relations.opposition(term)
                for src in sources
                if (term := history_relations.identity(src))
            }
            baseline["relations"] = sorted(opposite.union(baseline["relations"]))
    signed = [
        s.scope,
        generation,
        key,
        card["revision"] if card else 0,
        qid,
        revision,
        prior,
        rule,
        baseline,
    ]
    preview = {
        "kind": kind,
        "waiting": label,
        "question_id": qid,
        "question_revision": revision,
        "preview_digest": digest(signed),
        "can_judge": kind in {"paired_count", "discriminate", "composition"},
        **({"inquiry": True} if rule.get("inquiry") else {}),
    }
    return preview, rule, baseline, generation, key


def for_finding(db, s, card, body, sources):
    from .history_findings import _match

    qid = _match(db, s, body["question"])
    if qid:
        # The earlier fuzzy duplicate filter must not grant access to an existing question.
        q = s.question(db, qid)
        return {
            "question_id": qid,
            "existing": True,
            "exact": normalize(q["text"]) == normalize(body["question"]),
        }
    result = _proposal(db, s, card=card, body=body, sources=sources)
    return result[0] if result else None


def _from_question(db, s, q, now):
    key = db.execute(
        f"""SELECT finding_id FROM research_discoveries WHERE {SCOPE_WHERE}
        AND kind='history' AND state='tracked' AND json_extract(body,'$.tracked')=?
        ORDER BY sequence DESC LIMIT 1""",
        (*s.scope, q["question_id"]),
    ).fetchone()
    if key:
        card, body, sources = _original(db, s, key[0], now)
        if normalize(q["text"]) != normalize(body["question"]):
            return
        return _proposal(db, s, q=q, card=card, body=body, sources=sources)
    # A history-derived question may outlive the grant. Do not silently reclassify it.
    if s.one(
        db,
        "research_continuation_ops",
        "kind='history_action' AND json_extract(response_ref,'$.tracked')=?",
        q["question_id"],
        columns="sequence",
        required=False,
    ):
        return
    return _proposal(db, s, q=q)


def _save(db, s, q, proposal, preview, now):
    if not proposal or proposal[0]["preview_digest"] != preview:
        raise Conflict("复查条件已经变化，请刷新后核对")
    visible, rule, baseline, generation, key = proposal
    qid = q["question_id"]
    old = get(db, s, qid)
    rev = (old["revision"] if old else 0) + 1
    if not history_access.plan_allows(db, s):
        raise Conflict("当前研究已暂停")
    if key:
        history_access.current(s, expected=generation)
    elif _bound(s) != generation:
        raise Conflict("权限已变化")
    baseline.update(
        original_rule=digest(q["revisit_when"]),
        question_revision=q["revision"],
        locked_at=now,
    )
    for table in (
        "research_decision_inputs",
        "research_history_sources",
        "research_observations",
    ):
        baseline[table] = db.execute(
            f"SELECT coalesce(max(sequence),0) FROM {table} WHERE {SCOPE_WHERE}",
            s.scope,
        ).fetchone()[0]
    fields = {
        "question_id": qid,
        "revision": rev,
        "content_revision": q["content_revision"],
        "generation": generation,
        "finding_id": key,
        "state": "active",
        "rule": canonical_json(rule),
        "baseline": canonical_json(baseline),
        "cursor": "{}",
        "due": now,
        "lease_until": 0,
        "claim": "",
        "dirty": 1,
        "last_digest": "",
        "decision_id": "",
        "result": "{}",
        "updated": now,
    }
    keys = ",".join(fields)
    updates = ",".join(f"{k}=excluded.{k}" for k in fields)
    db.execute(
        f"""INSERT INTO {TABLE}({SCOPE_COLUMNS},{keys}) VALUES({",".join("?" * (len(fields) + 4))})
      ON CONFLICT({SCOPE_COLUMNS},question_id) DO UPDATE SET {updates}""",
        (*s.scope, *fields.values()),
    )
    receipt(
        db,
        s.scope,
        f"@follow:{qid}:{rev}",
        "follow_lock",
        visible["preview_digest"],
        {
            "revision": rev,
            "condition": rule,
            "generation": generation,
            "baseline": baseline,
        },
        question_id=qid,
    )
    wake.stage(db, "question", s.scope, rev)
    return rev


def start_finding(db, s, q, card, body, sources, cmd, now):
    proposal = _proposal(db, s, card=card, body=body, sources=sources)
    return _save(db, s, q, proposal, cmd.preview_digest, now)


def action(db, s, q, cmd):
    qid = q["question_id"]
    if cmd.action == "end_follow":
        row = get(db, s, qid)
        if not row or row["state"] != "active":
            raise Conflict("本次持续跟踪已结束")
        require_version(row["revision"], cmd.follow_revision)
        stop(db, s, qid)
        return row["revision"] + 1
    now = time.time()
    return _save(db, s, q, _from_question(db, s, q, now), cmd.preview_digest, now)


def stop(db, s, qid, *, state="ended"):
    if schema_version(db) < 31:
        return
    cursor = db.execute(
        f"""UPDATE {TABLE} SET state=?, revision=revision+1, claim='',lease_until=0,
        dirty=0,due=0,updated=? WHERE {SCOPE_WHERE} AND question_id=? AND state='active'""",
        (state, time.time(), *s.scope, qid),
    )
    if cursor.rowcount:
        from .question_execution import close
        from . import inquiry

        inquiry.close(db, s, qid)
        close(db, s, qid=qid)
        wake.stage(db, "question", s.scope)


def invalidate(db, s, *, generation=None):
    if schema_version(db) < 31:
        return
    from .question_execution import close

    close(db, s, generation=generation)
    where = " AND generation=?" if generation else ""
    params = (*s.scope, generation) if generation else s.scope
    db.execute(
        f"""UPDATE {TABLE} SET state='revoked', revision=revision+1, rule='{{}}',result='{{}}',
        baseline='{{}}',cursor='{{}}',claim='',dirty=0,lease_until=0,due=0 WHERE {SCOPE_WHERE}
        AND finding_id<>'' AND state<>'revoked'{where}""",
        params,
    )
    db.execute(
        f"""DELETE FROM research_review_notes WHERE {SCOPE_WHERE}
        AND kind IN ('follow_review','follow_trial','question_readings','question_analysis','finding_use') AND json_extract(body,'$.history')=1
        {where.replace("generation=", "json_extract(body,'$.generation')=")}""",
        params,
    )
    db.execute(f"DELETE FROM research_history_terms WHERE {SCOPE_WHERE}", s.scope)
    if schema_version(db) >= 33:
        db.execute(f"DELETE FROM research_inquiry_steps WHERE {SCOPE_WHERE} AND run_id IN "
                   f"(SELECT run_id FROM research_inquiry_runs WHERE {SCOPE_WHERE}{where})",
                   (*s.scope, *params))
        db.execute(f"DELETE FROM research_inquiry_runs WHERE {SCOPE_WHERE}{where}", params)


def _verify(db, s, row, h, now):
    if row["finding_id"]:
        from .history_findings import _load, _root

        card, body = _load(db, s, row["finding_id"], h)
        base = json.loads(row["baseline"])
        forecast = _forecast(body)
        if (
            card["state"] == "stale"
            or body.get("origin_revision") != base["origin"]
            or body.get("tracked") != row["question_id"]
            or base["refs"] != body.get("refs")
            or digest(forecast) != base.get("forecast_digest")
        ):
            raise Conflict("原问题或事前预测已变化")
        with Reader(db, s, h, _root(), now) as reader:
            reader.verify(base["refs"])
            if json.loads(row["rule"]).get("inquiry"):
                from .inquiry import guard
                run = guard(reader, row)
                if (run and row["dirty"] and run["phase"] != "next"
                        and s.question(db, row["question_id"])["tracking_state"] != "snoozed"):
                    raise Conflict("关联依据已变化，正在重新核对")
            refs = json.loads(row["result"]).get("refs")
            if refs:
                reader.verify(refs)
            if note := json.loads(row["result"]).get("reading"):
                from .question_results import verified

                verified(db, s, row, note)
        return dict(**forecast, locked_at=base["locked_at"], origin=base["origin"])


def _trail(db, s, row, latest):
    """Show superseded numeric checks only for the same still readable originals.

    In particular a deletion, a new choice or a re-grant must not expose
    text or numbers from the old source. Do not read any unrelated question.
    """
    if not latest.get("observed") or not latest.get("refs"):
        return []
    ids = [r["id"] for r in latest["refs"]]
    lock = json.loads(row["baseline"])
    records = db.execute(
        f"""SELECT body FROM research_review_notes WHERE {SCOPE_WHERE}
        AND kind='follow_review' AND json_extract(body,'$.qid')=?
        AND json_extract(body,'$.generation')=? AND json_extract(body,'$.revision')=?
        ORDER BY sequence DESC LIMIT 9""",
        (*s.scope, row["question_id"], row["generation"], row["revision"]),
    )
    trail = []
    for record in records:
        note = json.loads(record[0])
        result = note["result"]
        if (
            result.get("decision_id") == row["decision_id"]
            or not result.get("observed")
            or result.get("checked_at", 0) < lock["locked_at"]
            or result.get("reading") != latest.get("reading")
            or [r["id"] for r in result.get("refs", ())] != ids
        ):
            continue
        trail.append({k: result[k] for k in ("checked_at", "observed", "reason")})
    return trail


def detail(db, s, q):
    if schema_version(db) < 31:
        return {}
    row = get(db, s, q["question_id"])
    now = time.time()
    if row and row["state"] == "active":
        kind = json.loads(row["rule"])["kind"]
        original = Recheck.model_validate_json(q["revisit_when"])
        base = {
            "revision": row["revision"],
            "kind": kind,
            "original": original.type,
            "waiting": TITLES.get(kind, "等指定字段的有效读数。"),
        }
        try:
            h = authority(s, row, now=now)
            forecast = _verify(db, s, row, h, now)
        except UNAVAILABLE:
            return {
                "followup": dict(
                    **base,
                    state="unavailable",
                    summary="依据或授权已变化，暂停使用上次判断。",
                )
            }
        latest = json.loads(row["result"])
        if forecast:
            base["forecast"] = forecast
            if not json.loads(row["rule"]).get("inquiry"):
                base["trail"] = _trail(db, s, row, latest)
            # Never return derived text from an older source without a
            # current permission proof. A numerical revision is shown above.
            latest.pop("previous", None)
        paused = (
            q["tracking_state"] == "snoozed" and timestamp(q["snoozed_until"]) > now
        )
        try:
            authority(s, row, now=now, work=True)
            paused = paused or not history_access.plan_allows(db, s)
        except UNAVAILABLE:
            paused = True
        from .inquiry_view import current
        return {
            **current(db, s, row, latest, paused),
            "followup": dict(
                **base,
                state="paused" if paused else latest.get("status", "waiting"),
                **{
                    k: latest[k]
                    for k in (
                        "summary",
                        "previous",
                        "basis",
                        "observed",
                        "change",
                        "checked_at",
                        "options",
                        "selection_digest",
                        "reason",
                        "job_id",
                    )
                    if k in latest
                },
            )
        }
    if not enabled() or q["tracking_state"] != "tracking":
        return {}
    try:
        proposal = _from_question(db, s, q, now)
    except UNAVAILABLE:
        return {}
    return {"follow_preview": proposal[0]} if proposal else {}


def mark_sources(db, s, rows, *, removed=(), compared=False):
    """Match the small input page to live dependencies, without re-opening unrelated questions."""
    if (not rows and not removed) or not enabled() or schema_version(db) < 31:
        return
    watchers = db.execute(
        f"""SELECT question_id,baseline,result,rule FROM {TABLE} WHERE {SCOPE_WHERE}
        AND state='active' AND finding_id<>''""",
        s.scope,
    ).fetchall()
    if not watchers:
        return
    changed = set(rows)
    if rows and not compared:
        keys = ",".join("?" * len(rows))
        for key, version in db.execute(
            f"""SELECT source_id,source_version FROM research_history_sources
            WHERE {SCOPE_WHERE} AND source_id IN ({keys}) AND status='active'""",
            (*s.scope, *rows),
        ):
            if rows[key]["source_version"] == version:
                changed.discard(key)
    terms = {link for key in changed for link in rows[key].get("links", ())}
    changed.update(removed)
    if not changed:
        return
    for qid, baseline, result, rule in watchers:
        base = json.loads(baseline)
        refs = [*base.get("refs", ()), *json.loads(result).get("refs", ())]
        if json.loads(rule).get("inquiry"):
            from .inquiry import current
            run = current(db, s, get(db, s, qid))
            if run:
                refs.extend(json.loads(run["projection"]).get("packet", {}).get("refs", []))
        if (
            "relations" not in base
            or terms.intersection(base["relations"])
            or any(r["id"] in changed for r in refs)
        ):
            mark(db, s, qid=qid)


def mark(db, s, *, qid="", history=False):
    if not enabled() or schema_version(db) < 31:
        return
    cond = " AND question_id=?" if qid else ""
    if history:
        cond += " AND finding_id<>''"
    params = (*s.scope, qid) if qid else s.scope
    db.execute(
        f"""UPDATE {TABLE} SET dirty=dirty+1,due=0 WHERE {SCOPE_WHERE} AND state='active'{cond}""",
        params,
    )


def next_due(db, s, now):
    if not enabled() or schema_version(db) < 31:
        return
    from . import inquiry

    dated = schema_version(db) >= 33 and inquiry.enabled(model=True)
    recovery = (f" UNION ALL SELECT due FROM {inquiry.RUNS} WHERE {SCOPE_WHERE} "
                "AND phase='decision' AND due>0" if dated else "")
    papers = schema_version(db) >= 34 and inquiry.enabled() and enabled(20) and enabled(21)
    if papers:
        recovery += (f" UNION ALL SELECT CASE WHEN state IN ('queued','active') THEN "
                     f"min(expires,max(due,min(lease_until,?))) ELSE expires END FROM research_paper_batches "
                     f"WHERE {SCOPE_WHERE} AND state NOT IN ('expired','revoked')")
    return db.execute(
        f"""SELECT min(deadline) FROM (
        SELECT max(due,min(lease_until,?)) AS deadline FROM {TABLE}
        WHERE {SCOPE_WHERE} AND state='active' AND dirty>0 {inquiry.eligible_filter()}
        {recovery})""",
        (now + 30, *s.scope, *(s.scope if dated else ()), *((now + 30, *s.scope) if papers else ())),
    ).fetchone()[0]
