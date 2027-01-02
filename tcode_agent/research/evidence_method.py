"""Frozen, advisory method. It can rank a check, never dispatch one or change the recorded decision."""

from __future__ import annotations

from .decision_models import Recheck
from .decision_store import digest

VERSION = "minimum-discriminating-evidence/1"
ROLE = "independent-check/1"
NAME = "优先核对能改变决定的最少信息"


def smallest_check(worlds, choices, budget):
    """Only separate states requiring different decisions, using a single affordable observation."""
    outcomes = {v["action"] for v in worlds}
    if not worlds or any(not v.get("action") or not v.get("id") for v in worlds):
        return dict(check="", reason="unknown")
    if len(outcomes) == 1:
        return dict(check="", reason="sufficient", choice=worlds[0]["action"])
    eligible = []
    for choice in choices:
        if (
            not choice.get("available")
            or not choice.get("key")
            or type(choice.get("cost")) is not int
            or not 0 <= choice["cost"] <= budget
        ):
            continue
        predictions = choice.get("predictions") or {}
        actions = {}
        for world in worlds:
            value = predictions.get(world["id"])
            if value in (None, "") or actions.setdefault(value, world["action"]) != world["action"]:
                break
        else:
            eligible.append((choice["cost"], choice["key"]))
    if not eligible:
        return dict(check="", reason="unresolved")
    cost, check = min(eligible)
    return dict(check=check, cost=cost, reason="discriminating")


def inspect(rule: Recheck, rows: list[dict]):
    """Separate reviewer. Deliberately receives neither the original judgment nor its explanation."""
    if rule.type == "paired_count":
        rows = [m for m in rows if m["source_type"] == "paired_count"]
    elif rule.type in {"field_available", "prediction_failed"}:
        field = rule.field if rule.type == "field_available" else rule.type
        rows = [m for m in rows if m.get("field") == field]
    elif rule.type == "independent_batch":
        rows = [m for m in rows if m.get("independent") and (m.get("batch") or {}).get("kind") == "measurement"]
    rows = [
        m for m in rows if m["source_type"] not in {"model", "summary", "reference", "withdraw", "priority"}
    ]
    result = dict(
        role=ROLE,
        version=VERSION,
        type=rule.type,
        inputs=[m["input_id"] for m in rows],
        basis="same_data",
        cost=0,
        eligible=False,
        evidence=digest(
            [
                rule.model_dump(),
                [[m.get(k) for k in ("input_id", "digest", "review_digest", "stale")] for m in rows],
            ]
        ),
    )
    if any(m.get("stale") for m in rows):
        return dict(**result, action="REVIEW", reason="原件已变化，不能沿用旧结论。")
    if rule.type != "paired_count":
        if not rows:
            return dict(**result, action="REQUEST_INPUT", reason="目前没有满足复查条件的原件。")
        fields = {}
        for item in rows:
            if item.get("field"):
                key = item["field"], item.get("sample_id"), item.get("label_version")
                fields.setdefault(key, set()).add(item.get("value"))
        if any(len(values) > 1 for values in fields.values()):
            return dict(**result, action="CHECK_DATA", reason="同一字段出现不同记录，请核对样本和来源。")
        return dict(**result, action="REVIEW", reason="有可查材料，但没有登记能据此自动定论的判据。")
    if not (rule.same_samples and rule.disjoint and rule.sample_id and rule.label_version) or any(
        m.get("sample_id") != rule.sample_id or m.get("label_version") != rule.label_version for m in rows
    ):
        return dict(**result, action="CHECK_DATA", reason="同批、同标签或分组互斥条件未满足。")
    # Independently bound A∩B, then subtract it from B. No call to the original evaluator.
    low_overlap = sum(max(g.a + g.b - g.n, 0) for g in rule.groups)
    high_overlap = sum(min(g.a, g.b) for g in rule.groups)
    total_b = sum(g.b for g in rule.groups)
    minimum, maximum = total_b - high_overlap, total_b - low_overlap
    n = sum(g.n for g in rule.groups)
    result.update(bounds=[minimum, maximum], n=n, threshold=rule.threshold)
    counts = {m.get("count") for m in rows}
    if any(type(k) is not int or not minimum <= k <= maximum for k in counts) or len(counts) > 1:
        return dict(**result, action="CHECK_DATA", reason="计数彼此冲突或不在分组允许的范围内。")
    count = next(iter(counts), None)
    if count is not None:
        result["count"] = count
        minimum = maximum = count
    worlds = [
        dict(id=k, action="STOP" if v < rule.threshold else "CONTINUE")
        for k, v in (("low", minimum), ("high", maximum))
    ]
    predictions = {world["id"]: world["action"] for world in worlds}
    checks = [
        dict(key="paired_count", cost=1, predictions=predictions, available=True),
        dict(key="sample_details", cost=2 * n, predictions=predictions, available=True),
        dict(key="totals", cost=0, predictions=dict(low="same", high="same"), available=True),
    ]
    choice = smallest_check(worlds, checks, 2 * n)
    result.update(method=choice, alternatives=checks)
    if choice["reason"] == "sufficient":
        return dict(
            **result,
            action=choice["choice"],
            reason="扣除共同答对的样本后，现有范围已足以判断门槛，无需再要明细。",
        )
    result.update(eligible=count is None and choice.get("check") == "paired_count", cost=choice.get("cost", 0))
    return dict(
        **result,
        action="REQUEST_INPUT",
        reason="两种可行配对会给出相反决定。只需核对同批中 A 错且 B 对的计数。",
    )


def signature(rule):
    """Different wording, group names and display order are not new problem families."""
    return digest(sorted((g.n, g.a, g.b) for g in rule.groups))


def design(rule):
    return digest([rule.label_version, rule.threshold, sorted(g.n for g in rule.groups)])
