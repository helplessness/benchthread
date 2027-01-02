"""On-demand, owner-scoped pilot reconciliation. No prompts, readings, review text or recipients."""

from __future__ import annotations

from collections import Counter, defaultdict
import json
import time

from .autonomy import ACTIVE_STATES
from .decision_schema import SCOPE_WHERE
from .decision_store import digest
from .execution import OPS, OFFERS, preference
from .notifications import timestamp


def _elapsed(now, value):
    return max(0, int(now - timestamp(value))) if value else 0


def _activity(db, s):
    def histogram(table, column, condition="", params=()):
        return {
            k or "unknown": v
            for k, v in db.execute(
                f"SELECT {column},count(*) FROM {table} WHERE {SCOPE_WHERE} {condition} GROUP BY 1",
                (*s.scope, *params),
            )
        }

    decisions = "research_route_decisions"
    reviews = histogram(decisions, "json_extract(body,'$.review.action')", "AND kind='review'")
    actions = histogram(decisions, "json_extract(body,'$.action')", "AND kind<>'review'")
    checks = histogram(decisions, "json_extract(body,'$.reason_codes[0]')", "AND kind<>'review'")
    raw, versions, pending = db.execute(
        f"SELECT count(*) FILTER(WHERE kind='change'),count(*) FILTER(WHERE kind='notice'),"
        f"count(*) FILTER(WHERE kind='change' AND state='rebuild') FROM {OPS} WHERE {SCOPE_WHERE}",
        s.scope,
    ).fetchone()
    cards = db.execute(f"SELECT count(*) FROM research_notices WHERE {SCOPE_WHERE}", s.scope).fetchone()[0]
    feedback = histogram("research_notice_state", "feedback", "AND recipient=? AND feedback<>''", (s.user_id,))
    return dict(
        actions=actions,
        reasons=checks,
        reviews=reviews,
        changes=raw,
        versions=versions,
        cards=cards,
        rebuilding=pending,
        feedback=feedback,
        user_seconds=None,
        recall_denominator=None,
    )


