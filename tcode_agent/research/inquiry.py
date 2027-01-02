"""Opt-in inquiry lifecycle, serialized by the existing follow-up lease and scheduler."""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from . import followups, history_access, history_findings, history_index
from . import inquiry_memory as memory
from . import inquiry_plan as plan
from .decision_schema import SCOPE_WHERE
from .decision_store import Conflict, digest, insert
from .history_sources import Reader
from .models import canonical_json
from .schema import schema_version

RUNS = "research_inquiry_runs"
STEPS = "research_inquiry_steps"
CHECKS = history_index.CHECKS


def enabled(*, model=False):
    return all(
        followups.enabled(k) for k in ((13, 17, 18, 19) if model else (13, 17, 19))
    )


def opted(row):
    return row and row["finding_id"] and json.loads(row["rule"]).get("inquiry") is True


def eligible_filter():
    # Leave unfinished work dirty across a deployment rollback. Its original
    # deadline becomes eligible again without another material upload or scan.
    return "" if enabled() else "AND json_extract(rule,'$.inquiry') IS NOT 1"


def project_offer(s, run, now):
    """Finish the post-commit projection. prepare() deduplicates by the action, not a lease."""
    from .question_execution import suggest

    if not enabled(model=True):
        return
    offer = suggest(s, run["question_id"], now)
    with s.transaction(write=True) as db:
        db.execute(
            f"""UPDATE {RUNS} SET due=0,reason=? WHERE {SCOPE_WHERE}
                  AND run_id=? AND snapshot=? AND phase='decision' AND due>0""",
            (
                "needs_consent" if offer else "preview_unavailable",
                *s.scope,
                run["run_id"],
                run["snapshot"],
            ),
        )


def recover_offer(db, s, now):
    if schema_version(db) < 33 or not enabled(model=True):
        return
    return s.one(
        db,
        RUNS,
        "phase='decision' AND due>0 AND due<=? ORDER BY due LIMIT 1",
        now,
        required=False,
    )


def current(db, s, follow):
    return s.one(
        db,
        RUNS,
        "question_id=? AND follow_revision=? AND phase<>'closed'",
        follow["question_id"],
        follow["revision"],
        required=False,
    )


def step(db, s, run, position=None):
    return s.one(
        db, STEPS, "run_id=? AND position=?", run["run_id"], position or run["turn"]
    )


def claim(db, s, row, key, until):
    if opted(row) and enabled():
        db.execute(
            f"UPDATE {RUNS} SET claim=?,lease_until=? WHERE {SCOPE_WHERE} "
            "AND question_id=? AND follow_revision=? AND phase<>'closed'",
            (key, until, *s.scope, row["question_id"], row["revision"]),
        )


def unlock(db, s, row):
    if opted(row):
        db.execute(
            f"UPDATE {RUNS} SET claim='',lease_until=0 WHERE {SCOPE_WHERE} "
            "AND question_id=? AND claim=?",
            (*s.scope, row["question_id"], row["claim"]),
        )


def _retire(db, s, run):
    if not run or not run["turn"]:
        return
    latest = step(db, s, run)
    if not latest["check_id"] or latest["sealed"]:
        return
    db.execute(
        f"UPDATE {CHECKS} SET state='stale',reason='source_changed' WHERE {SCOPE_WHERE} "
        "AND check_id=? AND state IN ('queued','waiting') AND request_id=''",
        (*s.scope, latest["check_id"]),
    )
    db.execute(
        f"UPDATE {STEPS} SET state='withheld' WHERE {SCOPE_WHERE} "
        "AND run_id=? AND position=?",
        (*s.scope, run["run_id"], run["turn"]),
    )


def close(db, s, qid):
    if schema_version(db) < 33:
        return
    run = s.one(db, RUNS, "question_id=? AND phase<>'closed'", qid, required=False)
    if run:
        from .paper_queries import erase

        erase(db, s, run)
        _retire(db, s, run)
        db.execute(
            f"UPDATE {RUNS} SET phase='closed',reason='stopped',projection='{{}}',"
            f"claim='',lease_until=0,due=0,revision=revision+1 WHERE {SCOPE_WHERE} AND run_id=?",
            (*s.scope, run["run_id"]),
        )


