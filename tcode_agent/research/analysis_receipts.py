"""Post-consent input checks, restricted target and independent receipt verification."""

from __future__ import annotations

import asyncio
import csv
import io
import json
import math
import time
from collections import Counter
from fractions import Fraction

from ..runtime.sandbox import analysis as sandbox
from . import analysis_methods as methods
from . import question_inputs
from .decision_store import Conflict, digest
from .models import canonical_json


def _rows(work):
    """The broker has already consumed the single-use receipt before entering here."""
    files = work.spec["inputs"]
    design = work.spec["analysis"]
    if (
        len(files) != 2
        or files[0]["run"] == files[1]["run"]
        or files[0]["sha256"] == files[1]["sha256"]
        or digest(files) != work.spec["input_digest"]
    ):
        raise Conflict("原件标识或文件摘要不一致")
    data = []
    labels = design["labels"]
    for i, item in enumerate(files):
        raw, fmt = question_inputs.approved_data(work.s, item)
        source = csv.reader(
            io.StringIO(raw.decode("utf-8-sig"), newline=""),
            delimiter=fmt["delimiter"],
            strict=True,
        )
        next(source)
        rows = {}
        for values in source:
            if len(rows) >= min(question_inputs.MAX_ROWS, item["rows"]) or len(
                values
            ) != len(question_inputs.FIELDS):
                raise ValueError("样本数或字段不符")
            if any(
                not question_inputs._TOKEN.fullmatch(v)
                or v.casefold()
                in ("-", ".", "na", "nan", "null", "none", "unknown", "缺失", "未知")
                for v in values
            ):
                raise ValueError("缺失配对标识、预测、分组或标签")
            record = dict(zip(fmt["columns"], values, strict=True))
            ident = record["sample_id"]
            if ident in rows:
                raise ValueError("发现重复样本标识，不能任意选一行")
            if record["label_version"] != labels[i]:
                raise ValueError("标签版本与冻结方案不一致")
            rows[ident] = (record["group"], record["actual"], record["predicted"])
        if len(rows) != item["rows"]:
            raise ValueError("有效分母不符")
        data.append(rows)
    return data


def _check_sources(study, batches):
    if len(batches) != 2:
        raise ValueError("缺批次")
    for registration, rows in zip(study["registered"], batches, strict=True):
        groups = Counter(g for g, _, _ in rows.values())
        if (
            len(rows) != registration["n"]
            or dict(groups) != registration["groups"]
            or sum(y == p for _, y, p in rows.values()) != registration["hits"]
        ):
            raise Conflict("样本数、分组或正确数与授权原件不符")
    left, right = batches
    if study["method"] == methods.STRATA:
        if set(left) & set(right):
            raise Conflict("独立批次中存在重叠样本")
    elif not set(left) & set(right):
        raise Conflict("没有共同样本")


def _compare(study, batches, metrics):
    """Use set partitions, independent of the worker's relational join and sums."""
    _check_sources(study, batches)
    old, new = batches
    groups = sorted(study["registered"][0]["groups"])
    names = set(old) & set(new)
    valid = {k for k in names if old[k][0] == new[k][0] and old[k][2] == new[k][2]}
    if study["method"] == methods.STRATA:
        expected = []
        for name in groups:
            item = {"stratum": name}
            for i, rows in enumerate(batches):
                ids = {k for k, v in rows.items() if v[0] == name}
                if not ids:
                    raise Conflict("两批分层不重叠")
                item[f"n{i}"] = len(ids)
                item[f"hit{i}"] = len(ids) - sum(rows[k][1] != rows[k][2] for k in ids)
            expected.append(item)
        excluded = {}
    else:
        expected = []
        excluded = {
            "old_unmatched": len(old) - len(names),
            "new_unmatched": len(new) - len(names),
            "changed": len(names - valid),
            "duplicate_keys": 0,
            "missing_keys": 0,
        }
        for name in groups if study["method"] == methods.EXPLORATORY else [None]:
            common = {key for key in valid if name is None or old[key][0] == name}
            if not common:
                raise Conflict("缺少可比较的配对")
            hit0 = {k for k in common if old[k][1] == old[k][2]}
            hit1 = {k for k in common if new[k][1] == new[k][2]}
            expected.append(
                dict(
                    {"stratum": name} if name else {},
                    matched=len(common),
                    both=len(hit0 & hit1),
                    old_only=len(hit0 - hit1),
                    new_only=len(hit1 - hit0),
                    neither=len(common - (hit0 | hit1)),
                )
            )
    if canonical_json(metrics) != canonical_json(expected):
        raise Conflict("产物与原件独立校验不符")
    return excluded


