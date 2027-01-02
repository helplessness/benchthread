"""A read-only, revocable projection. No inference, job submission or re-analysis on read."""

from __future__ import annotations

import json
import time
from functools import lru_cache

from . import (
    execution,
    followups,
    history_access,
    history_findings,
    inquiry,
    inquiry_view,
    paper_queries,
    question_execution,
    questions,
)
from .decision_schema import SCOPE_WHERE
from .decision_store import digest
from .history_sources import Reader
from .read_service import ResearchReadService
from .schema import schema_version

VERSION = "research-study/1"
LEVELS = ("可追溯来源", "具备复跑材料", "已经独立复跑")
_REVIEW = {
    "pending": "待本人同意，未执行",
    "deferred": "已暂缓，未执行",
    "rejected": "已拒绝，未执行",
    "withdrawn": "已撤销，未执行",
    "approved": "已同意，待受理",
    "cancelled": "已取消",
    "failed": "未完成",
    "unknown": "回执待对账",
    "void": "未执行",
    "submitted": "已提交，待回执",
    "validated": "回执已核验",
    "invalid": "结果未通过核对",
    "stale": "依据已变化，停止引用",
    "running": "处理中",
}
_GAPS = {
    "counter",
    "incompatible",
    "ambiguous",
    "offset",
    "residual",
    "scope",
    "unresolved",
}


def _receipts(db, s, follow, analysis):
    """Keep unsuccessful and earlier attempts alongside the current result."""
    rows = db.execute(
        f"""SELECT * FROM {execution.OFFERS} WHERE {SCOPE_WHERE} AND generation=0
            AND json_extract(specification,'$.question_id')=?
            AND json_extract(specification,'$.follow_revision')=? ORDER BY sequence DESC""",
        (*s.scope, follow["question_id"], follow["revision"]),
    )
    for row in rows:
        spec = json.loads(row["specification"])
        if digest(spec) != row["binding"] or spec["access"] != follow["generation"]:
            yield {"state": "stale", "label": _REVIEW["stale"]}
            continue
        data = question_execution.public(db, s, row, spec)
        state = data.get("result_state") or data.get("job_state") or data["state"]
        if (
            data.get("unavailable")
            or not data.get("inputs")
            or (
                "analysis" in spec
                and state == "validated"
                and (not analysis or analysis["job_id"] != data.get("job_id"))
            )
        ):
            state = "stale"
        result = {
            "state": state,
            "label": _REVIEW.get(state, "尚无可引用结果"),
            "as_of": data["updated_at"],
            "job": data.get("job_id") or "",
            "charge": data.get("charge"),
            "target": data["target_version"],
            "locator": digest(
                [row["offer_id"], row["binding"], state, data.get("job_id")]
            ),
        }

        if state != "stale":
            result.update(inputs=[v["sha256"] for v in spec["inputs"]])
            if method := data.get("analysis"):
                result["method"] = {
                    k: method[k]
                    for k in (
                        "method",
                        "title",
                        "metric",
                        "scope",
                        "labels",
                        "stop",
                        "source",
                        "source_digest",
                        "lines",
                        "environment",
                        "environment_digest",
                        "verification",
                        "registry",
                        "exploratory",
                    )
                }
        if state == "validated":
            link = s.one(db, question_execution.JOBS, "offer_id=?", row["offer_id"])
            result["artifact"] = json.loads(link["receipt"])["artifact"]
        yield result


def available(owner):
    """A read-only link from the workspace brief, even on a quiet day."""
    from .store import ResearchEventStore

    if not followups.enabled(24):
        return []
    db = ResearchEventStore.read_connection(owner["workdir"])
    if db is None:
        return []
    try:
        if schema_version(db) < 34:
            return []
        return [
            dict(r)
            for r in db.execute(
                """SELECT p.research_id,p.title FROM research_projects p
                WHERE p.tenant_id=? AND p.user_id=? AND p.workspace_id=? AND p.status<>'archived'
                AND EXISTS(SELECT 1 FROM research_questions q WHERE q.tenant_id=p.tenant_id
                  AND q.user_id=p.user_id AND q.workspace_id=p.workspace_id AND q.research_id=p.research_id)
                ORDER BY p.title,p.research_id""",
                (owner["tenant_id"], owner["user_id"], owner["workspace_id"]),
            )
        ]
    finally:
        db.close()


