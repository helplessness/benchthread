"""Deterministic scientific review. Neither a tool call nor a workflow approval."""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction
from typing import Any

from .check_selection import REASONS, select_check
from .decision_models import Recheck, ResearchProposal, Rule
from .models import canonical_json, sha256_text

QUESTION_RULES = "research-1"
LEGACY_ROUTE_RULES = "research-1"
RULES_VERSION = "research-2"
ACTION_LABELS = {
    "VERIFY": "用独立材料复核", "BRANCH": "检查备选解释", "REVIEW": "请复核",
    "REQUEST_INPUT": "补充材料", "CHECK_DATA": "核对数据", "ADD_CONTROL": "补对照",
    "STOP": "停止这一方向", "CONCLUDE": "形成限定结论", "REPLICATE": "按计划重复",
    "WAIT_EXISTING": "等待原运行", "CHECK_STATUS": "核实原运行",
    "REVISE_HYPOTHESIS": "修订假说", "CONTINUE": "继续验证",
}


@dataclass(frozen=True)
class DecisionInput:
    plan: dict
    materials: list[dict]
    hypotheses: dict[str, dict]
    execution: str = "not_started"
    disposition: str = ""
    changes: tuple[str, ...] = ()
    proposal: dict | None = None
    goal: dict = field(default_factory=dict)
    workflow: dict = field(default_factory=dict)


def _signature(data):
    return sha256_text(canonical_json(data))


def validated_proposal(raw, allowed, hypotheses):
    if not raw:
        return None
    try:
        proposal = ResearchProposal.model_validate(raw)
    except ValueError:
        return None
    if proposal.question and (not proposal.question.origin_refs or not set(proposal.question.origin_refs) <= allowed):
        return None
    for candidate in proposal.actions:
        if not set(candidate.refs) <= allowed:
            return None
        if candidate.hypothesis_id:
            h = hypotheses.get(candidate.hypothesis_id)
            if not h or candidate.revision != h["revision"] or h["status"] not in {"approved", "testing"}:
                return None
    return proposal.model_dump()


def check_action(action, *, blockers=(), authorized=False, available=True, approved=False):
    """The recommendation is preserved while independent execution gates are evaluated."""
    holds = list(dict.fromkeys(blockers))
    if not available:
        holds.append("budget_unavailable")
    if not authorized:
        holds.append("no_execution_permission")
    if not approved:
        holds.append("approval_required")
    return {"action": action, "blockers": holds, "execution_ref": None,
            "eligible": not holds and action in {"VERIFY", "BRANCH", "CONTINUE", "REPLICATE", "ADD_CONTROL"}}


def _summarize(material):
    if not material:
        return {}
    result = {k: material.get(k) for k in ("input_id", "digest", "stale", "role", "source_type")}
    if material.get("review_digest"):
        result["review_digest"] = material["review_digest"]
    return result