def _identity(work):
    design = work.spec["analysis"]
    return {
        "contract": methods.CONTRACT,
        "request_key": work.key,
        "approved": work.binding,
        "owner": digest(work.s.scope),
        "inputs": work.spec["input_digest"],
        "target_version": work.spec["target"]["version"],
        "method": design["method"],
        "program": design["source_digest"],
        "environment": design["environment_digest"],
        "file": "result.json",
    }


def execute(work):
    """Private, already consumed target. The external broker may never supply program text."""
    started = time.monotonic()
    methods.verify_plan(work.spec)
    design = work.spec["analysis"]
    work.fence()
    batches = _rows(work)
    _check_sources(design, batches)
    inputs = [
        [i, k, *values, design["labels"][i]]
        for i, items in enumerate(batches)
        for k, values in items.items()
    ]
    sql = design["source"]
    runtime = sandbox.AnalysisRuntime(sql, inputs, work.fence)
    result = asyncio.run(
        runtime.run_once(sandbox.specification(design["environment"], sql))
    )
    if (
        result.exit_code != 0
        or result.status != "completed"
        or len(result.stdout.encode()) > 16384
    ):
        raise Conflict("本次执行没有有效产物")
    output = json.loads(result.stdout)
    artifact = {**_identity(work), "output": output}
    return {
        "complete": True,
        "artifact": artifact,
        "sha256": digest(artifact),
        "charge": {
            "pricing": "local_free",
            "currency": "CNY",
            "cost_micros": 0,
            "tool_calls": 1,
            "elapsed_ms": round((time.monotonic() - started) * 1000),
            "rows": len(inputs),
        },
    }


def _output(work, artifact, charge):
    expected = _identity(work)
    if (
        type(artifact) is not dict
        or set(artifact) != set(expected) | {"output"}
        or any(artifact.get(k) != v for k, v in expected.items())
    ):
        raise Conflict("受理号、来源、程序或运行环境与本次批准不一致")
    env = work.spec["analysis"]["environment"]
    value = artifact["output"]
    if (
        type(value) is not dict
        or set(value)
        != {"result", "engine", "exit", "peak_bytes", "query", "sandbox", "rows"}
        or value["query"] != expected["program"]
        or value["engine"] != env["sqlite"]
        or value["sandbox"] != env["platform"]
        or type(value["exit"]) is not int
        or value["exit"] != 0
        or type(value["rows"]) is not int
        or value["rows"] != charge["rows"]
        or type(value["peak_bytes"]) is not int
        or not 0 < value["peak_bytes"] <= env["limits"]["memory_bytes"]
    ):
        raise Conflict("环境、资源或完整退出凭据不符")
    return value["result"]


def validate(work, result):
    methods.verify_plan(work.spec)
    if (
        type(result) is not dict
        or set(result) != {"complete", "artifact", "sha256", "charge"}
        or result.get("complete") is not True
        or result.get("sha256") != digest(result.get("artifact"))
        or len(canonical_json(result).encode())
        > work.spec["target"]["limits"]["output_bytes"]
    ):
        raise Conflict("程序产物不完整、超限或摘要不符")
    charge = result["charge"]
    if (
        type(charge) is not dict
        or set(charge)
        != {"cost_micros", "tool_calls", "pricing", "rows", "currency", "elapsed_ms"}
        or charge["pricing"] != "local_free"
        or charge["currency"] != "CNY"
        or not all(
            type(charge[k]) is int
            for k in ("cost_micros", "tool_calls", "rows", "elapsed_ms")
        )
        or (charge["cost_micros"], charge["tool_calls"]) != (0, 1)
        or charge["rows"] != sum(item["rows"] for item in work.spec["inputs"])
        or not 0
        <= charge["elapsed_ms"]
        <= work.spec["target"]["limits"]["wall_seconds"] * 1000
    ):
        raise Conflict("费用或使用回执不符")
    metrics = _output(work, result["artifact"], charge)
    excluded = _compare(work.spec["analysis"], _rows(work), metrics)
    return {
        "rows": metrics,
        "excluded": excluded,
        "runtime": {
            k: v for k, v in result["artifact"]["output"].items() if k != "result"
        },
    }, digest(work.spec["analysis"]["labels"])


