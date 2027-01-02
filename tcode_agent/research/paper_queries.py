"""Once per locked question snapshot. Existing history consent is local-only."""

from __future__ import annotations

import json
import time
from dataclasses import asdict
from typing import Literal

from pydantic import Field

from . import (
    followups,
    history_access,
    inquiry,
    inquiry_view,
    notifications,
    paper_local,
    paper_requests,
    wake,
)
from . import inquiry_branches as branches
from . import paper_evidence as facts
from .decision_models import Key, Write
from .decision_schema import SCOPE_WHERE
from .decision_store import Conflict, digest, insert, prior, receipt
from .models import canonical_json
from .schema import schema_version

TABLE = branches.BATCHES
RETENTION = 30 * 86400
PERMIT_SECONDS = 86400
PHASES = ("waiting", "converged")
INVALID = (
    "mix",
    "withdrawn",
    "abstained",
    "scope",
    "coverage",
    "already_checked",
    "unavailable",
    "unknown",
    "needs_consent",
    "receipt_unknown",
    "no_progress",
    "no_check",
)


class PaperAction(Write):
    action: Literal["query", "document", "defer", "revoke"]
    binding: Key
    confirm_once: bool = Field(default=False, strict=True)


def enabled(db):
    return (
        schema_version(db) >= 34
        and inquiry.enabled()
        and followups.enabled(20)
        and followups.enabled(21)
    )


def _binding(s, run, plan):
    return digest(
        [
            s.scope,
            run["run_id"],
            run["snapshot"],
            run["generation"],
            run["turn"],
            facts.METHOD,
            plan,
        ]
    )


def _add(
    db,
    s,
    run,
    gap,
    now,
    *,
    mode="local",
    permit=None,
    control=0,
    previous=None,
    due=None,
):
    d = branches.Direction
    choices = (
        [d("conditions", "original"), d("library", "knowledge", required=False)]
        if mode == "local"
        else [d("conditions", "original"), d("literature", "paper")]
    )
    expires = previous["expires"] if previous else now + RETENTION
    prior_refs = json.loads(previous["outcome"])["refs"] if previous else []
    plan = {
        "gap": gap,
        "mode": mode,
        "permit": permit,
        "control": control,
        "follow": run["follow_revision"],
        "expires": min(expires, now + PERMIT_SECONDS) if previous else expires,
        "previous": previous["batch_id"] if previous else "",
        "previous_seal": digest(previous["outcome"]) if previous else "",
        "candidates": prior_refs if mode == "document" else [],
        "directions": [asdict(c) for c in choices],
    }
    operation = digest([s.scope, run["run_id"], run["snapshot"], facts.METHOD, mode])
    batch = {
        "batch_id": operation,
        "run_id": run["run_id"],
        "question_id": run["question_id"],
        "generation": run["generation"],
        "snapshot": run["snapshot"],
        "position": run["turn"],
        "binding": _binding(s, run, plan),
        "revision": previous["revision"] + 1 if previous else 1,
        "plan": canonical_json(plan),
        "operation": operation,
        "state": "queued",
        "due": due or now,
        "expires": expires,
        "updated": now,
    }
    insert(db, TABLE, s.scope, **batch)
    branches.define(db, s, batch, choices, now)
    wake.stage(db, "question", s.scope, run["revision"])
    return batch


def erase(db, s, run, *, except_snapshot=""):
    if schema_version(db) < 34:
        return
    args = (*s.scope, run["run_id"], except_snapshot)
    where = f"{SCOPE_WHERE} AND run_id=? AND snapshot<>? AND state NOT IN ('revoked','expired')"
    # Preserve deduplication tombstones. The separate usage ledger never stores document text.
    db.execute(
        f"DELETE FROM {branches.TABLE} WHERE {SCOPE_WHERE} AND batch_id IN "
        f"(SELECT batch_id FROM {TABLE} WHERE {where})",
        (*s.scope, *args),
    )
    db.execute(
        f"UPDATE {TABLE} SET state='revoked',claim='',lease_until=0,due=0,"
        f"outcome='{{}}',plan='{{}}',revision=revision+1 WHERE {where}",
        args,
    )