def _comparison(rule: Rule, reading: dict, baseline: dict, *, version=RULES_VERSION) -> tuple[str, dict, list[str], str]:
    """Compare actual observations against the signed rule, never a cached verdict."""
    values = reading.get("values", [])
    base = baseline.get("values", [])
    required = max(rule.min_repeats, baseline.get("min_repeats", 1), reading.get("min_repeats", 1))
    obs = dict(metric=rule.metric, unit=rule.unit, conditions=rule.conditions, method=rule.method,
               statistic=rule.statistic, threshold=rule.threshold, direction=rule.direction,
               count=len(values), minimum=required, missing=max(required-len(values), 0),
               baseline_count=len(base))
    issues, reasons = [], []
    for name, item in (("本批", reading), ("基线", baseline)):
        if not item:
            continue
        if item.get("kind") != "measurement":
            issues.append(f"{name}仅作参考，不能计入实测")
            reasons.append("not_measurement")
        for key, label in (("metric", "指标"), ("unit", "单位"), ("conditions", "条件"), ("method", "方法")):
            if item.get(key) != getattr(rule, key):
                issues.append(f"{name}{label}为 {item.get(key) or '未知'}，计划要求 {getattr(rule, key)}")
                reasons.append(key + "_mismatch")
    if issues:
        return "incompatible", obs, reasons, "。".join(issues)
    if not base and (rule.baseline_required or rule.statistic == "delta"):
        return "insufficient", obs, ["baseline_missing"], "请先选择可比较的实测基线"
    if base and len(base) < required:
        return "insufficient", obs, ["baseline_insufficient"], f"基线已有 {len(base)} 次，最低 {required} 次，还缺 {required-len(base)} 次"
    if len(values) < required:
        return ("insufficient", obs, ["readings_missing"],
                f"已有 {len(values)} 次，最低 {required} 次。请按 {rule.conditions}、{rule.method} 再补 {required-len(values)} 次 {rule.unit} 读数")
    if reading.get("threshold") is not None and (reading["threshold"] != rule.threshold or
            reading.get("direction", "le") != rule.direction or rule.statistic != "mean"):
        obs.update(batch_threshold=reading["threshold"], batch_direction=reading.get("direction", "le"))
        return "unverified", obs, ["threshold_mismatch"], "批次记录的均值判据与计划不同，请核对两项判据"
    # v1 rounded each mean before subtraction (4/3 - 1/3 could be < 1).
    # Keep that algorithm only for historical replays. New routes compare
    # the exact rational values of the entered decimal readings.
    number = Decimal if version == LEGACY_ROUTE_RULES else Fraction
    mean = sum(number(str(v)) for v in values) / len(values)
    statistic = mean
    obs["mean"] = float(mean)
    if base:
        before = sum(number(str(v)) for v in base) / len(base)
        if abs(mean - before) > Decimal("1.7976931348623157e308"):
            return "incompatible", obs, ["invalid_delta"], "差值超出支持范围"
        obs.update(baseline_mean=float(before), delta=float(mean - before))
        if rule.statistic == "delta":
            statistic -= before
    threshold = number(str(rule.threshold))
    met = statistic <= threshold if rule.direction == "le" else statistic >= threshold
    obs["meets_threshold"] = met
    label = "均值" if rule.statistic == "mean" else "差值"
    return "usable", obs, ["threshold_met" if met else "threshold_missed"], (
        f"{label} {float(statistic):g} {rule.unit}，{'达到' if met else '未达到'}计划要求"
        f"（{'≤' if rule.direction == 'le' else '≥'} {rule.threshold:g} {rule.unit}）"
    )


