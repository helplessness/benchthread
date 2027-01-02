"""Prospective validation of a categorical check. This projection never grants an action.

The design is stored with the original decision; its first readings are selected
by immutable sequence before inspecting outcomes. Re-reading rechecks provenance
without replacing a selected negative, correction or failed measurement.
"""

from __future__ import annotations

import json
import re
from collections import Counter

from . import check_selection, followups, provenance
from .decision_materials import materials
from .decision_models import CheckPlan, Recheck
from .decision_schema import SCOPE_WHERE
from .decision_store import digest, insert, uid
from .models import canonical_json, utc_now_iso
from .notifications import timestamp
from .schema import schema_version

VERSION = "conditional-check/1"
TABLE = "research_review_notes"
STATES = (
    "supported",
    "counter",
    "pending",
    "no_followup",
    "invalid",
    "duplicate",
    "inapplicable",
    "failed",
    "simulation",
    "replay",
    "unverified",
    "sufficient",
    "unresolved",
)
_LIMITS = re.compile(
    r"模拟|合成|回放|复述|重跑|模型总结|未知|故障|失败|预览|未完成|预测值|"
    r"\b(?:synthetic|mock|simulation|simulated|replay|retry|failed|preview|unknown|prediction)\b",
    re.IGNORECASE,
)


def _key(q):
    return digest([VERSION, q["question_id"], q["content_revision"]])


def _get(db, s, kind, key):
    row = s.one(db, TABLE, "kind=? AND subject=?", "check_" + kind, key, required=False)
    return json.loads(row["body"]) if row else None


def _record(db, s, stage, trial, *, source=None, **fields):
    key = trial["key"]
    stamp = utc_now_iso()
    item = dict(
        validator=VERSION,
        source="automatic",
        efficacy_verified=False,
        locked_at=stamp,
        qid=trial["qid"],
        key=key,
        **fields,
    )
    ident = uid("review")
    insert(
        db,
        TABLE,
        s.scope,
        note_id=ident,
        subject=key,
        kind="check_" + stage,
        body=canonical_json(item),
        created_at=stamp,
    )
    if source:
        provenance.edge(
            db,
            s,
            ("input", source["input_id"], source["source_version"]),
            ("review", ident, VERSION),
            "depends",
            "方法核验",
        )
    return item


def _applicability(q, rule):
    # Conservative transfer. A field name alone cannot identify the object,
    # condition, units, label definitions or version of a protocol.
    return digest(
        [
            VERSION,
            check_selection.VERSION,
            q["purpose"],
            q["text"],
            rule.field,
            rule.label_version,
            rule.description,
            rule.same_samples,
            rule.disjoint,
            rule.threshold,
            [g.model_dump() for g in rule.groups],
            rule.comparison.model_dump(),
        ]
    )


def conditional_design(plan, applicability, selection=None):
    """Shared sealed fields for both registered checks and scoped history steps."""
    return {
        "selection": selection or check_selection.select_check(plan).record(),
        "plan": plan.model_dump(),
        "applicability": applicability,
        "interpretation": check_selection.VERSION,
    }


def conditional_observation(trial, evidence, field, value):
    plan = CheckPlan.model_validate(trial["plan"])
    return check_selection.interpret(
        plan, evidence, field, {"observation": field, "value": value},
    )


def lock(db, s, q, body, decision):
    advice = body.get("check_advice")
    if (
        not advice
        or not followups.enabled(16)
        or schema_version(db) < 32
        or q["tracking_state"] != "tracking"
    ):
        return
    key = _key(q)
    if _get(db, s, "design", key):
        return
    rule = Recheck.model_validate_json(q["revisit_when"])
    plan = rule.comparison
    if not plan:
        return
    cursor = db.execute(
        f"SELECT coalesce(max(sequence),0) FROM research_decision_inputs WHERE {SCOPE_WHERE}",
        s.scope,
    ).fetchone()[0]
    outcome = rule.field or "forecast"
    if outcome in {c.key for c in plan.choices}:
        outcome = ""
    trial = {"key": key, "qid": q["question_id"]}
    _record(
        db,
        s,
        "design",
        trial,
        content_revision=q["content_revision"],
        **conditional_design(plan, _applicability(q, rule), advice),
        outcome=outcome,
        base_ids=body["input_ids"],
        decision=decision["decision_id"],
        cursor=cursor,
        label=rule.label_version,
        no_check={
            "action": advice.get("action", ""),
            "forecast": advice.get("forecast", ""),
            "reason": "sufficient" if advice["reason"] == "sufficient" else "hold",
            "remaining": advice.get("remaining", []),
            "cost": 0,
        },
        origin_cursor=q["sequence"],
    )