def last(db, s, run):
    return s.one(
        db,
        TABLE,
        "run_id=? AND snapshot=? ORDER BY revision DESC,rowid DESC LIMIT 1",
        run["run_id"],
        run["snapshot"],
        required=False,
    )


def sealed(db, s, run, now):
    if not enabled(db):
        return
    run = s.one(db, inquiry.RUNS, "run_id=?", run["run_id"])
    erase(db, s, run, except_snapshot=run["snapshot"])
    if (
        run["phase"] not in PHASES
        or run["reason"] in INVALID
        or not run["turn"]
        or run["idle"] >= 2
        or last(db, s, run)
    ):
        return
    projection = json.loads(run["projection"])
    if projection.get("observation") in INVALID or projection.get("stage") in {
        "return",
        "plan",
    }:
        return
    latest = inquiry.step(db, s, run)
    directions = json.loads(latest["prediction"]).get("directions", [])
    chosen = next((v for v in directions if v["key"] == "literature"), None)
    if not chosen:
        return
    gap = next((k for k, v in facts.TOPICS.items() if v[0] == chosen["check"]), None)
    if not gap:
        return
    _add(db, s, run, gap, now)


def _current(db, s, batch, now, *, work=False):
    if (
        not enabled(db)
        or now >= batch["expires"]
        or batch["state"] in {"revoked", "expired"}
    ):
        raise Conflict("本次核对已失效")
    plan = json.loads(batch["plan"])
    h, run, row = inquiry_view._bind(db, s, batch["question_id"], plan["follow"], now)
    if (
        run["run_id"] != batch["run_id"]
        or run["phase"] not in PHASES
        or run["snapshot"] != batch["snapshot"]
        or run["turn"] != batch["position"]
        or row["dirty"]
        or run["generation"] != batch["generation"]
        or batch["binding"] != _binding(s, run, plan)
    ):
        raise Conflict("原题版本已变化")
    if work:
        q = s.question(db, row["question_id"])
        if (
            q["tracking_state"] != "tracking"
            or not history_access.plan_allows(db, s)
            or plan["expires"] <= now
        ):
            raise Conflict("本次许可已暂停或过期")
        history_access.check_work(s, h, now)
    if batch["state"] in {"sealed", "deferred"}:
        _outcome(s, h, batch)
    return h, run, row


def _outcome(s, h, batch):
    info = json.loads(batch["outcome"])
    if "seal" not in info or info["seal"] != digest(
        [batch["binding"], {k: v for k, v in info.items() if k != "seal"}]
    ):
        raise Conflict("请重新核对本次调查")
    paper_local.verify(s, h, info["refs"])
    return info


def _control(s):
    from ..server import research_authority

    return research_authority.account_for(s)


def _action_binding(batch):
    return digest([batch["binding"], batch["state"], batch["revision"], "withdraw"])


def _preview_key(ref):
    if (
        ref.get("doc_id")
        and ref.get("original")
        and ref.get("proof")
        and ref.get("location")
    ):
        return digest(
            [ref["revision"], ref["doc_id"], ref["location"]["segment"], ref["proof"]]
        )


def _public(ref):
    return {
        k: v
        for k, v in ref.items()
        if k not in {"original", "proof", "family", "revision", "parent"}
    } | {
        "key": ref["revision"],
        "preview_key": _preview_key(ref),
        "verified": bool(ref.get("proof") and ref["location"]),
    }


def paper_preview(s, qid, key, revision, highlight):
    from ..server.paper_pdf_preview import highlighted_pdf

    def read_current():
        now = time.time()
        with s.transaction() as db:
            h, run, _ = inquiry_view._bind(db, s, qid, revision, now)
            if not enabled(db) or not (batch := last(db, s, run)):
                raise LookupError()
            _current(db, s, batch, now)
            info = (
                _parent(db, s, batch, h)
                if batch["state"] in {"queued", "active"}
                else json.loads(batch["outcome"])
            )
            item = next(
                (r for r in info.get("refs", []) if _preview_key(r) == key), None
            )
            if not item or "knowledge" not in h["sources"]:
                raise LookupError()
            history_access.current(s, expected=h["generation"])
            return item

    ref = read_current()
    data = paper_local.read_pdf(s, ref)
    loc = ref["location"]
    annotated = highlighted_pdf(data, loc["page"], loc["quote"]) if highlight else None
    if read_current() != ref:
        raise Conflict("请重新核对引用")
    return annotated or data, bool(annotated)


