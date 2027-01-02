"""Bounded analyses over registered units. No optional scientific dependency is needed."""

from __future__ import annotations

import base64
import binascii
import csv
import io
import math
import random
import statistics as stats
from collections import defaultdict
from fractions import Fraction
from typing import Literal

from pydantic import Field, FiniteFloat, field_validator, model_validator

from .decision_models import Contract, Count, Key, Write
from .decision_store import digest

VERSION = "unit-statistics/3"
MAX_ROWS = 2000
DRAWS = 2000
MAPPING = ("value", "sample_id", "unit_id", "group", "pair_id", "batch", "time", "replicate", "stratum")
Design = Literal["description", "single", "paired", "groups"]


class Reading(Contract):
    value: FiniteFloat | None = None
    sample_id: str = Field(default="", max_length=128)
    unit_id: str = Field(default="", max_length=128)
    group: str = Field(default="", max_length=128)
    pair_id: str = Field(default="", max_length=128)
    batch: str = Field(default="", max_length=128)
    time: str = Field(default="", max_length=128)
    replicate: str = Field(default="", max_length=128)
    stratum: str = Field(default="", max_length=128)

    @field_validator("value", mode="before")
    @classmethod
    def number(cls, value):
        if value is not None and (type(value) not in (float, int) or abs(value) > 1e100):
            raise ValueError("请核对有限数值和单位")
        return value


class Dataset(Write):
    protocol_id: Key
    source: Key
    source_version: Key = "1"
    unit: Key
    method: Key
    conditions: str = Field(min_length=1, max_length=400)
    kind: Literal["measurement", "prediction", "literature"] = "measurement"
    input_ids: list[Key] = Field(default_factory=list, max_length=8)
    rows: list[Reading] = Field(default_factory=list, max_length=6)
    filename: str = Field(default="", max_length=160)
    csv_base64: str = Field(default="", max_length=1_400_000)
    columns: dict[str, str] = Field(default_factory=dict, max_length=len(MAPPING))
    supersedes_id: str = Field(default="", max_length=200)
    edit_row: Count | None = None
    correction: Reading | None = None
    confirm: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def consistent(self):
        if not self.confirm:
            raise ValueError("请先确认本地分析范围")
        if sum(map(bool, (self.rows, self.csv_base64, self.input_ids, self.supersedes_id))) != 1:
            raise ValueError("请选择已有批次、少量记录或一份表格")
        if bool(self.supersedes_id) != (self.edit_row is not None and self.correction is not None):
            raise ValueError("更正需要原记录和单个行号")
        if set(self.columns) - set(MAPPING) or len(set(self.columns.values())) != len(self.columns):
            raise ValueError("请检查已有列的映射。每个字段使用不同的列")
        if self.csv_base64 and (
            not self.filename.lower().endswith((".csv", ".tsv"))
            or any(char in self.filename for char in ("/", "\\", "\x00"))
            or not self.columns.get("value")
        ):
            raise ValueError("请选择 CSV 或 TSV 表格和数值列")
        return self


def measurement_identity(rows):
    """Retain multiplicity while ignoring file name, column order and row order."""
    return digest(sorted(digest(Reading.model_validate(r).model_dump()) for r in rows))