def _same_scope(db, s, row):
    """No answer or action fields participate in the first-occurrence test."""
    return not db.execute(
        f"""SELECT 1 FROM research_decision_inputs WHERE {SCOPE_WHERE} AND sequence<?
        AND (json_extract(payload,'$.origin')=? OR json_extract(payload,'$.sample_id')=?) LIMIT 1""",
        (*s.scope, row["sequence"], row["origin"], row["sample_id"]),
    ).fetchone()


def _kind(row):
    source = row.get("source", "") + " " + row.get("reason", "")
    if not _LIMITS.search(source):
        return ""
    if re.search(r"回放|复述|重跑|replay|retry", source, re.IGNORECASE):
        return "replay"
    if re.search(
        r"模拟|合成|synthetic|mock|simulated|simulation", source, re.IGNORECASE
    ):
        return "simulation"
    if re.search(r"故障|失败|未完成|failed", source, re.IGNORECASE):
        return "failed"
    return "unverified"


def observe(db, s, q, key):
    """Run in the original material transaction, before any evaluation or notification."""
    if (
        not q
        or q["tracking_state"] != "tracking"
        or not followups.enabled(16)
        or schema_version(db) < 32
        or '"discriminate"' not in q["revisit_when"]
    ):
        return
    trial = _get(db, s, "design", _key(q))
    if (
        not trial
        or not trial["selection"]["check"]
        or _get(db, s, "later", trial["key"])
    ):
        return
    first = _get(db, s, "first", trial["key"])
    item = materials(db, s, ids=[key]).get(key)
    field = trial["outcome"] if first else trial["selection"]["check"]
    if (
        not field
        or not item
        or item["source_type"] != "fact"
        or item["field"] != field
        or item["sequence"] <= (first or trial)["cursor"]
    ):
        return
    reason = _kind(item)
    if item.get("supersedes_id") or item.get("depends"):
        reason = "duplicate"
    if not reason and trial["label"] and item["label_version"] != trial["label"]:
        reason = "inapplicable"
    if not reason and item.get("sample_id") and not _same_scope(db, s, item):
        reason = "duplicate"
    if not reason and item.get("experiment_id"):
        rec = s.one(
            db,
            "research_experiments",
            "experiment_id=?",
            item["experiment_id"],
            required=False,
            columns="frozen_at",
        )
        if rec and rec["frozen_at"] and (first or trial).get("locked_at"):
            try:
                if timestamp(rec["frozen_at"]) <= timestamp(
                    (first or trial)["locked_at"]
                ):
                    reason = "replay"
            except (TypeError, ValueError, OverflowError):
                reason = "unverified"
    if reason:
        # Unusable declarations are counted by category. They never get to
        # supply an answer or a replacement for a previously selected input.
        skipped = dict(trial, key=digest([trial["key"], key]))
        _record(
            db,
            s,
            "excluded",
            skipped,
            source=item,
            parent=trial["key"],
            reason=reason,
            input_id=key,
        )
        return
    selected = {"input_id": key, "cursor": item["sequence"], "version": item["digest"]}
    if first:
        _record(db, s, "later", trial, source=item, **selected)
        return
    prior = materials(db, s, ids=trial["base_ids"]) if trial["base_ids"] else {}
    evidence = [
        (prior[i]["field"], prior[i]["value"]) for i in trial["base_ids"] if i in prior
    ]
    after = conditional_observation(trial, evidence, item["field"], item["value"])
    # A declared comparison cost is a planning unit, not a receipt for incurred expenses.
    _record(
        db,
        s,
        "first",
        trial,
        source=item,
        **selected,
        forecast=after.forecast,
        action=after.action,
        split=after.reason == "sufficient",
        reason=after.reason,
        actual_cost=None,
        planned_cost=trial["selection"]["cost"],
        observed_check=item["field"],
        action_changed=bool(
            after.action and after.action != trial["selection"].get("action", "")
        ),
    )