def details(db, s, h, run, now, *, actions=True):
    if (
        not enabled(db)
        or not (batch := last(db, s, run))
        or batch["state"] in ("expired", "revoked")
    ):
        return {}
    try:
        _current(db, s, batch, now)
        if batch["state"] in ("queued", "active"):
            info = _parent(db, s, batch, h)
        else:
            info = _outcome(s, h, batch)
        plan = json.loads(batch["plan"])
        compact = {
            key: info[key]
            for key in (
                "coverage",
                "errors",
                "summary",
                "disposition",
                "alignment",
                "directions",
                "checked",
                "independent",
                "missing",
                "required",
                "conflict",
                "unresolved",
            )
            if key in info
        }
        if check := info.get("recheck"):
            compact["recheck"] = {
                k: check[k]
                for k in ("passages", "revised", "conditions", "local_counter")
            }
        compact.update(
            state=batch["state"],
            purpose=facts.TOPICS[plan["gap"]][0],
            mode=plan["mode"],
            refs=[_public(r) for r in info.get("refs", [])],
            requests=_how_many(db, s, run),
            expires=batch["expires"],
            revoke_binding=_action_binding(batch),
        )
        if actions and batch["state"] == "sealed":
            binding, permit, _, _ = _preview(db, s, batch, run, info, _control(s), now)
            if permit and history_access.plan_allows(db, s):
                history_access.check_work(s, h, now)
                if s.question(db, run["question_id"])["tracking_state"] == "tracking":
                    compact.update(permit=permit, binding=binding)
        if not actions:
            compact.pop("revoke_binding", None)
        return {"investigation": compact}
    except followups.UNAVAILABLE:
        return {
            "investigation": {
                "state": "stale",
                "summary": "原件或范围已变化，已停止引用。",
                "refs": [],
                **({"revoke_binding": _action_binding(batch)} if actions else {}),
            }
        }


def action(s, qid, cmd, *, now=None):
    from .question_execution import retire_analysis

    now = time.time() if now is None else now
    retire_disabled(s)
    request = {"question": qid, **cmd.model_dump()}
    with s.transaction(write=True) as db:
        replay = prior(db, s.scope, cmd.operation_id, "paper", request)
        if replay:
            return replay
        if not enabled(db):
            raise LookupError()
        h, run, _ = inquiry_view._bind(db, s, qid, cmd.expected_revision, now)
        batch = last(db, s, run)
        if not batch or batch["state"] in {"expired", "revoked"}:
            raise Conflict("该次核对已失效")
        if cmd.action == "revoke":
            if cmd.binding != _action_binding(batch):
                raise Conflict("撤回范围已变化")
            erase(db, s, run)
            retire_analysis(db, s, qid=qid)
            state = "revoked"
        else:
            _current(db, s, batch, now)
            info = _outcome(s, h, batch)
            control = _control(s)
            binding, permit, rev, due = _preview(db, s, batch, run, info, control, now)
            if not permit or binding != cmd.binding or batch["state"] != "sealed":
                raise Conflict("授权内容已变化，请刷新后核对")
            if cmd.action == "defer":
                db.execute(
                    f"UPDATE {TABLE} SET state='deferred',updated=? WHERE {SCOPE_WHERE} AND batch_id=?",
                    (now, *s.scope, batch["batch_id"]),
                )
                state = "deferred"
            else:
                if (
                    not cmd.confirm_once
                    or not history_access.plan_allows(db, s)
                    or s.question(db, qid)["tracking_state"] != "tracking"
                    or cmd.action
                    != ("query" if permit["mode"] == "metadata" else "document")
                ):
                    raise Conflict("请本人核对本次查询范围")
                history_access.check_work(s, h, now)
                allowed = {
                    k: v
                    for k, v in permit.items()
                    if k not in {"valid_seconds", "preview_expires"}
                }
                retire_analysis(db, s, qid=qid)
                _add(
                    db,
                    s,
                    run,
                    info["gap"],
                    now,
                    mode=permit["mode"],
                    permit=allowed,
                    control=rev,
                    previous=batch,
                    due=due,
                )
                state = "queued"
        result = {"state": state}
        receipt(
            db, s.scope, cmd.operation_id, "paper", request, result, question_id=qid
        )
        wake.stage(db, "question", s.scope)
        return result


