"""Search confirmed follow-ups by their pre-outcome design. Never rank by the answer."""

from __future__ import annotations

import json
from bisect import bisect_right
from collections import defaultdict

from . import evidence_method as method
from .decision_models import Recheck
from .decision_schema import SCOPE_WHERE
from .decision_store import digest


def applicability(rule):
    """Restrict even a data-entry hint to a matching definition, threshold and group structure."""
    return digest(
        [
            method.VERSION,
            rule.type,
            rule.label_version,
            rule.threshold,
            len(rule.groups),
            rule.same_samples,
            rule.disjoint,
        ]
    )


class FollowUps:
    """Build one index per read snapshot, including the original versions of edited questions."""

    def __init__(self, db, store, data):
        self.initial = {}
        self.latest = {}
        self.data = data
        self.rows = defaultdict(dict)
        self.series = defaultdict(list)
        self.negative = set()
        self.initial_rules = {}
        self.first_sample = {}
        self.first_origin = {}
        for row in db.execute(
            f"SELECT * FROM research_questions WHERE {SCOPE_WHERE} ORDER BY sequence", store.scope
        ):
            key = row["question_id"]
            if row["revision"] == 1:
                self.initial[key] = row
                self.initial_rules[key] = Recheck.model_validate_json(row["revisit_when"])
            self.latest[key] = row
        for (qid,) in db.execute(
            f"SELECT DISTINCT question_id FROM research_continuation_ops WHERE {SCOPE_WHERE} "
            "AND kind='question_action' AND json_extract(response_ref,'$.method_event.stage')='validation_failed'",
            store.scope,
        ):
            self.negative.add(qid)
        for key, row in data.items():
            qid = row["question_id"]
            self.rows[qid][key] = row
            if row.get("sample_id"):
                self.first_sample.setdefault(row["sample_id"], row["sequence"])
            self.first_origin.setdefault(row["origin"], row["sequence"])
            rule = self.initial_rules.get(qid)
            if (
                not rule
                or rule.type != "paired_count"
                or row["source_type"] != "paired_count"
                or not rule.disjoint
                or not rule.same_samples
                or row.get("label_version") != rule.label_version
                or row.get("sample_id") != rule.sample_id
            ):
                continue
            self.series[method.design(rule)].append((row["sequence"], key))

    def related(self, q):
        # Preserve direct references (including copies) without scanning the whole project per trial.
        rows = dict(self.rows[q["question_id"]])
        for key in json.loads(q["origin_refs"]):
            if key in self.data:
                rows[key] = self.data[key]
        for item in list(rows.values()):
            if item["source_type"] == "reference":
                for key in item["depends"]:
                    if key in self.data:
                        rows[key] = self.data[key]
        return dict(sorted(rows.items(), key=lambda pair: pair[1]["sequence"]))

    def eligible(self, trial, locked):
        rows = self.series[trial["design"]]
        start = bisect_right(rows, locked["cursor"], key=lambda pair: pair[0])
        sample = self.data[locked["input_id"]]["sample_id"]
        for i in range(start, len(rows)):
            sequence, key = rows[i]
            row = self.data[key]
            qid = row["question_id"]
            rule = self.initial_rules[qid]
            if (
                self.initial[qid]["sequence"] <= locked["question_cursor"]
                or rule.sample_id == sample
                or method.signature(rule) == trial["family"]
                or self.first_sample[rule.sample_id] != sequence
                or self.first_origin[row["origin"]] != sequence
            ):
                continue
            # Select before inspecting any count, assessment, deletion or later edit.
            return self.latest[qid], rule, row
        return None