def _assess(db, s, trial, q, data, roots):
    if (
        trial["validator"] != VERSION
        or trial["interpretation"] != check_selection.VERSION
        or q["content_revision"] != trial["content_revision"]
        or q["tracking_state"] == "stopped"
    ):
        return "invalid"
    if any(i not in data or data[i].get("stale") for i in trial["base_ids"]):
        return "invalid"
    if not trial["selection"]["check"]:
        return (
            "sufficient"
            if trial["selection"]["reason"] == "sufficient"
            else "unresolved"
        )
    first = _get(db, s, "first", trial["key"])
    later = _get(db, s, "later", trial["key"])
    if not first:
        return "pending"
    for selected in (first, later):
        if not selected:
            continue
        entry = data.get(selected["input_id"])
        if (
            not entry
            or entry["question_id"] != trial["qid"]
            or entry["stale"]
            or entry.get("source_issue")
            or entry["digest"] != selected["version"]
            or entry.get("source_type") != "fact"
        ):
            return "invalid"
    if not first["split"] or not first["forecast"] or not trial["outcome"]:
        return "unresolved"
    if not later:
        return "no_followup"
    a, b = data[first["input_id"]], data[later["input_id"]]
    if (
        provenance._common(a, b)
        or a.get("experiment_id")
        and a["experiment_id"] == b.get("experiment_id")
    ):
        return "duplicate"
    if any(not entry.get("sample_id") for entry in (a, b)) or not trial["label"]:
        return "unverified"
    if not (a["label_version"] == b["label_version"] == trial["label"]):
        return "inapplicable"
    review = b.get("source_review") or {}
    if review and (
        review.get("relation") != "independent"
        or review.get("source_id") != a["input_id"]
    ):
        return "invalid"
    if not review or not b.get("independent"):
        return "unverified"
    first_source = _authentic(db, s, a, trial)
    next_source = _authentic(db, s, b, first)
    if not first_source or not next_source:
        return "unverified"
    if first_source & next_source:
        return "duplicate"
    roots.update(first_source | next_source)
    return "supported" if first["forecast"] == b["value"] else "counter"


def _authentic(db, s, item, lock):
    """An arbitrary source label or checked box cannot establish an observed outcome."""
    if not item.get("experiment_id") or _kind(item):
        return False
    record = s.one(
        db,
        "research_experiments",
        "experiment_id=?",
        item["experiment_id"],
        required=False,
        columns="workflow_run_id,frozen_at,status,metrics_json,run_snapshot_json,result_summary,parent_experiment_id",
    )
    if (
        not record
        or not record["workflow_run_id"]
        or not record["frozen_at"]
        or record["status"]
        not in ("completed", "done", "success", "succeeded", "finished")
        or _LIMITS.search(record["result_summary"] or "")
    ):
        return False
    try:
        # Do not infer chronology from insertion order. A later import of an
        # already observed outcome is not a prediction test.
        anchor = timestamp(lock.get("locked_at", ""))
        frozen = timestamp(record["frozen_at"])
        if not 0 < anchor < frozen <= timestamp(item["captured_at"]):
            return False
        snapshot = json.loads(record["run_snapshot_json"])
        metrics = json.loads(record["metrics_json"])
        if (
            not isinstance(snapshot, dict)
            or snapshot.get("workflow_run_id") != record["workflow_run_id"]
            or snapshot.get("status") != "completed"
            or not isinstance(metrics, dict)
        ):
            return False
        from ..workflow.manager import WorkflowRunManager

        run = WorkflowRunManager.get(record["workflow_run_id"], workdir=s.workdir)
        if (
            not run
            or run.status != "completed"
            or run.run_id != record["workflow_run_id"]
            or not anchor < run.created_at <= frozen
            or run.template_key != snapshot.get("template_key")
            or run.session_id != snapshot.get("session_id")
            or any(
                run.metadata.get(k) not in {None, "", v}
                for k, v in zip(
                    ("tenant_id", "user_id", "workspace_id", "research_id"), s.scope
                )
            )
            or run.metadata.get("experiment_id")
            not in {None, "", item["experiment_id"]}
            or any(
                run.metadata.get(flag)
                for flag in (
                    "simulated",
                    "simulation",
                    "replay",
                    "import_only",
                    "imported_fixture",
                )
            )
        ):
            return False
        matches = []
        for stage in snapshot.get("stages", []):
            if not isinstance(stage, dict) or stage.get("status") != "committed":
                continue
            key = stage["stage_id"]
            values = stage.get("validation")
            if (
                not values
                or not isinstance(values, dict)
                or values.get("ok") is False
                or values.get("issues")
            ):
                continue
            actual = next((v for v in run.stage_states if v.stage_id == key), None)
            if (
                not actual
                or actual.status != "committed"
                or actual.metadata.get("import_only")
                or digest(actual.validation_report) != digest(values)
                or digest(metrics.get(key)) != digest(values)
                or _LIMITS.search(stage.get("result_summary", ""))
            ):
                continue
            if key == item["field"] and values.get("kind") == "measurement":
                matches.append(values)
            if item["field"] in values:
                matches.append(values[item["field"]])
        if len(matches) != 1 or not isinstance(matches[0], dict):
            return False
        reading = matches[0]
        if (
            reading.get("kind") != "measurement"
            or reading.get("origin") != "observed"
            or reading.get("issues")
            or any(
                reading.get(k) != item[k]
                for k in ("value", "sample_id", "label_version")
            )
        ):
            return False
        roots = {
            ("run", run.run_id),
            ("experiment", item["experiment_id"]),
            ("sample", item["sample_id"]),
        }
        if record["parent_experiment_id"]:
            roots.add(("experiment", record["parent_experiment_id"]))
        for field in ("sample_root", "cohort_id", "dataset_digest"):
            if reading.get(field):
                roots.add((field, digest(reading[field])))
        return roots
    except (
        AttributeError,
        KeyError,
        TypeError,
        LookupError,
        ValueError,
        OSError,
        OverflowError,
    ):
        return False