def _next(db, s, now):
    if not enabled(db):
        return
    return s.one(
        db,
        TABLE,
        "state IN ('queued','active') AND due<=? AND lease_until<=? ORDER BY due,updated,batch_id LIMIT 1",
        now,
        now,
        required=False,
    )


def _clean(db, s, now):
    # Keep only irreversible lookup identifiers, no PDF, paragraph or user content.
    q = f"{SCOPE_WHERE} AND expires<=? AND state NOT IN ('expired','revoked')"
    db.execute(
        f"DELETE FROM {branches.TABLE} WHERE {SCOPE_WHERE} AND batch_id IN "
        f"(SELECT batch_id FROM {TABLE} WHERE {q})",
        (*s.scope, *s.scope, now),
    )
    db.execute(
        f"UPDATE {TABLE} SET state='expired',claim='',lease_until=0,due=0,plan='{{}}',outcome='{{}}' WHERE {q}",
        (*s.scope, now),
    )


def retire_disabled(s):
    """Consume rollback during normal recovery. A later re-enable cannot revive a permit."""
    if all(followups.enabled(stage) for stage in (13, 15, 17, 19, 20, 21, 23)):
        return
    from . import execution as ex
    from . import question_execution as offers

    def pending(db):
        return schema_version(db) >= 34 and (
            (
                not enabled(db)
                and s.one(
                    db,
                    TABLE,
                    "state NOT IN ('expired','revoked') LIMIT 1",
                    required=False,
                    columns="batch_id",
                )
            )
            or s.one(
                db,
                ex.OFFERS,
                offers.PENDING
                + " AND json_type(specification,'$.analysis')='object' LIMIT 1",
                required=False,
                columns="offer_id",
            )
        )

    with s.transaction() as db:
        if not pending(db):
            return
    with s.transaction(write=True) as db:
        if not enabled(db):
            runs = db.execute(
                f"SELECT DISTINCT run_id FROM {TABLE} WHERE {SCOPE_WHERE} AND state NOT IN ('expired','revoked')",
                s.scope,
            ).fetchall()
            for run in runs:
                erase(db, s, run)
        if not enabled(db) or not followups.enabled(23) or not followups.enabled(15):
            offers.retire_analysis(db, s)