def _pair(row):
    n = row["matched"]
    fields = ("both", "old_only", "new_only", "neither")
    if (
        type(n) is not int
        or n <= 0
        or set(row) - {"stratum"} != set(fields) | {"matched"}
        or not all(type(row[k]) is int and row[k] >= 0 for k in fields)
        or sum(row[k] for k in fields) != n
    ):
        raise Conflict("配对分母与四格表不符")
    left = row["both"] + row["old_only"]
    right = row["both"] + row["new_only"]
    diff = right - left
    discordant = row["old_only"] + row["new_only"]
    interval = None
    if n >= 30 and discordant >= 10 and n * discordant > diff**2:
        # Normal approximation for the mean of paired differences in {-1,0,1}.
        radius = 1.96 * math.sqrt((discordant - diff**2 / n) / ((n - 1) * n))
        interval = [
            round(100 * max(-1, min(1, diff / n + sign * radius)), 2)
            for sign in (-1, 1)
        ]
    return {
        **row,
        "before": [left, n],
        "after": [right, n],
        "points": round(100 * diff / n, 6),
        "interval": interval,
        "unit": "百分点",
    }


def _change(points):
    if points == 0:
        return "正确率未变"
    return f"正确率{'上升' if points > 0 else '下降'} {abs(points):.2f} 个百分点"


def display(key, measurements):
    rows = measurements.get("rows")
    if (
        key not in methods.REGISTRY
        or not isinstance(rows, list)
        or not rows
        or any(not isinstance(row, dict) for row in rows)
    ):
        raise Conflict("未知方法或缺少核验结果")
    if key in (methods.EXPLORATORY, methods.STRATA):
        if any(
            not isinstance(row.get("stratum"), str) or not row["stratum"].strip()
            for row in rows
        ):
            raise Conflict("分组标识缺失")
        rows = sorted(rows, key=lambda row: row["stratum"])
    if key == methods.STRATA:
        if (
            len(rows) != 2
            or len({r["stratum"] for r in rows}) != 2
            or any(set(r) != {"stratum", "n0", "n1", "hit0", "hit1"} for r in rows)
            or any(
                type(r[f"n{i}"]) is not int
                or type(r[f"hit{i}"]) is not int
                or r[f"n{i}"] <= 0
                or not 0 <= r[f"hit{i}"] <= r[f"n{i}"]
                for r in rows
                for i in (0, 1)
            )
        ):
            raise Conflict("未覆盖的层不能计零")
        total = sum(r["n0"] + r["n1"] for r in rows)
        weights = [Fraction(r["n0"] + r["n1"], total) for r in rows]
        rates = [
            sum(
                w * Fraction(r[f"hit{i}"], r[f"n{i}"])
                for w, r in zip(weights, rows, strict=True)
            )
            for i in (0, 1)
        ]
        points = float((rates[1] - rates[0]) * 100)
        table = [
            {
                "stratum": r["stratum"],
                "weight": [r["n0"] + r["n1"], total],
                "before": [r["hit0"], r["n0"]],
                "after": [r["hit1"], r["n1"]],
            }
            for r in rows
        ]
        return {
            "table": table,
            "points": round(points, 6),
            "rates": [float(x) for x in rates],
            "unit": "百分点",
            "headline": "按合并构成比较，" + _change(round(points, 6)),
            "summary": f"按两批合并构成标准化，正确率变化 {points:+.2f} 个百分点。权重来自合并分母，不能判定原因。",
        }
    skipped = measurements.get("excluded")
    if (
        not isinstance(skipped, dict)
        or set(skipped)
        != {
            "old_unmatched",
            "new_unmatched",
            "changed",
            "duplicate_keys",
            "missing_keys",
        }
        or any(type(v) is not int or v < 0 for v in skipped.values())
        or skipped["duplicate_keys"]
        or skipped["missing_keys"]
    ):
        raise Conflict("配对键或排除分母不可靠，未采纳本次结果")
    if any(
        "matched" not in r or key == methods.PAIRED and "stratum" in r for r in rows
    ):
        raise Conflict("配对方法与已登记分组不符")
    table = [_pair(row) for row in rows]
    n = sum(row["matched"] for row in table)
    if key == methods.PAIRED:
        if len(table) != 1:
            raise Conflict("本次只批准一次整体比较")
        first = table[0]
        headline = f"{n} 对样本中，{_change(first['points'])}"
        summary = f"同一样本共 {n} 对，换用新标签后正确率变化 {first['points']:+.2f} 个百分点。"
    else:
        if len(table) != 2 or len({row["stratum"] for row in table}) != 2:
            raise Conflict("分层配对不完整")
        headline = f"已分组核对 {n} 对样本（探索性）"
        summary = f"探索性分组核对覆盖 {n} 对，各组分别报告，保留原先预测。"
    return {
        "table": table,
        "excluded": measurements["excluded"],
        "headline": headline,
        "unit": "百分点",
        "summary": summary + "仅适用于匹配成功的样本，仍需核对未匹配部分和其他解释。",
    }