def _trials(db, s, q, rule):
    if not rule.comparison:
        return []
    key = _applicability(q, rule)
    # Scope and applicability are part of the lookup itself. A popular but
    # inapplicable method cannot displace an adverse result.
    return [
        json.loads(row[0])
        for row in db.execute(
            f"""SELECT body FROM {TABLE} WHERE {SCOPE_WHERE}
        AND kind='check_design' AND json_extract(body,'$.applicability')=? ORDER BY sequence""",
            (*s.scope, key),
        )
    ]


def summary(db, s, q, data):
    if schema_version(db) < 32 or not followups.enabled(16):
        return
    rule = Recheck.model_validate_json(q["revisit_when"])
    if not rule.comparison:
        return
    counts, excluded = Counter({label: 0 for label in STATES}), Counter()
    own, exemplars = {}, {}
    seen = set()
    for trial in _trials(db, s, q, rule):
        key = trial["key"]
        current = s.question(db, trial["qid"])
        identifiers = set()
        status = _assess(db, s, trial, current, data, identifiers)
        first = _get(db, s, "first", key)
        later = _get(db, s, "later", key)
        if status in ("supported", "counter"):
            sample = data[later["input_id"]]
            identifiers.add(("origin", sample["origin"]))
            if identifiers & seen:
                status = "duplicate"
            else:
                seen.update(identifiers)
                exemplars[status] = {
                    "question_id": trial["qid"],
                    "decision_id": trial["decision"],
                    "reading": later["input_id"],
                    "field": sample["field"],
                    "predicted": first["forecast"],
                    "observed": sample["value"],
                    "label": trial["label"],
                    "checked_at": sample["captured_at"],
                }
        counts[status] += 1
        if key == _key(q):
            own = {
                "status": status,
                "advice": trial["selection"],
                "prediction": (first or {}).get("forecast", ""),
                "first": first and first["input_id"],
                "later": later and later["input_id"],
                "split": (first or {}).get("split"),
                "decision_id": trial["decision"],
                "baseline": trial["no_check"],
                "actual_cost": (first or {}).get("actual_cost"),
                "observed_check": (first or {}).get("observed_check"),
                "action_changed": (first or {}).get("action_changed"),
                "action": (first or {}).get("action"),
            }
        for (reason,) in db.execute(
            f"""SELECT json_extract(body,'$.reason') FROM {TABLE} WHERE {SCOPE_WHERE}
                AND kind='check_excluded' AND json_extract(body,'$.parent')=?""",
            (*s.scope, key),
        ):
            excluded[reason] += 1
    return {
        "version": VERSION,
        "current": own,
        "counts": dict(counts),
        "excluded": dict(excluded),
        "examples": exemplars,
        "verified": counts["supported"] + counts["counter"],
        "shadow": True,
        "scientific_gain": False,
        "can_execute": False,
    }