def advance(control, s, now):
    """One due batch per existing per-owner pass. No thread or timer remains while idle."""
    retire_disabled(s)
    start = time.monotonic()

    def clock():
        return now + time.monotonic() - start

    with s.transaction() as db:
        if not enabled(db) or not history_access.plan_allows(db, s):
            return
        if not _next(db, s, now) and not s.one(
            db,
            TABLE,
            "expires<=? AND state NOT IN ('expired','revoked') LIMIT 1",
            now,
            required=False,
        ):
            return
    with s.transaction(write=True) as db:
        _clean(db, s, now)
        item = _next(db, s, now)
        if not item or not (batch := branches.claim(db, s, item, now)):
            return

    def guard(db, b, t):
        return _guard(db, s, b, t, control)

    def read(source, branch, clock):
        def check():
            with s.transaction() as db:
                branches.validate(db, s, batch, clock(), branch=branch)
                return guard(db, batch, clock())

        h = check()
        plan = json.loads(batch["plan"])
        if source == "original":
            with s.transaction() as db:
                run = s.one(db, inquiry.RUNS, "run_id=?", batch["run_id"])
            return paper_local.check_conditions(s, h, run, plan["gap"], clock())
        if source == "knowledge":
            return paper_local.library(s, h, plan["gap"], check)
        if source == "paper":
            return paper_requests.Requests(
                control, s, batch, branch, clock, guard
            ).run()
        raise Conflict("不支持的调查方向")

    try:
        outcome = branches.run(
            s,
            batch,
            clock,
            guard=guard,
            fetch=read,
            evaluate=lambda _, data: data,
            merge=lambda db, b, rows, t: _merge(db, s, b, rows, t, control),
        )
        if (
            outcome
            and outcome.get("gap") in ("paired", "strata")
            and followups.enabled(23)
        ):
            from .question_execution import suggest

            suggest(s, batch["question_id"], clock())
        return outcome
    except followups.UNAVAILABLE:
        with s.transaction(write=True) as db:
            current = s.one(
                db,
                TABLE,
                "batch_id=? AND state='active' AND claim=?",
                batch["batch_id"],
                batch["claim"],
                required=False,
            )
            if current:
                db.execute(
                    f"DELETE FROM {branches.TABLE} WHERE {SCOPE_WHERE} AND batch_id=?",
                    (*s.scope, current["batch_id"]),
                )
                db.execute(
                    f"""UPDATE {TABLE} SET state='revoked',claim='',lease_until=0,due=0,plan='{{}}',outcome='{{}}'
                    WHERE {SCOPE_WHERE} AND batch_id=?""",
                    (*s.scope, current["batch_id"]),
                )
        return


def _parent(db, s, batch, h):
    plan = json.loads(batch["plan"])
    if not plan["previous"]:
        return {}
    previous = s.one(db, TABLE, "batch_id=? AND state='sealed'", plan["previous"])
    if (
        digest(previous["outcome"]) != plan["previous_seal"]
        or previous["snapshot"] != batch["snapshot"]
        or previous["run_id"] != batch["run_id"]
        or previous["generation"] != batch["generation"]
    ):
        raise Conflict("上一阶段依据已变化")
    return _outcome(s, h, previous)


def _how_many(db, s, run):
    return sum(
        entry["count"]
        for row in db.execute(
            f"SELECT attempts FROM {TABLE} WHERE {SCOPE_WHERE} AND run_id=? AND snapshot=?",
            (*s.scope, run["run_id"], run["snapshot"]),
        )
        for entry in json.loads(row["attempts"])
    )


def _permission(db, s, run, batch, info):
    mode = info["mode"]
    if (
        mode == "document"
        or batch["state"] != "sealed"
        or info["coverage"] in ("unknown", "revoked")
        or mode == "local"
        and (info["independent"] or "library" in info["missing"])
        or "conditions" in info["required"]
        or info["conflict"]
    ):
        return
    return paper_requests.proposal(
        s,
        info["gap"],
        "metadata" if mode == "local" else "document",
        info["refs"],
        facts.MAX_REQUESTS - _how_many(db, s, run),
    )


def _status(control, s, now):
    view = control.view(now=now)
    proj = next(
        (
            p
            for p in view["project_usage"]
            if (p["workspace_id"], p["research_id"]) == s.scope[2:]
        ),
        None,
    )
    return view["revision"], proj.get("next_check") if proj else None


def _preview(db, s, batch, run, info, control, now):
    permit = _permission(db, s, run, batch, info)
    rev, due = _status(control, s, now)
    expires = min(batch["expires"], batch["updated"] + 7 * 86400)
    if permit and (
        not due or due >= min(now + PERMIT_SECONDS, expires) or now >= expires
    ):
        permit = None
    binding = digest(
        [
            batch["binding"],
            batch["revision"],
            batch["state"],
            info.get("seal"),
            permit,
            rev,
            expires,
        ]
    )
    if permit:
        permit = {**permit, "valid_seconds": PERMIT_SECONDS, "preview_expires": expires}
    return binding, permit, rev, due


