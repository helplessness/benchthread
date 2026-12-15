"""Bounded Propose → Probe → Compose over a frozen set of decisions."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict

from .cases import Case, validate
from .policy import EDITS, FAMILIES, Policy, decide

Scores = dict[str, bool]
_NATIVE = Policy()


def differential(before: Scores, after: Scores) -> dict:
    if not before.keys() == after.keys():
        raise ValueError("对照缺少相同条件的结果")
    return {
        "total": len(before), "before": sum(before.values()), "after": sum(after.values()),
        "wins": [key for key in before if after[key] and not before[key]],
        "losses": [key for key in before if before[key] and not after[key]],
    }


def compare(cases: list[Case], before: Scores, after: Scores) -> dict:
    report = differential(before, after)
    report["components"] = {}
    for component in EDITS:
        keys = [case.key for case in cases if case.component == component]
        report["components"][component] = differential(
            {key: before[key] for key in keys}, {key: after[key] for key in keys})
    return report


def _probe(policy: Policy, rows: list[Case]) -> Scores:
    # No IO, tools or learning writes. The policy sees only frozen observations.
    return {row.key: row.passed(decide(policy, row.inputs)) for row in rows}


def proposals(base: Policy, family: str, order: dict[str, list[str]], index: int) -> Policy:
    result = base
    for component in FAMILIES[family]:
        values = order[component]
        if index < len(values):
            result = result.edit(component, values[index])
    return result


def proposal_order(base: Policy, lessons: dict[str, int]) -> dict[str, list[str]]:
    # Only development contrasts from prior runs may affect proposal order.
    # A lesson never grants permission to activate its originating policy.
    return {
        key: sorted((value for value in values if value != getattr(base, key)),
                    key=lambda value: -lessons.get(value, 0))
        for key, values in EDITS.items()
    }


def supports(result: dict) -> bool:
    return bool(result["wins"] and not result["losses"])


def experiment(cases: list[Case], base: Policy = _NATIVE, *, mode="parallel", budget=2,
               lessons: dict[str, int] | None = None,
               probe: Callable[[Policy, list[Case]], Scores] = _probe) -> dict:
    """Select edits on development data only; a refused composition stays refused."""
    dataset = validate(cases)
    if mode not in ("parallel", "sequential") or type(budget) is not int or not 1 <= budget <= 2:
        raise ValueError("对照模式或预算无效")
    train = [case for case in cases if case.split == "train"]
    holdout = [case for case in cases if case.split == "holdout"]
    order = proposal_order(base, lessons or {})
    initial = reference = probe(base, train)
    current, steps = base, []
    for step in range(budget if mode == "sequential" else 1):
        attempts, best = [], {}
        for family in FAMILIES:
            for index in (range(budget) if mode == "parallel" else (step,)):
                variant = proposals(current, family, order, index)
                if variant == current:
                    continue
                delta = compare(train, reference, probe(variant, train))
                attempts.append({"family": family, "edits": variant.changes(current), "contrast": delta})
                for key, edit in variant.changes(current).items():
                    result = delta["components"][key]
                    if supports(result) and len(result["wins"]) > best.get(key, (0, ""))[0]:
                        best[key] = (len(result["wins"]), edit)
        proposed = current
        for key, (_, edit) in best.items():
            proposed = proposed.edit(key, edit)
        # Execute the composed policy separately. Individual benefits need
        # not survive composition; never infer a composed score by addition.
        rerun = probe(proposed, train)
        delta = compare(train, reference, rerun)
        accepted = proposed != current and supports(delta) and all(
            supports(delta["components"][component]) for component in best)
        steps.append({
            "base": asdict(current), "probes": attempts, "composition": proposed.changes(current),
            "contrast": delta, "accepted": accepted,
        })
        if accepted:
            current, reference = proposed, rerun
    changes = current.changes(base)
    # Nothing downstream of this line may select another candidate.
    test = compare(holdout, probe(base, holdout), probe(current, holdout))
    eligible = bool(changes and supports(test)
                    and all(supports(test["components"][component]) for component in changes))
    return {
        "dataset": dataset, "mode": mode, "budget": budget, "prior": lessons or {},
        "base": asdict(base), "policy": asdict(current), "fingerprint": current.fingerprint,
        "steps": steps, "changes": changes, "train": compare(train, initial, reference),
        "holdout": test, "eligible": eligible,
        "reason": "passed" if eligible else "no_improvement" if not changes else "holdout_failed",
    }


def training_lessons(reports: list[dict]) -> dict[str, int]:
    """A short list of observed wins/losses, independent of approval or test labels."""
    weights = {}
    seen = set()
    for report in reports:
        for step in report["steps"]:
            for attempt in step["probes"]:
                for component, edit in attempt["edits"].items():
                    score = attempt["contrast"]["components"][component]
                    for kind, weight in (("wins", 1), ("losses", -1)):
                        for example in score[kind]:
                            key = (report["dataset"], step["base"][component], edit, example)
                            if key not in seen:
                                weights[edit] = weights.get(edit, 0) + weight
                                seen.add(key)
    return weights
