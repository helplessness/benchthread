"""Side-effect-free historical comparisons using only the material present at the original decision."""
from __future__ import annotations

import json

from pydantic import Field

from .decision import DecisionInput, LEGACY_ROUTE_RULES, QUESTION_RULES, RULES_VERSION, evaluate, evaluate_recheck
from .decision_materials import unpack
from .decision_models import Key, PlanDraft, Recheck, Write
from .decision_store import Conflict, prior, receipt, require_version
from .decision_schema import SCOPE_WHERE


class Shadow(Write):
    plan: PlanDraft
    input_ids: list[Key] = Field(default_factory=list, max_length=100)


def _legacy(db, store):
    # The old selector is intentionally read-only and confined to this project.
    row = db.execute(
        """SELECT h.hypothesis_id,h.revision,COUNT(e.experiment_id) AS uses
           FROM research_hypotheses h LEFT JOIN research_experiments e
           ON e.hypothesis_id=h.hypothesis_id AND e.tenant_id=h.tenant_id AND e.user_id=h.user_id
           AND e.workspace_id=h.workspace_id AND e.research_id=h.research_id
           WHERE h.tenant_id=? AND h.user_id=? AND h.workspace_id=? AND h.research_id=?
           AND h.status IN ('approved','testing')
           GROUP BY h.hypothesis_id ORDER BY uses,h.updated_at,h.hypothesis_id LIMIT 1""", store.scope).fetchone()
    return dict(row) if row else None


def compare(app, cmd: Shadow):
    from .decision_service import _external, _plan, _select_inputs
    app.require("shadow")
    if cmd.plan.mode != "shadow":
        raise Conflict("对照请求须明确选择影子模式")
    store = app.store
    request = cmd.model_dump()
    store.prepare_write()

    def collect(db):
        preview = _plan(store, db, cmd.plan)
        require_version(preview["revision"], cmd.expected_revision)
        plan = preview["plan"]
        exp = store.one(db, "research_experiments", "experiment_id=?", plan["experiment_id"])
        if exp["parent_experiment_id"] and json.loads(exp["execution_manifest_json"]).get("inputs_from_parent"):
            exp["input_root"] = store.one(db, "research_experiments", "experiment_id=?",
                                          exp["parent_experiment_id"], columns="execution_workdir")["execution_workdir"]
        data = _select_inputs(db, store, plan, cmd.input_ids)
        hypotheses = {h["id"]: store.one(db, "research_hypotheses", "hypothesis_id=?", h["id"],
                      columns="revision,status") for h in (plan["hypothesis"], plan["alternative"]) if h}
        return plan, exp, data, hypotheses, _legacy(db, store)

    with store.transaction() as db:
        old = prior(db, store.scope, cmd.operation_id, "shadow", request)
        if old is not None:
            return old
        plan, exp, data, hypotheses, legacy = collect(db)
    execution, workflow, changes = _external(store, exp, data)
    recommendation = evaluate(DecisionInput(plan=plan, materials=data, hypotheses=hypotheses,
                              execution=execution, disposition=exp["decision"], workflow=workflow,
                              changes=tuple(changes)))
    result = dict(mode="shadow", original=legacy, proposed=recommendation, execution_ref=None, confirmed=False)
    with store.transaction(write=True) as db:
        old = prior(db, store.scope, cmd.operation_id, "shadow", request)
        if old is not None:
            return old
        if collect(db) != (plan, exp, data, hypotheses, legacy):
            raise Conflict("依据已变化，请重新对照")
        receipt(db, store.scope, cmd.operation_id, "shadow", request, result)
    return result


def reproduce(store, db, row):
    saved = json.loads(row["body"])
    result = dict(decision_id=row["decision_id"], kind=row["kind"], original=saved.get("action"),
                  rules_version=row["rules_version"], execution_ref=None)
    versions = {"question_check": {QUESTION_RULES}, "evaluate": {LEGACY_ROUTE_RULES, RULES_VERSION}}
    if row["rules_version"] not in versions.get(row["kind"], set()):
        return dict(result, status="record_only")
    snapshot = saved.get("_snapshot") or {}
    inputs = []
    for key in saved["input_ids"]:
        material = store.one(db, "research_decision_inputs", "input_id=?", key, required=False)
        if not material:
            return dict(result, status="missing_input")
        item = unpack(material)
        item.update(snapshot.get("reviews", {}).get(key, {}))
        item["stale"] = key in snapshot.get("stale", [])
        if key in snapshot.get("roles", {}):
            item["role"] = snapshot["roles"][key]
        inputs.append(item)
    if row["kind"] == "question_check":
        rule = Recheck.model_validate(saved["revisit_when"][0])
        fresh = evaluate_recheck(rule, inputs, revision=row["question_revision"])
    elif snapshot:
        plan = json.loads(store.one(db, "research_plans", "generation=? AND plan_revision=?",
                                    row["generation"], row["plan_revision"])["body"])
        fresh = evaluate(DecisionInput(plan=plan, materials=inputs, hypotheses=snapshot["hypotheses"],
                         changes=tuple(snapshot["changes"]), execution=saved["execution"],
                         disposition=saved["experiment_disposition"], workflow=saved["workflow"], goal=saved["goal"]),
                         version=row["rules_version"])
    else:
        return dict(result, status="record_only")
    fields = ("input_digest", "action", "reason_codes", "observation", "quality", "target", "effects")
    if "check_advice" in saved or "check_advice" in fresh:
        fields += ("check_advice", "required_information")
    differences = [field for field in fields if fresh.get(field) != saved.get(field)]
    return dict(result, status="different" if differences else "matched", differences=differences,
                replayed=fresh["action"], reason_codes=fresh["reason_codes"], input_ids=saved["input_ids"])


def historical_decision(store, decision_id):
    with store.transaction() as db:
        return reproduce(store, db, store.decision(db, decision_id))