def _guard(db, s, batch, now, control):
    h, run, _ = _current(db, s, batch, now, work=True)
    plan = json.loads(batch["plan"])
    if plan["mode"] != "local":
        from .history_index import require_current

        require_current(db, s, h, control.root)
        batch = s.one(db, TABLE, "batch_id=?", batch["batch_id"])
        prev = _parent(db, s, batch, h)
        allowed = paper_requests.proposal(
            s,
            plan["gap"],
            plan["mode"],
            prev["refs"],
            facts.MAX_REQUESTS
            - _how_many(db, s, run)
            + sum(x["count"] for x in json.loads(batch["attempts"])),
        )
        if (
            not allowed
            or allowed != plan["permit"]
            or plan["control"] != control.preferences()[1]
            or plan["gap"] != prev["gap"]
        ):
            raise Conflict("检索词、范围、预算或服务已变化")
    return h


def _changes(db, s, batch, info, previous, now):
    if (
        not info["refs"]
        or not info["independent"]
        or info["required"]
        or info["disposition"] == previous.get("disposition")
    ):
        return
    row = followups.get(db, s, batch["question_id"])
    notifications.publish(
        db,
        s,
        {
            "kind": "decision",
            "committed": True,
            "verified": True,
            "important": True,
            "changes_choice": True,
            "event_id": batch["batch_id"],
            "question_id": row["question_id"],
            "decision_id": row["decision_id"],
            "reason": "follow_review",
            "title": "原问题的核对方法有了新依据",
            "summary": "已合并方法依据与限制，打开原题查看。",
            "facts": [batch["snapshot"], info["disposition"]],
            "original_channel": "research_literature",
        },
    )


def _merge(db, s, batch, rows, now, control):
    h = _guard(db, s, batch, now, control)
    plan = json.loads(batch["plan"])
    prev = _parent(db, s, batch, h)
    local = next(r for r in rows if r["branch"] == "conditions")
    local_result = json.loads(local["result"])
    other = next(r for r in rows if r["branch"] != "conditions")
    found = json.loads(other["result"])
    info = branches.reduce_results(
        rows, previous=prev.get("refs", ()), limit=facts.LIMIT
    )
    citations = info["refs"]
    paper_local.verify(s, h, citations)
    disputed = (
        info["conflict"]
        or local_result.get("contrary")
        or any(r["stance"] in ("opposes", "withdrawn", "correction") for r in citations)
    )
    if disputed or any(r.get("location") for r in citations):
        from . import inquiry_challenge

        run = s.one(db, inquiry.RUNS, "run_id=?", batch["run_id"])
        check = inquiry_challenge.check_papers(
            plan["gap"], paper_local.originals(db, s, h, run, now), citations
        )
        info.update(recheck=check)
        if check["revised"]:
            # Recompute from the corrected passages exactly once, never re-query
            # the source or ask a model to vote away an adverse result.
            info.update(branches.summarize(citations, facts.LIMIT))
            disputed = True
        if disputed or check["local_counter"]:
            disputed = info["unresolved"] = True
    disposition = (
        "disputed" if disputed else "waiting" if info["unresolved"] else "method"
    )
    summary = {
        "disputed": "发现方法限制或相反依据，先核实样本范围与定义。仍不能据此归因。",
        "waiting": "仍缺可核对的依据。摘要和题名只能提供线索。",
        "method": "有可借鉴的方法，仍需本课题的独立对照。",
    }[disposition]
    if plan["gap"] == "paired":
        summary += " 还需核实同一样本在两版标签下的结果。"
    info.update(
        gap=plan["gap"],
        mode=plan["mode"],
        coverage=found.get("coverage", other["state"]),
        errors=found.get("errors", []),
        summary=summary,
        disposition=disposition,
        alignment=local_result.get("alignment", "unconfirmed"),
        checked=now,
        directions=[
            {"key": r["branch"], "state": r["state"], "required": bool(r["required"])}
            for r in rows
        ],
    )
    info["seal"] = digest([batch["binding"], info])
    db.execute(
        f"""UPDATE {TABLE} SET outcome=?,state='sealed',updated=?,claim='',lease_until=0,
               due=0 WHERE {SCOPE_WHERE} AND batch_id=? AND claim=?""",
        (canonical_json(info), now, *s.scope, batch["batch_id"], batch["claim"]),
    )
    _changes(db, s, batch, info, prev, now)
    wake.stage(db, "question", s.scope, batch["revision"])
    return info
