"""Independent contract tests for the improvement loop and activation gate."""
import json
from dataclasses import asdict, replace

import pytest

from tcode_agent.learning.cases import benchmark, load_cases, validate
from tcode_agent.learning.contrast import _probe, experiment, training_lessons
from tcode_agent.learning.policy import EDITS, Policy


@pytest.mark.parametrize("mode", ["parallel", "sequential"])
def test_holdout_is_blind_and_preserved_after_rejection(mode):
    cases = benchmark()
    calls = []

    def instrumented(policy, rows):
        calls.append((policy, {row.split for row in rows}))
        return _probe(policy, rows)

    report = experiment(cases, mode=mode, probe=instrumented)
    assert report["eligible"] and report["changes"].keys() == EDITS.keys()
    assert all(splits == {"train"} for _, splits in calls[:-2])
    assert calls[-2:] == [(Policy(), {"holdout"}), (Policy(**report["policy"]), {"holdout"})]
    # A single lost control blocks the full composition, even if the mean rose.
    first = next(row for row in cases if row.key == "named-export")
    altered = [replace(row, expected="graphics") if row == first else row for row in cases]
    rejected = experiment(altered, mode=mode)
    assert rejected["steps"] == report["steps"] and rejected["policy"] == report["policy"]
    assert not rejected["eligible"] and rejected["holdout"]["losses"] == [first.key]
    assert rejected["holdout"]["after"] > rejected["holdout"]["before"]


def test_composition_must_be_reexecuted_and_a_gain_must_survive():
    def interaction(policy, rows):
        if len(policy.changes(Policy())) > 2:
            return {row.key: False for row in rows}
        return _probe(policy, rows)

    report = experiment(benchmark(), probe=interaction)
    assert any(p["contrast"]["wins"] for p in report["steps"][0]["probes"])
    assert not report["steps"][0]["accepted"] and not report["eligible"]
    assert report["policy"] == asdict(Policy())


def test_sequential_uses_previous_composition_and_retrieves_evidence_once():
    rows = benchmark()
    report = experiment(rows, mode="sequential")
    assert report["steps"][0]["accepted"]
    assert report["steps"][1]["base"] == experiment(rows, budget=1)["policy"]
    prior = training_lessons([report])
    assert prior == training_lessons([report, report])
    informed = experiment(rows, budget=1, lessons=training_lessons([experiment(rows)]))
    assert informed["policy"] == report["policy"]
    assert not experiment(rows, Policy(**informed["policy"]))["eligible"]


def test_reject_identical_inputs_across_splits_and_unbounded_budgets(tmp_path):
    cases = benchmark()
    path = tmp_path / "cases.jsonl"
    path.write_text("\n".join(json.dumps(asdict(case)) for case in cases))
    assert experiment(load_cases(path)) == experiment(cases)
    duplicate = replace(cases[0], split="holdout", key="other")
    with pytest.raises(ValueError):
        validate([*cases, duplicate])
    for budget in (0, True, 3):
        with pytest.raises(ValueError):
            experiment(cases, budget=budget)
    with pytest.raises((TypeError, ValueError)):
        Policy(source="edit_system_prompt")
    with pytest.raises(TypeError):
        Policy(permissions="allow")