def evaluate(data: DecisionInput, *, version=RULES_VERSION) -> dict:
    plan, records = data.plan, data.materials
    rule = Rule.model_validate(plan["observation"])
    primary, alternative = plan["hypothesis"], plan.get("alternative")
    current = [r for r in records if r["role"] == "observation"]
    baseline = next((m for m in records if m["role"] == "baseline"), {})
    choice = current[-1] if current else {}
    effects = [dict(hypothesis_id=h["id"], revision=h["revision"], relation="inconclusive",
                    prediction_id=plan["prediction_id"] if h == primary else None, evidence_ids=[])
               for h in (primary, alternative) if h]
    evidence_ids = [r["input_id"] for r in records]
    changes = list(data.changes)
    for h in (primary, alternative):
        if h:
            actual = data.hypotheses.get(h["id"], {})
            if actual.get("revision") != h["revision"]:
                changes.append("hypothesis_version_changed")
            elif actual.get("status") not in ("approved", "testing"):
                changes.append("hypothesis_" + str(actual.get("status", "missing")))
    if any(r.get("stale") for r in records):
        changes.append("evidence_invalidated")
    proposal = validated_proposal(data.proposal, set(evidence_ids), data.hypotheses)
    body = dict(execution=data.execution, quality="unverified", effects=effects, input_ids=evidence_ids,
                observation={}, experiment_disposition=data.disposition, execution_ref=None, blockers=[],
                experiment_id=plan["experiment_id"], goal=data.goal, workflow=data.workflow,
                proposal=proposal, proposal_status="valid" if proposal else ("invalid" if data.proposal else "absent"),
                evidence=[{k: r.get(k) for k in ("input_id", "source", "source_version", "role", "source_type")}
                          for r in records], scope="只判断登记的预测和适用条件，不能据此确认唯一机制。",
                rules_version=version, alternatives=plan.get("branches", []))
    body["input_digest"] = _signature([version, plan["digest"], sorted(
        (_summarize(m) for m in records), key=lambda m: m["input_id"]), data.execution, data.disposition,
        data.hypotheses, sorted(changes), data.goal, data.workflow])

    def decide(action, reasons, summary, phase="review_required", holds=(), target=None):
        body.update(action=action, action_label=ACTION_LABELS[action], reason_codes=list(dict.fromkeys(reasons)),
                    summary=summary, phase=phase, blockers=list(holds), target=target,
                    required_information=next(iter(holds), ""), execution_ref=None)
        body["revisit_when"] = [dict(type="field_available", field=condition) for condition in holds]
        if proposal:
            body["proposal_conflict"] = not any(a["action"] == action for a in proposal["actions"])
        return body

    if changes:
        body["quality"] = "stale"
        closed = "hypothesis_refuted" in changes and not alternative
        return decide("STOP" if closed else "REVIEW", changes,
                      "原假说已被证伪，关闭该路线" if closed else "原依据、方案或假说已改变，请核对版本后重审",
                      "route_closed" if closed else "review_required", changes)
    if data.disposition in ("rejected", "merged"):
        return decide("REVIEW", ["branch_" + data.disposition], "这条路线已关闭。若要继续，请说明新设计的差异并重新确认")
    if data.execution in ("running", "pending", "unknown"):
        unknown = data.execution == "unknown"
        return decide("CHECK_STATUS" if unknown else "WAIT_EXISTING", ["execution_" + data.execution],
                      "请核对原运行和未确认的回执" if unknown else "等待当前运行完成", "reconciling" if unknown else "executing")
    if data.execution in ("failed", "cancelled"):
        return decide("CHECK_DATA", ["execution_" + data.execution], "运行失败或已取消。局部数据保留，不作为反证，不自动重试")
    if len(current) > 1:
        return decide("REVIEW", ["ambiguous_batch"], "请选择一个判断批次，其他批次可单独比较")
    quality, obs, reasons, message = _comparison(rule, choice.get("batch", {}), baseline.get("batch", {}), version=version)
    body.update(quality=quality, observation=obs)
    if quality != "usable":
        waiting = quality == "insufficient"
        return decide({"incompatible": "CHECK_DATA", "insufficient": "REQUEST_INPUT"}.get(quality, "REVIEW"),
                      reasons, message, "waiting_input" if waiting else "review_required", reasons)
    met = obs["meets_threshold"]
    effects[0].update(relation=("supports" if met else "contradicts") if plan.get("prospective") else "inconclusive",
                      evidence_ids=[m["input_id"] for m in (baseline, choice) if m])
    if not plan.get("prospective"):
        body["scope"] += "这项判据为事后登记，不能作为事前预测命中。"
    if plan["step_id"] == "check_times":
        return decide("REVIEW", ["sampling_distribution_required"], "需复核时段分布，均值不足以解释时段效应")
    independent = next((r for r in records if r["role"] == "independent"), None)
    if plan["step_id"] == "independent_check" or independent:
        if not independent or not independent.get("independent") or any(
                independent.get("origin") == m.get("origin") or
                (independent.get("batch", {}).get("sha256") and
                 independent["batch"]["sha256"] == m.get("batch", {}).get("sha256"))
                for m in (baseline, choice) if m):
            return decide("REVIEW", ["source_not_independent"], "复核需要独立来源。副本或同一原始观察不能重复计入")
        quality, check, missing, detail = _comparison(rule, independent.get("batch", {}), baseline.get("batch", {}), version=version)
        body["independent_observation"] = check
        if quality != "usable" or not met or not check["meets_threshold"]:
            body["quality"] = quality
            return decide("REVIEW", missing + ["replication_conflict"], "复核不一致或材料不足。" + detail)
        return decide("CONCLUDE", ["independent_verified"], "在已核对的条件下，两批独立读数均达到阈值", "concluded")
    action = plan["met" if met else "missed"]
    target = alternative if action == "BRANCH" else primary
    if not target:
        return decide("REVIEW", ["alternative_missing"], "没有可用的备选解释，请核对计划")
    purpose = plan.get("next_check") or target.get("test_plan") or ACTION_LABELS[action]
    route = dict(hypothesis_id=target["id"], revision=target["revision"], statement=target.get("statement", ""),
                 purpose=purpose)
    if action == "VERIFY":
        return decide(action, reasons, message + "。等待新的独立批次复核，不能重用原始材料",
                      "waiting_input", ["independent_batch_missing"], route)
    if action == "BRANCH":
        missing = [] if any(m["role"] == "sampling_times" for m in records) else ["sampling_times_missing"]
        return decide(action, reasons + ["predeclared_alternative"], message + "。下一步" + purpose + "，备选解释仍待验证",
                      "waiting_input" if missing else "review_required", missing, route)
    return decide(action, reasons, message + "。" + purpose, "route_closed" if action == "STOP" else "review_required",
                  target=route)