def _history(db, s, row, view, now):
    """Re-resolve every cited version, including the 11th and later step."""
    h, run, follow = inquiry_view._bind(db, s, row["question_id"], row["revision"], now)
    steps = db.execute(
        f"SELECT * FROM {inquiry.STEPS} WHERE {SCOPE_WHERE} AND run_id=? AND position<=? ORDER BY position",
        (*s.scope, run["run_id"], run["turn"]),
    )
    records = []
    with Reader(db, s, h, history_findings._root(), now) as reader:
        for step in steps:
            item = inquiry_view._record(db, s, reader, follow, step)
            if not item.get("unavailable"):
                refs = json.loads(step["refs"])
                for src, ref in zip(item["sources"], refs["refs"], strict=True):
                    src["locator"] = digest(
                        [s.scope, ref, refs.get("proofs", {}).get(ref["id"])]
                    )
                item["evidence"] = digest(
                    [
                        step["position"],
                        step["sealed"],
                        step["prediction"],
                        step["result"],
                        item["sources"],
                    ]
                )
                item["prediction_digest"] = digest(
                    [
                        step["snapshot"],
                        step["direction"],
                        json.loads(step["prediction"]),
                    ]
                )
            records.append(item)
    evidence = paper_queries.details(db, s, h, run, now, actions=False).get(
        "investigation"
    )
    return {
        "follow_revision": row["revision"],
        "as_of": view["as_of"],
        "steps": records,
        "phase": view["phase"],
        "reason": view["stop_reason"],
        "basis": view["basis"],
        "change": view["change"],
        "next": view["next"],
        "counter": view["counter"],
        "investigation": evidence,
        "analysis": view.get("analysis"),
        "attempts": list(_receipts(db, s, row, view.get("analysis"))),
    }


@lru_cache(maxsize=384)
def _index(version, positions, stances, statuses):
    """Only digest keys, ordinals and fixed categories are cached. No evidence text or grants."""
    counters = tuple(p for p, opposed, _, _ in positions if opposed)
    conflicts = tuple(
        i
        for i, stance in enumerate(stances)
        if stance
        in {
            "opposes",
            "withdrawn",
            "correction",
            "mismatch",
        }
    )
    incomplete = any(lost for *_, lost in positions)
    failed = any(
        k in ("stale", "unknown", "invalid", "failed", "cancelled") for k in statuses
    )
    changed = any(change for _, _, change, _ in positions)
    return counters, conflicts, incomplete, failed, changed


def _organize(s, data, authority):
    version = digest([VERSION, s.scope, authority, data])
    steps = data["steps"]
    lit = data.get("investigation") or {}
    counters, conflicts, incomplete, failed, changed = _index(
        version,
        tuple(
            (
                step["position"],
                step.get("reason") in _GAPS
                or any(src["counter"] for src in step.get("sources", [])),
                bool(step.get("changed")),
                bool(step.get("unavailable")),
            )
            for step in steps
        ),
        tuple(r["stance"] for r in lit.get("refs", [])),
        tuple(o["state"] for o in data["attempts"]),
    )
    limits = []
    if lit.get("conflict") or conflicts:
        limits.append("文献中有反例、更正或适用条件不符，不能据此推断本题原因。")
    if counters or data.get("counter") or data.get("reason") in _GAPS:
        limits.append("保留相反结果和竞争解释，先核对适用范围。")
    if failed:
        limits.append("有未完成或不可引用的核对，不能当作零结果。")
    if (
        incomplete
        or lit.get("state") == "stale"
        or lit.get("errors")
        or lit.get("required")
    ):
        limits.append("部分依据不可用，结论仅覆盖可核对的原件。")
    if data.get("analysis") and data["analysis"].get("excluded"):
        limits.append("配对只覆盖匹配成功的样本，不能外推至未匹配部分。")
    if not steps:
        limits.append("尚无可逐项追溯的研究判断。")
    return {
        **data,
        "version": version,
        "limits": limits,
        "counter_steps": list(counters),
        "counter_papers": list(conflicts),
        "changed": changed,
        "partial": incomplete or not steps,
        "review": LEVELS[0] if any(t.get("sources") for t in steps) else "待核对来源",
    }