def read_table(command: Dataset):
    try:
        raw = base64.b64decode(command.csv_base64, validate=True)
        if len(raw) > 1024 * 1024:
            raise ValueError("表格最多 1 MiB")
        rows = csv.reader(
            io.StringIO(raw.decode("utf-8-sig"), newline=""),
            strict=True,
            delimiter="\t" if command.filename.lower().endswith(".tsv") else ",",
        )
        header = [x.strip() for x in next(rows, [])]
        if not header or any(header.count(name) != 1 for name in command.columns.values()):
            raise ValueError("选中的列不存在或重名")
        chosen = {key: header.index(name) for key, name in command.columns.items()}
        labels = {
            "unit": ({"单位", "unit", "units"}, "单位"),
            "method": ({"方法", "method"}, "测量方法"),
            "conditions": ({"条件", "condition", "conditions"}, "测量条件"),
        }
        metadata = [
            (i, getattr(command, key), label)
            for key, (names, label) in labels.items()
            for i, name in enumerate(header)
            if name.casefold() in names and i not in chosen.values()
        ]
        data = []
        for fields in rows:
            if not fields:
                continue
            if len(fields) != len(header):
                raise ValueError(f"第 {rows.line_num} 行列数不一致")
            for index, expected, label in metadata:
                actual = fields[index].strip()
                if actual and actual != expected:
                    raise ValueError(f"第 {rows.line_num} 行{label}与本次声明不符，请先核对，无法合并")
            mapped = {k: fields[i].strip() for k, i in chosen.items()}
            try:
                value = mapped.pop("value")
                reading = None if value.lower() in {"", "na", "n/a", "null"} else float(value)
                data.append(Reading(value=reading, **mapped).model_dump())
            except (ValueError, OverflowError) as exc:
                raise ValueError(f"请检查第 {rows.line_num} 行，读数必须为有限数字或空值") from exc
            if len(data) > MAX_ROWS:
                raise ValueError("单次复核最多 2,000 行，请核对所选范围")
        if not data:
            raise ValueError("没有可用记录")
        return raw, data
    except (UnicodeError, binascii.Error, csv.Error) as exc:
        raise ValueError("表格解析失败，请检查 UTF-8 编码和分隔符") from exc


def describe(values):
    if not values:
        return dict(n=0, mean=None, median=None, sd=None, q1=None, q3=None, outliers=0)
    n = len(values)
    if n == 1:
        q1 = q3 = values[0]
    else:
        q1, _, q3 = stats.quantiles(values, n=4, method="inclusive")
    radius = 1.5 * (q3 - q1)
    return dict(
        n=n,
        mean=stats.fmean(values),
        median=stats.median(values),
        sd=stats.stdev(values) if n >= 2 else None,
        q1=q1,
        q3=q3,
        outliers=sum(v < q1 - radius or v > q3 + radius for v in values),
    )


def _mean_interval(units, seed, comparisons, control=()):
    """Resample independent units. Preserve the decimal boundary even for a difference of means."""
    rng = random.Random(seed)
    # Scale once. All draws then use integer sums, avoiding both millions
    # of Fraction additions and rounding each group before subtracting.
    scale = math.lcm(*(v.denominator for v in (*units, *control)))
    values = [int(v * scale) for v in units]
    reference = [int(v * scale) for v in control]
    n, m = len(values), len(reference) or 1
    denominator = scale * n * m
    samples = []
    for _ in range(DRAWS):
        number = sum(rng.choices(values, k=n)) * m
        if reference:
            number -= sum(rng.choices(reference, k=m)) * n
        samples.append(number)
    samples.sort()
    low = DRAWS // (40 * comparisons)
    return Fraction(samples[low], denominator), Fraction(samples[-1 - low], denominator)


def _sign_test(values, reference):
    # Exact two-sided sign test. Ties are reported separately. It tests a
    # direction, not the mean and not equivalence within a margin.
    plus = sum(v > reference for v in values)
    minus = sum(v < reference for v in values)
    n = plus + minus
    if not n:
        return None
    return min(1.0, (2 * sum(math.comb(n, k) for k in range(min(plus, minus) + 1))) / (2**n))


def _collapse(records, design, groups, issues):
    index = defaultdict(list)
    for row in records:
        if not row["unit_id"]:
            issues.add("unit_unknown")
            return {}
        index[row["unit_id"], row["group"]].append(row)
    if design in ("groups", "paired") and ({r["group"] for r in records} != set(groups) or len(groups) != 2):
        issues.add("group_mismatch")
    if design == "single" and len({r["group"] for r in records}) > 1:
        issues.add("mixed_groups")
    result = {}
    assigned = {}
    for (unit, group), rows in sorted(index.items()):
        pair_ids = {r["pair_id"] for r in rows}
        if design == "paired" and (len(pair_ids) != 1 or "" in pair_ids):
            issues.add("pair_unknown")
        pid = next(iter(pair_ids)) if len(pair_ids) == 1 else ""
        if unit in assigned and (design != "paired" or assigned[unit] != pid):
            issues.add("unit_reused")
        assigned[unit] = pid
        if len(rows) > 1:
            ids = {r["replicate"] for r in rows}
            if "" in ids or len(ids) != len(rows) or len({(r["batch"], r["time"]) for r in rows}) != 1:
                issues.add("repeat_unclear")
        values = [r["value"] for r in rows if r["value"] is not None]
        if values:
            result[unit, group] = pid, sum(Fraction(str(v)) for v in values) / len(values)
    return result