def evaluate_recheck(rule: Recheck, materials: list[dict], *, revision: int, previous=None) -> dict:
    """Select the least additional evidence needed to decide, including none."""
    keys = {c.key for c in rule.comparison.choices} if rule.comparison else set()

    def relevant(m):
        if rule.comparison:
            return m.get("source_type") == "fact" and m.get("field") in keys
        if m.get("source_type") in {"reference", "model", "summary", "priority"}:
            return False
        if rule.type == "paired_count":
            return m["source_type"] == "paired_count"
        if rule.type == "field_available":
            return m.get("field") == rule.field
        if rule.type == "independent_batch":
            return bool(m.get("independent") and m.get("batch", {}).get("kind") == "measurement")
        if rule.type == "prediction_failed":
            return m.get("field") == "prediction_failed"
        return True

    used = [m for m in materials if relevant(m)]
    ids = [m["input_id"] for m in used]
    body = dict(rules_version=QUESTION_RULES, input_ids=ids, execution="not_started", execution_ref=None,
                phase="waiting_input", quality="insufficient", reason_codes=[], blockers=[], effects=[],
                evidence=[{k: r.get(k) for k in ("input_id", "source", "source_version", "source_type")} for r in used],
                observation={}, revisit_when=[rule.model_dump()], alternatives=[], target=None,
                scope="只核对当前问题和现有材料。", required_information=rule.field)
    body["input_digest"] = _signature([QUESTION_RULES, revision, rule.model_dump(), sorted(
        (_summarize(m) for m in used), key=lambda m: m["input_id"])])

    def result(action, outcome, summary, *, required="", quality="usable"):
        body.update(action=action, action_label=ACTION_LABELS[action], outcome=outcome,
                    reason_codes=[outcome], summary=summary, quality=quality,
                    phase="waiting_input" if required else ("route_closed" if action == "STOP" else "review_required"),
                    blockers=[required] if required else [], required_information=required)
        if previous:
            body["previous"] = {k: previous.get(k) for k in ("summary", "action", "required_information", "outcome")}
        return body

    if any(m.get("stale") for m in used):
        return result("REVIEW", "evidence_invalidated", "原依据已撤回或更正，原判断待复核", quality="stale")
    if rule.comparison:
        plan = rule.comparison
        advice = select_check(plan, ((m["field"], m.get("value")) for m in used))
        body["check_advice"] = advice.record()
        body["input_digest"] = _signature([body["input_digest"], body["check_advice"]["version"]])
        body["scope"] = "只按登记的解释和预测对照。成本为本次核对的相对单位，不授权执行。"
        for c in plan.choices:
            predictions = "，".join(f"{w.explanation or w.id}预计为{c.predictions.get(w.id) or '未知'}"
                                     for w in plan.worlds if w.id in advice.remaining)
            reason = advice.rejected.get(c.key, "")
            body["alternatives"].append(dict(check=c.key, prediction=predictions, cost=f"成本 {c.cost}",
                                              rejected=REASONS.get(reason, "")))
        if advice.check:
            return result("REQUEST_INPUT", advice.reason,
                          f"现有解释会导向不同决定。建议核对「{advice.check}」，成本 {advice.cost}，本次额度 {plan.budget}。",
                          required=advice.check, quality="insufficient")
        if advice.reason == "sufficient":
            return result("REVIEW", advice.reason, f"按现有材料，剩余解释对应的建议均为「{advice.action}」。无需再查，请复核适用范围。")
        if advice.reason == "unresolved":
            return result("REVIEW", advice.reason, "额度内没有单项检查能区分不同决定。暂不判断，也不追加检查。",
                          quality="insufficient")
        return result("CHECK_DATA", advice.reason, "材料相互冲突或与登记预测不符。请先核对原始记录，暂不判断。",
                      quality="incompatible")
    if rule.type != "paired_count":
        field = {"sample_count": "样本数", "sampling_times": "采样时段", "sample_details": "逐样本明细"}.get(rule.field, rule.field)
        if not used:
            return result("REQUEST_INPUT", "missing", "等待" + (field or rule.description or "新的有效材料"),
                          required=rule.field or "evidence", quality="insufficient")
        return result("REVIEW", "new_evidence", "已补充" + (field or "相关材料") + "，请复核原判断")
    body["scope"] = "只判断是否值得继续评估。不能据此推断部署准确率。"
    if not rule.same_samples or not rule.disjoint or not rule.sample_id or not rule.label_version or any(
            m.get("sample_id") != rule.sample_id or m.get("label_version") != rule.label_version for m in used):
        return result("CHECK_DATA", "sample_mismatch", "请先核对同批样本、标签版本和分组是否互斥", quality="incompatible")
    lower = sum(max(0, g.b - g.a) for g in rule.groups)
    upper = sum(min(g.b, g.n - g.a) for g in rule.groups)
    threshold = rule.threshold
    body["observation"] = dict(lower=lower, upper=upper, threshold=threshold,
                               sample_id=rule.sample_id, label_version=rule.label_version)
    counts = {m.get("count") for m in used}
    if len(counts) > 1 or any(type(c) is not int or not lower <= c <= upper for c in counts):
        return result("CHECK_DATA", "inconsistent_count", "配对计数互相冲突或超出汇总范围，请核对原件", quality="incompatible")
    observed = next(iter(counts), None)
    if observed is not None:
        body["observation"]["paired_count"] = observed
    body["alternatives"] = [
        dict(check="paired_count", cost="一个计数", prediction=f"低于 {threshold} 则停止，达到则继续独立验证"),
        dict(check="sample_details", cost="逐样本明细", rejected="仅作门槛筛选，不需要逐项明细"),
    ]
    basis = f"仅 B 答对 {observed} 个" if observed is not None else f"现有汇总限定仅 B 答对 {lower} 至 {upper} 个"
    if (observed if observed is not None else lower) >= threshold:
        return result("CONTINUE", "pass", f"{basis}，通过 {threshold} 个的筛选。请在新数据上验证选择方法")
    if (observed if observed is not None else upper) < threshold:
        return result("STOP", "stop", f"{basis}，达不到 {threshold} 个的门槛。停止这条路线")
    return result("REQUEST_INPUT", "paired_count", f"{basis}。请核实同批样本上 A 错且 B 对的计数",
                  required="paired_count", quality="insufficient")