def reschedule(db, s, q, until):
    """A temporary pause may move an unsent check, never an in-flight receipt or approval."""
    if schema_version(db) < 33:
        return
    row = followups.get(db, s, q["question_id"])
    if not opted(row):
        return
    run = current(db, s, row)
    if not run:
        return
    latest = step(db, s, run)
    if latest["check_id"] and not latest["sealed"]:
        db.execute(
            f"""UPDATE {CHECKS} SET due=?,coverage=json_set(coverage,'$.question',?)
                 WHERE {SCOPE_WHERE} AND check_id=? AND state IN ('queued','waiting') AND request_id=''""",
            (until, q["revision"], *s.scope, latest["check_id"]),
        )


def _authority(db, s, row, h, q):
    if (
        not enabled()
        or not opted(row)
        or row["state"] != "active"
        or not h.get("inquiry")
        or row["generation"] != h["generation"]
        or row["content_revision"] != q["content_revision"]
        or q["tracking_state"] not in {"tracking", "snoozed"}
    ):
        raise Conflict("持续跟踪或分析范围已变化")
    card, body = history_findings._load(db, s, row["finding_id"], h)
    base = json.loads(row["baseline"])
    if (
        card["state"] == "stale"
        or body.get("tracked") != row["question_id"]
        or body.get("origin_revision") != base["origin"]
        or body.get("refs") != base["refs"]
        or digest(followups._forecast(body)) != base.get("forecast_digest")
    ):
        raise Conflict("原件或预测版本已变化")
    return body


@dataclass
class Draft:
    revision: int
    question: int
    stage: str
    snapshot: str
    packet: dict
    prediction: dict
    outcome: dict
    phase: str
    reason: str
    idle: int
    counter: list
    model: bool = False
    comparison: dict = field(default_factory=dict)


def _prior(run):
    if not run:
        return None
    packet = json.loads(run["projection"])
    return packet.get("opposition")


def _offer_possible(db, s, locked):
    from .question_inputs import choose

    try:
        pair, choices = choose(db, s, locked)
        return bool(pair or choices)
    except (ValueError, LookupError):
        return False


def _compare(first, prediction, ev, now):
    """Report eliminated predictions, never score a pre-existing receipt as prospective."""
    from .notifications import timestamp

    result = ev.result
    if not result.get("observed"):
        return {}
    design = prediction.get("design") or {}
    if design.get("applicability") != first["snapshot"] or not first["sealed"]:
        raise Conflict("未找到原先封存的核对条件")
    compared = plan.compare_reading(design, result["reason"])
    if not compared:
        raise Conflict("本次读数不能对应到事前预测")
    original_roots = {r["root"] for r in json.loads(first["refs"])["refs"]}
    measured = {r["root"] for r in result.get("refs", ())}
    dates = {src.ref()["root"]: src.observed_at for src in ev.items}
    later = len(measured) == 2 and not original_roots.intersection(measured)
    try:
        later = later and all(
            first["sealed"] < timestamp(dates.get(k, "")) <= now for k in measured
        )
    except (TypeError, ValueError, OverflowError):
        later = False
    return dict(
        compared,
        design=digest(design),
        sealed=first["sealed"],
        timing="approved" if result.get("reading") else "later" if later else "archive",
        # A match to a conditional prediction alone is not proof of external efficacy.
        efficacy_verified=False,
    )