def _dispatch(db, s, now, run_id):
    """Join durable receipts by operation ID. Never start a reader that repairs workflow files."""
    by_group = defaultdict(Counter)
    total, issues = Counter(), Counter()
    accepted, seen, recent = set(), set(), []
    oldest, waiting = 0, 0
    decisions = {
        r[0]: r[1]
        for r in db.execute(
            f"SELECT decision_id,json_extract(body,'$.action') FROM research_route_decisions WHERE {SCOPE_WHERE}",
            s.scope,
        )
    }
    proofs = {
        r["operation_id"]: r
        for r in db.execute(
            f"SELECT operation_id,binding_digest,response_ref FROM {OPS} WHERE {SCOPE_WHERE} AND kind='consent'",
            s.scope,
        )
    }
    operations = {
        r["operation_id"]: r
        for r in db.execute(f"SELECT * FROM {OPS} WHERE {SCOPE_WHERE} AND kind='dispatch'", s.scope)
    }
    linked = {
        r[0]: r[1:]
        for r in db.execute(
            f"SELECT experiment_id,workflow_run_id,status,frozen_at FROM research_experiments WHERE {SCOPE_WHERE} "
            "AND created_by='research_dispatch'",
            s.scope,
        )
    }
    for offer in db.execute(f"SELECT * FROM {OFFERS} WHERE {SCOPE_WHERE} ORDER BY sequence DESC", s.scope):
        proof = proofs.get("@consent:" + offer["offer_id"])
        authorization = json.loads(proof["response_ref"]) if proof else {}
        state = offer["state"]
        if state in ("pending", "deferred", "waiting_goal"):
            waiting = max(waiting, _elapsed(now, offer["updated_at"]))
        spec = json.loads(offer["specification"])
        mode = authorization.get("mode", "unapproved")
        group = by_group[mode, spec["template"], spec["method"]]
        group[state] += 1
        total[state] += 1
        if digest(spec) != offer["binding"]:
            issues["changed_offer"] += 1
        op = operations.get(offer["dispatch_id"])
        if not op:
            if offer["dispatch_id"]:
                issues["missing_operation"] += 1
            continue

        operation, run, child = op["operation_id"], op["reserved_run_id"], op["reserved_experiment_id"]
        facts = json.loads(op["response_ref"])
        decision_id = op["decision_id"]
        if operation in seen:
            issues["shared_operation"] += 1
        seen.add(operation)
        if (
            not proof
            or proof["binding_digest"] != op["binding_digest"]
            or authorization.get("actor") != s.user_id
            or authorization.get("notice_id") != offer["notice_id"]
            or mode not in ("once", "limited")
            or mode != facts.get("mode")
        ):
            issues["consent_mismatch"] += 1
        expected = {"independent": "CONCLUDE", "sampling": "BRANCH"}.get(spec["method"])
        if (
            not expected
            or decisions.get(decision_id) != expected
            or offer["decision_id"] != decision_id
            or offer["binding"] != op["binding_digest"]
            or facts.get("offer_id") != offer["offer_id"]
            or digest(spec["payload"]) != op["request_digest"]
        ):
            issues["decision_mismatch"] += 1
        if op["state"] not in ("void", "settled"):
            total["outstanding"] += 1
            oldest = max(oldest, _elapsed(now, op["created_at"]))
        if facts.get("accepted_at"):
            total["accepted"] += 1
            if run in accepted or decision_id in accepted:
                issues["duplicate_acceptance"] += 1
            accepted.update([run, decision_id])
            if linked.get(child, (None,))[0] != run:
                issues["missing_link"] += 1
        if op["state"] == "settled":
            if (
                state != "settled"
                or not facts.get("accepted_at")
                or not facts.get("acceptance")
                or not facts.get("settled_at")
                or child not in linked
                or linked[child][1] != "completed"
                or not linked[child][2]
            ):
                issues["incomplete_receipt"] += 1
            if facts.get("reserved") != spec.get("cost") or facts.get("result", {}).get("actual") != facts.get(
                "reserved"
            ):
                issues["cost_mismatch"] += 1
        if (not run_id or run == run_id) and len(recent) < 20:
            recent.append(
                dict(
                    run_id=run,
                    operation_id=operation,
                    experiment_id=child,
                    mode=mode,
                    decision_id=decision_id,
                    notice_id=offer["notice_id"],
                    state=op["state"],
                    accepted=bool(facts.get("accepted_at")),
                    updated=op["updated_at"],
                )
            )
    if missing := set(operations) - seen:
        issues["orphaned_operation"] = len(missing)
    return dict(
        totals=total,
        errors=issues,
        oldest_seconds=oldest,
        waiting_seconds=waiting,
        recent=recent,
        groups=[dict(mode=k[0], template=k[1], method=k[2], states=counts) for k, counts in by_group.items()],
    )


def _account(s, now):
    from ..server.research_authority import account_for

    usage, outcomes = Counter(), []
    amounts = defaultdict(Counter)
    with account_for(s).db() as db:
        if db:
            for r in db.execute(
                f"SELECT state,reserved_tokens,tokens,reserved_micros,micros,currency,created "
                f"FROM research_usage WHERE {SCOPE_WHERE} AND state<>'void'",
                s.scope,
            ):
                usage["requests"] += 1
                usage[r["state"]] += 1
                if r["state"] in ACTIVE_STATES:
                    usage["oldest_seconds"] = max(usage["oldest_seconds"], max(0, int(now - r["created"])))
                elif r["state"] == "settled":
                    balance = amounts[r["currency"] or "unknown"]
                    for name in ("tokens", "micros"):
                        estimate, actual = r["reserved_" + name], r[name]
                        if estimate is None or actual is None:
                            balance["unknown_" + name] += 1
                        else:
                            balance["actual_" + name] += actual
                            balance["released_" + name] += max(0, estimate - actual)
                            balance["overrun_" + name] += max(0, actual - estimate)
            outcomes = [
                dict(channel=c, state=v, count=n)
                for c, v, n in db.execute(
                    f"SELECT channel,state,count(*) FROM research_deliveries WHERE {SCOPE_WHERE} GROUP BY 1,2",
                    s.scope,
                )
            ]
    return dict(usage=usage, settlement=amounts, deliveries=outcomes)


def overview(s, *, run_id=""):
    now = time.time()
    with s.transaction(review=True) as db:
        report = dict(
            mode=preference(db, s)["mode"], activity=_activity(db, s), dispatch=_dispatch(db, s, now, run_id)
        )
    # Never hold project and account transactions across a read of the other.
    return dict(**report, account=_account(s, now), at=now)
