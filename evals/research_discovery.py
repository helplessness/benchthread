"""Deterministic, synthetic source combinations for section 10.4. No model, network or user content."""

from __future__ import annotations

import json
from collections import Counter, defaultdict

from tcode_agent.research.decision_store import digest
from tcode_agent.research.discovery_match import RULE, combine
from tcode_agent.research.discovery_sources import project_source


def cases(i):
    metric = ("offset", "drift", "noise", "variance")[i % 4]
    subject = f"sensor{i}"
    cn = ("温控", "采样", "电压", "基线")[i % 4]
    anchor = f"How did {subject} {metric} change?"
    local = dict(
        input_id=f"a{i}",
        origin=f"a{i}",
        source="series a",
        question_id=f"q{i}",
        source_version="1",
        field=metric,
        value="increase",
        source_type="fact",
    )
    newer = dict(local, origin=f"b{i}", input_id=f"b{i}", source="series b", value="decrease")
    a, b = project_source(local), project_source(newer)
    ref = dict(
        metric=metric,
        method="m1",
        unit="nm",
        kind="measurement",
        conditions="level A",
        min_repeats=3,
        values=[i, i + 2, i + 1],
        mean=i + 1,
    )
    baseline = dict(local, input_id="base", origin="base", batch=ref, source_type="batch")

    def measurement(src, offset, control=baseline, **fields):
        batch = dict(ref, values=[v + offset for v in ref["values"]], mean=ref["mean"] + offset)
        return project_source(dict(src, source_type="batch", batch=dict(batch, **fields)), control)

    def external(text, domain="stat.ME"):
        return dict(
            domain=domain,
            origin=f"paper{i}",
            key=f"paper{i}",
            source=f"Paper {i}",
            version="v1",
            type="literature",
            text=text,
            signature=digest(text),
        )

    def count(src, n, version="v1"):
        return project_source(
            dict(
                src,
                source_type="paired_count",
                field="",
                sample_id=f"id{i}",
                value="",
                count=n,
                label_version=version,
            )
        )

    pos, neg = measurement(local, 1), measurement(newer, -1)
    cn_a = project_source(dict(local, field="漂移量", value="上升"))
    cn_question = f"{cn}漂移量怎么变化"
    yield "increase_decrease", anchor, a, b, "contrast"
    yield (
        "opposite_chinese",
        cn_question,
        cn_a,
        project_source(dict(newer, field="漂移量", value="下降")),
        "contrast",
    )
    yield "shared_control", anchor, pos, neg, "measured"
    yield "same_label_recount", anchor, count(local, i + 6), count(newer, i + 5), "recount"
    yield "public_analogy", anchor, a, external(f"{subject} {metric} fell in a paired control."), "analogy"
    yield (
        "workspace_analogy",
        cn_question,
        cn_a,
        external(f"{cn}的对照显示漂移量下降。", "workspace"),
        "analogy",
    )
    yield "near_copy", anchor, a, project_source(dict(newer, value="  INCREASE  ")), ""
    yield "same_direction", anchor, a, project_source(dict(newer, value="rose")), ""
    yield "no_baseline", anchor, pos, measurement(newer, -1, None), ""
    yield "changed_labels", anchor, count(local, i + 6), count(newer, i + 5, "v2"), ""
    yield "unit", anchor, pos, dict(neg, unit="mm"), ""
    yield "method", anchor, pos, dict(neg, method="m2"), ""
    yield "conditions", anchor, pos, dict(neg, condition="level B"), ""
    yield "control_id", anchor, pos, measurement(newer, -1, dict(baseline, input_id="other")), ""
    yield "different_question", anchor, a, project_source(dict(newer, question_id="other")), ""
    yield "different_field", anchor, a, project_source(dict(newer, field="resolution")), ""
    yield "negated", anchor, a, external(f"{subject} {metric} did not fall in paired controls."), ""
    yield "contraction", anchor, a, external(f"{subject} {metric} didn't decrease in a paired control."), ""
    yield "conditional", anchor, a, external(f"{subject} {metric} may decrease in a randomized control."), ""
    yield "mixed_directions", anchor, a, external(f"{subject} {metric} rose and fell under control."), ""
    yield "different_sentences", anchor, a, external(f"{subject} {metric} decreased. We have a control."), ""
    yield "no_subject", anchor, a, external(f"Another subject's {metric} decreased in a paired control."), ""
    yield "no_control", anchor, a, external(f"{subject} {metric} decreased."), ""
    yield "no_measurement", anchor, a, external(f"{subject} {metric}x decreased in a paired control."), ""


def benchmark():
    by_case = defaultdict(Counter)
    total = Counter()
    for i in range(32):
        for label, question, old, new, answer in cases(i):
            items, stats = combine(question, [old], [new])
            actual = items[0]["kind"] if items else ""
            assert stats["scanned"] == 1 and len(items) <= 1
            outcome = (
                ("correct_positive" if answer else "correct_negative")
                if actual == answer
                else ("missed" if not actual else "false_alarm" if not answer else "wrong_kind")
            )
            by_case[label][outcome] += 1
            total[outcome] += 1
            if actual:
                duplicate, _ = combine(question, [old], [new], prior=[items[0]["signature"]])
                total["duplicate"] += len(duplicate)
                assert items[0]["stop"] and items[0]["check"] and items[0]["impact"]
                assert {s["key"] for s in items[0]["sources"]} == {old["key"], new["key"]}
    return dict(
        rule=RULE,
        source="synthetic",
        cases=sum(sum(row.values()) for row in by_case.values()),
        totals=total,
        by_case=by_case,
    )


if __name__ == "__main__":
    print(json.dumps(benchmark(), indent=2, sort_keys=True, ensure_ascii=False))