def prepare(db, s, row, h, q, projected, root, now):
    """One read snapshot per wake. The second step may inspect a new relationship without a new upload."""
    body = _authority(db, s, row, h, q)
    base = json.loads(row["baseline"])
    grouped = json.loads(row["rule"])["kind"] == "composition"
    run = current(db, s, row)
    version = run["revision"] if run else 0
    last = step(db, s, run) if run else None
    attempts = (history_index.progress(db, s) or {}).get("stats", {}).get("attempts", 0)
    expectations = followups._forecast(body)
    with Reader(db, s, h, root, now, background=True) as reader:
        locked = reader.verify(base["refs"])
        if not run:
            pool = plan.candidates(grouped, locked, forecast=expectations)
            selected, shadow = plan.choose(pool, attempts=attempts)
            snapshot = digest(
                [
                    s.scope,
                    row["generation"],
                    row["revision"],
                    row["content_revision"],
                    base["prediction"],
                    sorted(memory.family(x) for x in locked),
                    plan.METHOD,
                ]
            )
            prediction = plan.lock(
                expectations, grouped, pool, selected, shadow, snapshot
            )
            return Draft(
                version,
                q["revision"],
                "plan",
                snapshot,
                memory.bundle(locked),
                prediction,
                {},
                "next" if selected else "waiting",
                "locked" if selected else "no_check",
                1,
                [],
            )
        prior_opposition = _prior(run)
        withdrawn = run["reason"] == "withdrawn"
        try:
            ev = memory.collect(reader, row, locked, projected, prior_opposition)
        except (LookupError, Conflict):
            # A former counter-record is missing. Never proceed as though it did not exist.
            if not prior_opposition:
                raise
            ev = memory.collect(reader, row, locked, projected)
            withdrawn = True
        # An unrelated refresh cannot silently erase an unresolved counterexample.
        if withdrawn and not ev.counter:
            ev.blocked = "withdrawn"
            ev.result = {
                "status": "review",
                "reason": "withdrawn",
                "summary": "此前的反例已更正或撤回，应先核对替代依据。",
            }
        first = step(db, s, run, 1)
        forecast = json.loads(first["prediction"])
        comparison = _compare(first, forecast, ev, now)
        snapshot = digest(
            [
                s.scope,
                row["generation"],
                row["revision"],
                row["content_revision"],
                base["prediction"],
                ev.signature(),
                plan.METHOD,
            ]
        )
        outcome = ev.result
        why = outcome["reason"]
        from . import analysis_methods

        method = (analysis_methods.intent(locked, outcome)
                  if grouped and analysis_methods.enabled(db) and not ev.blocked and not ev.counter else None)
        potential = grouped and not method and why == "missing" and _offer_possible(db, s, locked)
        # A previously unseen proposal cannot be inferred from the model's wording.
        # Only an actual, eligible manifest can turn a missing reading into an offer.
        snapshot = digest([snapshot, potential])
        mismatch = why in {"incompatible", "ambiguous"}
        pool = plan.candidates(
            grouped,
            ev.items,
            bool(ev.counter),
            expectations,
            incompatible=mismatch and not ev.counter,
        )
        selected, shadow = plan.choose(pool, attempts=attempts)
        prediction = dict(
            forecast,
            selected=selected.key if selected else "",
            shadow=shadow,
            directions=[x.record() for x in pool],
        )
        if method:
            prediction["analysis"] = method
        gained = bool(
            outcome.get("observed") or ev.retrieved or ev.counter or why == "new_record"
        )
        unchanged = run["snapshot"] == snapshot
        # A stage anomaly without a shareable counterpart is a local stop.
        # Do not ask a reviewer to assess a conflict it cannot see.
        mismatch_visible = mismatch and (
            len(ev.items) > len(locked)
            or len(locked) >= 2
            and memory.conflict(*locked[:2])
        )
        model = (
            potential
            or bool(method and h["model_sources"] and analysis_methods.reviewable(db, s, method, locked))
            or bool(ev.counter)
            or (not grouped and (ev.retrieved or why == "new_record"))
            or bool(mismatch_visible)
        )
        if method and not h["model_sources"] and not ev.counter and not mismatch:
            model = False
        model = (
            model
            and not outcome.get("reading")
            and ev.blocked not in {"coverage", "withdrawn"}
        )
        # A model may cross-check the evidence, never override a deterministic stop.
        reason = why
        phase = "converged" if comparison else "waiting"
        idle = 0 if gained else min(plan.NO_GAIN, run["idle"] + 1)
        if model:
            if any(
                src.domain not in h["model_sources"] or src.derived for src in ev.items
            ):
                reason, model = "scope", False
            else:
                phase, reason = "queued", "cross_check"
        elif method and why == "missing":
            idle, reason = 1, "method_check"
        elif idle >= plan.NO_GAIN and why == "missing":
            reason = "no_progress"
        if unchanged and (last["state"] != "withheld" or last["request_id"]):
            if (
                not run["projection"]
                or run["projection"] == "{}"
                or json.loads(last["refs"]) != ev.bundle
            ):
                # Only rebuild from readable equivalent evidence. Never revive a prior grant.
                return Draft(
                    version,
                    q["revision"],
                    "rebuild",
                    snapshot,
                    ev.bundle,
                    prediction,
                    outcome,
                    run["phase"],
                    run["reason"],
                    run["idle"],
                    ev.counter,
                )
            return
        if run["phase"] == "unknown":
            phase, reason, model = "unknown", "receipt_unknown", False
        return Draft(
            version,
            q["revision"],
            "challenge" if model else "evidence",
            snapshot,
            ev.bundle,
            prediction,
            outcome,
            phase,
            reason,
            idle,
            ev.counter,
            model,
            comparison,
        )