def _chapter(db, s, q, now):
    qid = q["question_id"]
    row = followups.get(db, s, qid)
    is_history = (row and row["finding_id"]) or s.one(
        db,
        "research_dependencies",
        "consumer_type='question' AND consumer_id=? AND source_type IN ('history_source','history') LIMIT 1",
        qid,
        required=False,
    )
    question = questions.question_view(q)
    result = {
        "question_id": qid,
        "revision": q["revision"],
        "title": q["text"],
        "purpose": q["purpose"],
        "deadline": question["revisit_when"].get("review_at", ""),
        "tracking": q["tracking_state"],
        "steps": [],
        "attempts": [],
        "forecast": None,
        "analysis": None,
        "investigation": None,
        "change": "保留原问题，等待可核对的依据",
        "next": q["missing_info"],
        "as_of": q["created_at"],
    }
    authority = ""
    shared = set()
    if is_history:
        if not row or row["state"] != "active":
            raise LookupError()
        view = followups.detail(db, s, q)
        follow = view.get("followup", {})
        if not follow.get("forecast") or follow["state"] == "unavailable":
            raise LookupError()
        authority = row["generation"]
        result["forecast"] = follow["forecast"]
        if view.get("inquiry"):
            result.update(_history(db, s, row, view["inquiry"], now))
            shared = {
                x["locator"]
                for step in result["steps"]
                for x in step.get("sources", ())
                if x["label"] == "课题记录"
            }
        else:
            result["change"] = "已封存初始预测，尚无可追溯的多轮结论"
    return _organize(s, result, authority), shared, authority


def project(s, qid=""):
    """Limit a topic report to verified original neighbours, never fuzzy string matches."""
    now = time.time()
    if not followups.enabled(24):
        raise LookupError()
    with s.transaction() as db:
        if schema_version(db) < 34:
            raise LookupError()
        brief = ResearchReadService(**s.owner).get_brief(s.research_id)
        rows = db.execute(
            f"""WITH latest AS (SELECT max(sequence) seq FROM research_questions
                WHERE {SCOPE_WHERE} GROUP BY question_id)
                SELECT q.* FROM research_questions q JOIN latest ON q.sequence=latest.seq
                ORDER BY q.sequence DESC""",
            s.scope,
        ).fetchall()
        chapters = []
        bindings = set()
        seen = set()
        partial = False
        neighbors = set()
        if qid:
            rows.sort(key=lambda r: r["question_id"] != qid)
            if not rows or rows[0]["question_id"] != qid:
                raise LookupError()
        for q in rows:
            if qid and q["question_id"] != qid and not neighbors:
                break
            try:
                item, shared, authority = _chapter(db, s, q, now)
            except followups.UNAVAILABLE:
                if qid == q["question_id"]:
                    raise LookupError() from None
                partial = partial or not qid
                continue
            if qid == q["question_id"]:
                neighbors = shared
            elif qid and not neighbors.intersection(shared):
                continue
            # Only fold exact duplicates. A dissent, failed attempt or change of scope survives.
            key = digest(
                [
                    sorted(shared),
                    item["title"],
                    item["purpose"],
                    item["change"],
                    item["tracking"],
                    item["deadline"],
                    item["forecast"],
                    item["next"],
                    item["steps"],
                    item["attempts"],
                    item["investigation"],
                ]
            )
            if key in seen:
                continue
            seen.add(key)
            if authority:
                bindings.add(authority)
            chapters.append(item)
        for generation in bindings:
            history_access.current(s, expected=generation)
        chapters.sort(
            key=lambda c: (
                not bool(c["counter_steps"] or c["counter_papers"] or c["changed"]),
                not bool(c["attempts"]),
                c["question_id"] != qid,
            )
        )
        identity = {
            "schema": VERSION,
            "scope": "question" if qid else "project",
            "question_id": qid,
            "title": brief["research"]["title"],
            "goal": brief["checkpoint"]["goal"] or brief["research"]["description"],
            "revision": max((c["revision"] for c in chapters), default=0),
            "partial": partial or any(c["partial"] for c in chapters),
        }
        binding = digest(
            [
                s.scope,
                identity,
                brief["checkpoint"]["revision"],
                [c["version"] for c in chapters],
            ]
        )
        return {
            **identity,
            "derived": True,
            "binding": binding,
            "chapters": chapters,
            "export_available": bool(
                chapters
                and ResearchReadService(**s.owner).settings.research_pack_active
            ),
            "levels": list(LEVELS),
            "review": LEVELS[0]
            if any(c["review"] == LEVELS[0] for c in chapters)
            else "待核对来源",
            "notice": "仅含当前可见的依据。没有独立复跑记录，查看或导出不会发起实验。",
        }
