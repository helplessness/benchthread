"""Compare independently scored, paired GUI runs. Never read prompts or images.

The input CSV contains a task ID and repeat number, both variants, elapsed
time, checks from the fixture and actual provider call counts. An incomplete
pair is an error. Failed attempts stay in the all-runs totals. Latency of
verified work is compared only where both sides passed.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import re
from pathlib import Path
from statistics import median

VARIANTS = ("before", "after")
SURFACES = ("desktop", "browser")
COUNTS = ("repeat", "elapsed_ms", "steps", "verified", "actions", "answer_ok",
          "completed", "deepseek", "kimi", "jev", "focus_events", "global_input")
COLUMNS = ("surface", "case", "variant", *COUNTS)


def read_trials(stream):
    reader = csv.DictReader(stream)
    if not reader.fieldnames or sorted(reader.fieldnames) != sorted(COLUMNS):
        raise ValueError("unexpected GUI benchmark columns")
    for n, row in enumerate(reader, 2):
        if (None in row or row["surface"] not in SURFACES or row["variant"] not in VARIANTS
                or not re.fullmatch(r"[a-zA-Z0-9_-]{1,48}", row["case"] or "")
                or any(not re.fullmatch(r"[0-9]{1,9}", row[k] or "") for k in COUNTS)):
            raise ValueError(f"invalid trial at row {n}")
        row.update({k: int(row[k]) for k in COUNTS})
        if (not row["repeat"] or not row["elapsed_ms"] or not row["steps"]
                or row["verified"] > min(row["steps"], row["actions"])
                or row["answer_ok"] > 1 or row["completed"] > 1):
            raise ValueError(f"inconsistent evidence at row {n}")
        row["result_ok"] = bool(row["answer_ok"] and row["completed"] and
                                row["verified"] == row["steps"] and
                                not row["focus_events"] and not row["global_input"])
        row["ok"] = row["result_ok"] and row["steps"] == row["actions"]
        yield row


def totals(items):
    def total(key):
        return sum(r[key] for r in items)
    times = sorted(r["elapsed_ms"] for r in items)
    return {
        "trials": len(items), "first_pass": total("ok"), "answers": total("answer_ok"),
        "verified_tasks": total("result_ok"),
        "steps": total("steps"), "verified": total("verified"), "actions": total("actions"),
        "elapsed_ms": sum(times), "median_ms": median(times),
        "p95_ms": times[math.ceil(.95*len(times)) - 1],
        "calls": sum(total(k) for k in ("deepseek", "kimi", "jev")),
        **{k: total(k) for k in ("deepseek", "kimi", "jev", "focus_events", "global_input")},
    }


def _paired(entries, check):
    passed = [p for p in entries if all(r[check] for r in p.values())]
    savings = [p["before"]["elapsed_ms"] - p["after"]["elapsed_ms"] for p in passed]
    return {
        "pairs": len(passed), "faster": sum(x > 0 for x in savings),
        "median_saved_ms": median(savings) if savings else None,
        **{v + "_ms": sum(p[v]["elapsed_ms"] for p in passed) for v in VARIANTS},
    }


def compare(rows):
    pairs = {}
    for row in rows:
        key = row["surface"], row["case"], row["repeat"]
        selected = pairs.setdefault(key, {})
        if row["variant"] in selected:
            raise ValueError("duplicate trial")
        selected[row["variant"]] = row
    if not pairs or any(len(p) != 2 or p["before"]["steps"] != p["after"]["steps"] for p in pairs.values()):
        raise ValueError("missing or mismatched paired trial")
    report = {}
    for surface in (*SURFACES, "all"):
        entries = [p for k, p in pairs.items() if surface == "all" or k[0] == surface]
        if not entries:
            continue
        result = {v: totals([p[v] for p in entries]) for v in VARIANTS}
        result["paired_successes"] = _paired(entries, "ok")
        # An extra observation can recover a correct answer. Its cost is
        # relevant to the user even when neither variant passes first try.
        result["paired_verified_tasks"] = _paired(entries, "result_ok")
        # A new failure on one scenario cannot be offset by a fix on another.
        result["new_failures"] = sum(p["before"]["ok"] and not p["after"]["ok"] for p in entries)
        report[surface] = result
    return report


def regressions(report, *, max_slowdown=None, max_extra_calls=None):
    errors = []
    for name, data in report.items():
        if name == "all":
            continue
        new, matched = data["after"], data["paired_successes"]
        if any(data[v]["global_input"] or data[v]["focus_events"] for v in VARIANTS):
            errors.append(name + "_input")
        if data["new_failures"] or not matched["pairs"]:
            errors.append(name + "_verification")
        if max_slowdown is not None and matched["after_ms"] > matched["before_ms"] * (1 + max_slowdown):
            errors.append(name + "_latency")
        if max_extra_calls is not None and new["calls"] - data["before"]["calls"] > max_extra_calls:
            errors.append(name + "_calls")
    return errors


def main():
    parser = argparse.ArgumentParser(description="比较成对的 GUI 实测结果，输出首次通过数、延迟和调用次数")
    parser.add_argument("csv", type=Path)
    parser.add_argument("--check", action="store_true", help="遇到焦点、全局输入或首次通过回退时退出码为 1")
    parser.add_argument("--max-slowdown", type=float, help="允许的相对耗时增加，例如 0.10")
    parser.add_argument("--max-extra-calls", type=int, help="每类界面允许的调用总数增量")
    args = parser.parse_args()
    if ((args.max_slowdown is not None and (not math.isfinite(args.max_slowdown) or args.max_slowdown < 0))
            or (args.max_extra_calls is not None and args.max_extra_calls < 0)):
        parser.error("阈值必须是非负有限数")
    try:
        with args.csv.open(encoding="utf-8-sig", newline="") as f:
            report = compare(read_trials(f))
    except (ValueError, csv.Error, OSError) as exc:
        parser.error(f"无法核验对照数据（{type(exc).__name__}）")
    errors = regressions(report, max_slowdown=args.max_slowdown, max_extra_calls=args.max_extra_calls)
    print(json.dumps({**report, "regressions": errors}, indent=2))
    return int(bool(errors) and (args.check or args.max_slowdown is not None or args.max_extra_calls is not None))


if __name__ == "__main__":
    raise SystemExit(main())
