"""One-step advice from explicit competing predictions. No store, model, tools or approvals."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import asdict, dataclass, field

from .decision_models import CheckPlan
from .evidence_method import smallest_check

VERSION = "visible-check/1"

REASONS = {
    "observed": "已核对，不重复索取",
    "unavailable": "当前不可用",
    "over_budget": "超过本次额度",
    "incomplete": "部分解释未登记预测",
    "indistinguishable": "相同结果仍可能对应不同决定",
    "costlier": "已有成本更低的区分项",
    "tied": "有同成本的区分项，按名称取一项",
    "sufficient": "已有依据足以确定下一步",
    "conflict": "观察互相冲突或不符合任何登记预测",
}


@dataclass(frozen=True)
class Advice:
    reason: str
    check: str = ""
    cost: int = 0
    remaining: tuple[str, ...] = ()
    used: tuple[str, ...] = ()
    rejected: dict[str, str] = field(default_factory=dict)
    action: str = ""
    forecast: str = ""

    def record(self):
        data = asdict(self)
        data.update(version=VERSION, used=list(self.used), remaining=list(self.remaining))
        return data


def select_check(plan: CheckPlan, evidence: Iterable[tuple[str, str]] = ()) -> Advice:
    """The budget is for one additional check. Previously observed facts incur no new cost."""
    checks = {c.key: c for c in plan.choices}
    known = {}
    for key, value in evidence:
        if key not in checks or not isinstance(value, str) or not value.strip():
            return Advice("invalid_evidence")
        if known.setdefault(key, value) != value:
            return Advice("conflict", used=tuple(sorted(known)))

    # An unspecified prediction cannot falsify an explanation. A missing reading is
    # never replaced by the value predicted by the preferred explanation.
    live = [
        w
        for w in plan.worlds
        if all(checks[key].predictions.get(w.id) in (None, value) for key, value in known.items())
    ]
    state = {"remaining": tuple(sorted(w.id for w in live)), "used": tuple(sorted(known))}
    if not live:
        return Advice("conflict", **state)
    # Unknown predictions keep a world possible but cannot, by themselves, support
    # a positive conclusion after every specified prediction has been contradicted.
    if not any(all(checks[k].predictions.get(w.id) == v for k, v in known.items()) for w in live):
        return Advice("unexplained", **state)
    if len({w.action for w in live}) == 1:
        forecasts = {w.forecast for w in live}
        return Advice(
            "sufficient",
            action=live[0].action,
            forecast=live[0].forecast if len(forecasts) == 1 else "",
            rejected={k: "observed" if k in known else "sufficient" for k in checks},
            **state,
        )

    worlds = [{"id": w.id, "action": w.action} for w in live]
    rejected, eligible = {}, []
    for c in plan.choices:
        if c.key in known:
            rejected[c.key] = "observed"
        elif not c.available:
            rejected[c.key] = "unavailable"
        elif c.cost > plan.budget:
            rejected[c.key] = "over_budget"
        elif any(c.predictions.get(w.id) is None for w in live):
            rejected[c.key] = "incomplete"
        elif not smallest_check(worlds, [c.model_dump()], plan.budget)["check"]:
            rejected[c.key] = "indistinguishable"
        else:
            eligible.append((c.cost, c.key))
    if not eligible:
        return Advice("unresolved", rejected=rejected, **state)
    cost, key = min(eligible)
    for price, name in eligible:
        if name != key:
            rejected[name] = "costlier" if price > cost else "tied"
    return Advice("discriminating", check=key, cost=cost, rejected=rejected, **state)


def interpret(
    plan: CheckPlan, evidence: Iterable[tuple[str, str]], requested: str, receipt: dict | None
) -> Advice:
    """Consume at most the selected observation. Refusal, mismatch and surprises do not authorize a retry."""
    prior = tuple(evidence)
    before = select_check(plan, prior)
    if requested != before.check:
        return Advice("wrong_check")
    if not requested:
        return before if receipt is None else Advice("unexpected_receipt")
    if not isinstance(receipt, dict) or set(receipt) != {"observation", "value"}:
        return Advice("missing_receipt")
    if receipt["observation"] != requested:
        return Advice("wrong_check")
    return select_check(plan, (*prior, (requested, receipt["value"])))