def _projection(bundle, result, *, counter, reason, stage, review=None):
    opposition = [
        (ref, obj)
        for ref, obj in zip(bundle["refs"], bundle["objects"])
        if ref["id"] in counter
    ]
    return {
        "packet": bundle,
        "opposition": (
            {"refs": [r for r, _ in opposition], "objects": [o for _, o in opposition]}
            if opposition
            else None
        ),
        "stage": stage,
        "reason": reason,
        "observation": result.get("reason", ""),
        "review": review or {},
    }


def update(
    db,
    s,
    run,
    now,
    *,
    phase,
    reason,
    projection,
    due=0,
    idle=None,
    turn=None,
    snapshot=None,
):
    changed = db.execute(
        f"""UPDATE {RUNS} SET phase=?,reason=?,turn=?,snapshot=?,projection=?,idle=?,due=?,
               revision=revision+1,updated=? WHERE {SCOPE_WHERE} AND run_id=? AND revision=? AND phase<>'closed'""",
        (
            phase,
            reason,
            turn or run["turn"],
            snapshot or run["snapshot"],
            canonical_json(projection),
            run["idle"] if idle is None else idle,
            due,
            now,
            *s.scope,
            run["run_id"],
            run["revision"],
        ),
    )
    if not changed.rowcount:
        raise Conflict("问题已有更新")
    from .paper_queries import sealed

    sealed(db, s, run, now)


def _run(db, s, row, draft, now):
    run = current(db, s, row)
    if run:
        if run["revision"] != draft.revision or run["claim"] != row["claim"]:
            raise Conflict("本轮已由其他任务处理")
        return run
    if draft.stage != "plan" or draft.revision:
        raise Conflict("研究计划已变化")
    insert(
        db,
        RUNS,
        s.scope,
        run_id=digest(
            [s.scope, row["question_id"], row["revision"], row["generation"]]
        ),
        question_id=row["question_id"],
        follow_revision=row["revision"],
        generation=row["generation"],
        objective=digest(draft.prediction["objective"]),
        phase="next",
        claim=row["claim"],
        lease_until=row["lease_until"],
        updated=now,
    )
    return current(db, s, row)


def append(
    db, s, run, draft, row, now, *, check_id="", previous="", method=plan.METHOD
):
    position = run["turn"] + 1
    operation = digest(
        [
            s.scope,
            run["run_id"],
            draft.snapshot,
            draft.stage,
            draft.prediction["selected"],
            previous,
            method,
        ]
    )
    duplicate = s.one(db, STEPS, "operation=?", operation, required=False)
    if duplicate:
        return None
    from .history_findings import _edges

    _edges(
        db, s, draft.packet["refs"], ("history_inquiry", run["run_id"], str(position))
    )
    decision = followups.get(db, s, row["question_id"])["decision_id"]
    result = {
        "phase": draft.phase,
        "reason": draft.reason,
        "counter": draft.counter,
        "outcome": draft.outcome,
        "action": draft.comparison.get("action", ""),
    }
    if draft.comparison:
        first = s.one(
            db,
            STEPS,
            "run_id=? AND json_type(result,'$.comparison')='object' "
            "ORDER BY position LIMIT 1",
            run["run_id"],
            required=False,
            columns="position,json_extract(result,'$.comparison.value') AS value",
        )
        result["comparison"] = dict(
            draft.comparison,
            first=first["position"] if first else position,
            revised=bool(first and first["value"] != draft.comparison["value"]),
        )
    insert(
        db,
        STEPS,
        s.scope,
        run_id=run["run_id"],
        position=position,
        parent=run["turn"],
        operation=operation,
        snapshot=draft.snapshot,
        direction=draft.prediction["selected"],
        stage=draft.stage,
        refs=canonical_json(draft.packet),
        prediction=canonical_json(draft.prediction),
        method=method,
        prior=row["decision_id"],
        decision=decision,
        result=canonical_json(result),
        state="queued" if check_id else "sealed",
        check_id=check_id,
        created=now,
        sealed=0 if check_id else now,
    )
    return position