def analyze(records, config, *, timing, incompatibility=()):
    if not records or len(records) > MAX_ROWS:
        raise ValueError("请检查读数范围")
    rows = [Reading.model_validate(r).model_dump() for r in records]
    source_digest = digest(rows)
    identity = measurement_identity(rows)
    issues = set(incompatibility)
    values = [r["value"] for r in rows if r["value"] is not None]
    design, groups = config["design"], config.get("groups", [])
    if len(values) != len(rows):
        issues.add("missing")
    if timing != "prospective":
        issues.add("retrospective" if timing == "retrospective" else "timing_unknown")
    if design == "description":
        issues.add("descriptive")
    if config.get("multiple", "explore") == "explore" and len(config.get("comparisons", [])) > 1:
        issues.add("multiple_exploratory")
    if config.get("interim") != "final":
        issues.add("interim")
    strata = defaultdict(list)
    pairs_by_stratum = defaultdict(set)
    strata_by_unit = defaultdict(set)
    summaries = defaultdict(list)
    samples = defaultdict(set)
    for r in rows:
        if config.get("unit_of_analysis") == "batch":
            # A repeated reading within the same batch never creates another independent batch.
            if r["batch"]:
                r["unit_id"] = r["batch"]
            else:
                issues.add("batch_unknown")
        if design == "paired" and r["pair_id"]:
            pairs_by_stratum[r["pair_id"]].add(r["stratum"])
        if r["sample_id"]:
            samples[r["sample_id"]].add(r["pair_id"] if design == "paired" else r["unit_id"])
        strata[r["stratum"]].append(r)
        if r["unit_id"]:
            strata_by_unit[r["unit_id"]].add(r["stratum"])
        if r["value"] is not None:
            summaries[r["stratum"], r["group"]].append(r["value"])
    if len(strata) > 64 or len(summaries) > 128:
        raise ValueError("请核对分层和分组列，避免把样本编号当分组")
    if any(len(keys) > 1 for keys in samples.values()):
        issues.add("sample_reused")
    if any(len(keys) > 1 for keys in strata_by_unit.values()):
        issues.add("unit_across_strata")
    if any(len(keys) > 1 for keys in pairs_by_stratum.values()):
        issues.add("pair_across_strata")
    if len(strata) > 1 and not config.get("stratified"):
        issues.add("unexpected_strata")
    if config.get("stratified") and "" in strata:
        issues.add("stratum_missing")
    rule = config["rule"]
    result = dict(
        algorithm=VERSION,
        seed=config["seed"],
        design=design,
        timing=timing,
        rows=len(rows),
        missing=len(rows) - len(values),
        summary=describe(values),
        independent_n=len(strata_by_unit) if all(r["unit_id"] for r in rows) else None,
        groups=[dict(stratum=k[0], group=k[1], **describe(v)) for k, v in sorted(summaries.items())],
        input_digest=source_digest,
        measurement_identity=identity,
        plan_digest=digest(config),
        strata=[],
        warnings=[],
        evidence="descriptive",
        interval_method="none",
        test_method="none",
    )
    if design == "paired":
        result["independent_n"] = (
            len(pairs_by_stratum) if all(r["pair_id"] and r["unit_id"] for r in rows) else None
        )
    if result["summary"]["outliers"] or any(g["outliers"] for g in result["groups"]):
        result["warnings"].append("outliers_retained")
    prepared = []
    for name, members in sorted(strata.items()):
        units = _collapse(members, design, groups, issues)
        differences = []
        means = {g: [v for (_, group), (_, v) in units.items() if group == g] for g in groups}
        if design == "paired":
            pairs = defaultdict(dict)
            for (_, group), (pid, value) in units.items():
                if group in pairs[pid]:
                    issues.add("duplicate_pair")
                pairs[pid][group] = value
            for _, pair in sorted(pairs.items()):
                if len(groups) != 2 or not all(g in pair for g in groups):
                    issues.add("pair_incomplete")
                else:
                    differences.append(pair[groups[1]] - pair[groups[0]])
            if units and not differences:
                issues.add("pair_incomplete")
        elif design == "single" and "mixed_groups" not in issues:
            differences = [v for _, v in units.values()]
        elif design == "groups" and len(groups) == 2 and all(means.values()):
            if any(len(v) < max(rule["min_repeats"], 5) for v in means.values()):
                issues.add("few_units")
        if design in ("single", "paired") and len(differences) < max(rule["min_repeats"], 5):
            issues.add("few_units")
        is_valid = not issues.intersection(
            {
                "duplicate_pair",
                "pair_incomplete",
                "pair_unknown",
                "unit_reused",
                "group_mismatch",
                "unit_unknown",
                "mixed_groups",
                "repeat_unclear",
                "unit_across_strata",
                "sample_reused",
                "missing",
                "method_mismatch",
                "unit_mismatch",
                "conditions_mismatch",
                "kind_mismatch",
                "metric_mismatch",
                "pair_across_strata",
                "batch_unknown",
                "unexpected_strata",
                "stratum_missing",
            }
        )
        item = dict(
            stratum=name,
            units=len(units),
            unit_summaries={g: describe(list(map(float, v))) for g, v in means.items()},
        )
        if design == "paired":
            item["units"] = len(differences) if is_valid else None
            if not is_valid:
                result["independent_n"] = None
        estimate = None
        if is_valid and differences:
            item["unit_statistics"] = describe(list(map(float, differences)))
            estimate = sum(differences) / len(differences)
        if is_valid and design == "groups" and means and all(means.values()):
            left, right = (means[group] for group in groups)
            estimate = sum(right) / len(right) - sum(left) / len(left)
        if estimate is not None:
            item["estimate"] = float(estimate)
        if estimate is not None and not issues.intersection({"statistic_mismatch", "baseline_missing"}):
            margin = Fraction(str(config["meaningful"]))
            threshold = Fraction(str(rule["threshold"]))
            target = threshold - margin if rule["direction"] == "le" else threshold + margin
            item["practical"] = estimate <= target if rule["direction"] == "le" else estimate >= target
        result["strata"].append(item)
        prepared.append((item, means, differences))
    if issues.intersection(
        {"unit_across_strata", "batch_unknown", "unit_reused", "pair_across_strata", "sample_reused"}
    ):
        result["independent_n"] = None
    result["warnings"] += sorted(issues)
    if issues or not all("estimate" in item for item, _, _ in prepared):
        return result
    factor = max(1, len(config.get("comparisons", []))) * len(strata)
    if factor > 25:
        result["warnings"].append("too_many_comparisons")
        return result
    result.update(
        interval_method="percentile_bootstrap",
        draws=DRAWS,
        evidence="registered_estimate",
        simultaneous_level=0.95,
        correction="bonferroni" if factor > 1 else "none",
        comparisons=factor,
    )
    for i, (item, means, differences) in enumerate(prepared):
        seed = config["seed"] + i
        threshold = Fraction(str(rule["threshold"]))
        if differences:
            lo, hi = _mean_interval(differences, seed, factor)
            test = _sign_test(differences, threshold)
            result["test_method"] = "exact_two_sided_sign"
            item.update(
                p_adjusted=min(1, test * factor) if test is not None else None,
                ties=sum(x == threshold for x in differences),
            )
        else:
            a, b = means[groups[0]], means[groups[1]]
            lo, hi = _mean_interval(b, seed, factor, control=a)
        item["interval"] = [float(lo), float(hi)]
        # A point estimate alone cannot turn a noisy observation into support
        # or a counterexample. Separate the criterion from the practical margin.
        margin = Fraction(str(config["meaningful"]))
        if rule["direction"] == "le":
            meets, misses = hi <= threshold - margin, lo > threshold
        else:
            meets, misses = lo >= threshold + margin, hi < threshold
        item["interval_outcome"] = "met" if meets else "missed" if misses else "uncertain"
    if any(i["interval_outcome"] == "uncertain" for i in result["strata"]):
        result["warnings"].append("inconclusive_interval")
    if len({i["interval_outcome"] for i in result["strata"]}) > 1:
        result["warnings"].append("heterogeneous_strata")
    return result