def commit(db, s, row, h, q, draft, now, root):
    """Publish evidence and state together. Return the next local due time, or zero."""
    if not draft:
        return 0
    _authority(db, s, row, h, q)
    if q["revision"] != draft.question or not history_access.plan_allows(db, s):
        raise Conflict("当前问题已变化")
    with Reader(db, s, h, root, now, background=True) as reader:
        memory.verify(reader, draft.packet)
    run = _run(db, s, row, draft, now)
    phase, reason = draft.phase, draft.reason
    if draft.stage == "rebuild":
        latest = step(db, s, run)
        prior = json.loads(latest["result"])
        review = prior.get("review")
        if phase == "decision" and json.loads(latest["refs"]) != draft.packet:
            phase, reason, review = "waiting", "changed", None
        projection = _projection(
            draft.packet,
            draft.outcome,
            counter=draft.counter,
            reason=reason,
            stage=latest["stage"],
            review=review,
        )
        update(
            db,
            s,
            run,
            now,
            phase=phase,
            reason=reason,
            projection=projection,
            due=run["due"] if phase == "decision" else 0,
        )
        return 0
    _retire(db, s, run)
    repeated = s.one(
        db,
        STEPS,
        "run_id=? AND snapshot=? AND state<>'withheld' ORDER BY position DESC LIMIT 1",
        run["run_id"],
        draft.snapshot,
        required=False,
    )
    if repeated:
        # Returning to an earlier state is not permission to repeat an expensive step.
        phase, reason = "waiting", "already_checked"
        draft.phase, draft.reason, draft.model = phase, reason, False
        draft.stage = "return"
    key = (
        digest([s.scope, run["run_id"], draft.snapshot, draft.stage])
        if draft.model
        else ""
    )
    due = now + history_index.YIELD if phase == "next" else 0
    position = append(
        db,
        s,
        run,
        draft,
        row,
        now,
        check_id=key,
        previous=str(run["turn"]) if draft.stage == "return" else "",
    )
    if not position:
        return 0
    if key:
        from .inquiry_challenge import enqueue

        enqueue(db, s, run, draft, key, position, now, q)
    projection = _projection(
        draft.packet,
        draft.outcome,
        counter=draft.counter,
        reason=reason,
        stage=draft.stage,
    )
    update(
        db,
        s,
        run,
        now,
        phase=phase,
        reason=reason,
        projection=projection,
        idle=draft.idle,
        due=due,
        turn=position,
        snapshot=draft.snapshot,
    )
    return due


def guard(reader, row, *, decision=False, existing=False):
    """Resolve the original evidence, not a cached narrative, even on a passive GET."""
    run = current(reader.db, reader.s, row)
    if not run:
        if decision:
            raise Conflict("仍在核对已有资料")
        return
    if not reader.h.get("inquiry") or run["generation"] != reader.h["generation"]:
        raise Conflict("多轮研究授权已变化")
    projection = json.loads(run["projection"])
    if not projection.get("packet"):
        raise Conflict("正在恢复本题的依据")
    memory.verify(reader, projection["packet"])
    if decision:
        if (
            not existing
            and (not enabled(model=True) or run["phase"] != "decision")
            or not projection.get("review", {}).get("passed")
            or run["snapshot"] == ""
        ):
            raise Conflict("反例和检查条件尚未核对通过")
        return digest(
            [
                run["run_id"],
                run["snapshot"],
                projection["packet"],
                projection["review"]["seal"],
            ]
        )
    return run
