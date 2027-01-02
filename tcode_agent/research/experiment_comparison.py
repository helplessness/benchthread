"""Read two frozen records. Never dispatch a run or look up the live workspace files."""

from __future__ import annotations

import csv
import math
import re
from collections import Counter
from contextlib import closing
from pathlib import PurePath

from fastapi import HTTPException

from . import question_inputs
from .decision_store import DecisionStore
from .experiment_store import COMPARISON_FIELDS, ResearchExperiment
from .history_science import reported_counts, reported_units
from .store import ResearchEventStore


def _versions(files) -> list[str]:
    if not isinstance(files, list) or not files:
        return []
    hashes = [f.get("sha256") if isinstance(f, dict) else None for f in files]
    if not all(isinstance(h, str) and re.fullmatch("[0-9a-f]{64}", h) for h in hashes):
        return []
    # Input slots can have different roles. Sorting the digests would accept
    # the same two files with the reference and treatment interchanged.
    return hashes


def _parent(db, store: DecisionStore, item: ResearchExperiment) -> bool | None:
    if not item.parent_experiment_id:
        return False if item.execution_manifest.get("inputs_from_parent") else None
    if item.parent_experiment_id == item.experiment_id:
        return False
    parent = store.one(db, "research_experiments", "experiment_id=? AND frozen_at<>''",
                       item.parent_experiment_id, required=False)
    if not parent or (parent["hypothesis_id"], parent["hypothesis_revision"]) != (
        item.hypothesis_id, item.hypothesis_revision
    ):
        return False
    if item.execution_manifest.get("inputs_from_parent"):
        inherited = _versions(ResearchExperiment.from_row(parent).output_artifacts)
        if not inherited or inherited != _versions(item.input_artifacts):
            return False
    return True


def _read_pair(left_id, right_id, owner):
    if not left_id or not right_id or left_id == right_id:
        raise ValueError("请选择同一课题下两个不同实验。")
    db = ResearchEventStore.read_connection(owner["workdir"])
    if db is None:
        raise LookupError("实验记录不可用。")
    with closing(db):
        row = db.execute(
            "SELECT research_id FROM research_experiments WHERE experiment_id=? "
            "AND tenant_id=? AND user_id=? AND workspace_id=?",
            (left_id, owner["tenant_id"], owner["user_id"], owner["workspace_id"]),
        ).fetchone()
    if not row:
        raise LookupError("实验记录不可用。")
    store = DecisionStore(**owner, research_id=row["research_id"])
    # Re-read both records and their parents under the same project and
    # workspace binding. The preliminary lookup only identifies that project.
    with store.transaction() as db:
        items = [ResearchExperiment.from_row(store.one(db, "research_experiments", "experiment_id=?", key))
                 for key in (left_id, right_id)]
        parents = [_parent(db, store, item) for item in items]
    return store, items, parents


def _samples(store, artifact, fmt, stage, snapshot):
    # Use only the exact content-addressed output of this stage. Individual rows
    # and their identifiers are local to this check, never part of its response.
    outputs = stage.get("artifacts")
    name = artifact.get("name")
    if not isinstance(outputs, dict) or not isinstance(name, str) or not name:
        raise ValueError("缺少产物引用")
    ref = outputs.get(name)
    if isinstance(ref, dict):
        if "sha256" in ref and ref["sha256"] != artifact["sha256"]:
            raise ValueError("冻结版本与回执不符")
        ref = ref.get("relative_path") or ref.get("path")
    if not isinstance(ref, str):
        raise ValueError("缺少产物路径")
    path = PurePath(ref)
    if path.is_absolute():
        root = snapshot.get("execution_workdir")
        if not isinstance(root, str) or not root:
            raise ValueError("缺少产物目录")
        path = path.relative_to(root)
    if path.as_posix() != artifact["relative_path"]:
        raise ValueError("冻结产物与运行记录不符")
    raw, fmt = question_inputs.approved_data(store, dict(sha256=artifact["sha256"], size=artifact["size"], **fmt))
    rows = {}
    for row in question_inputs.prediction_rows(raw, fmt):
        key = row["sample_id"]
        if key in rows:
            raise ValueError("样本编号重复")
        rows[key] = (row["group"], row["actual"], row["label_version"], row["predicted"])
    if not rows or len({v[2] for v in rows.values()}) != 1:
        raise ValueError("样本为空或标签版本不唯一")
    return rows


def _reported_metric(item, stage, rows):
    # A displayed fraction is not enough. Match the recorded denominator,
    # groups and numerator to the checked prediction table, never invent a score.
    counts = reported_counts(item.result_summary)
    text = stage.get("result_summary")
    if not counts or not isinstance(text, str) or counts != reported_counts(text):
        return {}
    hits, total, groups, detail = counts
    verified = Counter(g for g, actual, _, prediction in rows.values() if actual == prediction)
    if (total != len(rows) or groups != Counter(v[0] for v in rows.values()) or hits != sum(verified.values())
            or any(verified[g] != k for g, k in detail.items())):
        return {}
    return dict(metric="总体正确数", value=f"{hits}/{total}", unit="条", definition="预测与真实标签相同的条数 / 全部样本数")


def _side(store: DecisionStore, item: ResearchExperiment, parent: bool | None, missing: list[str]):
    snapshot = item.run_snapshot
    versions = _versions(item.input_artifacts)
    facts = dict(input_versions=versions, parent_frozen=parent, receipt=False)
    if parent is False:
        missing.append("父实验或继承的输入版本无法核实")
    if not versions:
        missing.append("缺少冻结输入版本")
    if not (item.frozen_at and item.status == "completed" and item.workflow_run_id
            and snapshot.get("workflow_run_id") == item.workflow_run_id and snapshot.get("status") == "completed"):
        missing.append("缺少与冻结实验匹配的完成回执")
        return facts, {}
    tables = list(question_inputs.prediction_artifacts(item.output_artifacts))
    if len(tables) != 1:
        missing.append("多份逐条结果无法唯一定位" if tables else "缺少带样本编号的冻结证据")
        return facts, {}
    artifact, fmt = tables[0]
    stage_id = artifact.get("producer_stage_id")
    stages = snapshot.get("stages")
    if not isinstance(stages, list) or not isinstance(stage_id, str) or not stage_id:
        missing.append("缺少产物对应的阶段完成回执")
        return facts, {}
    stages = [s for s in stages if isinstance(s, dict) and s.get("stage_id") == stage_id]
    if len(stages) != 1 or stages[0].get("status") != "committed":
        missing.append("缺少产物对应的阶段完成回执")
        return facts, {}
    stage = stages[0]
    validation = stage.get("validation")
    if (not isinstance(validation, dict) or validation.get("ok") is not True
            or item.metrics.get(stage_id) != validation):
        missing.append("指标与运行核验记录不符")
        return facts, {}
    facts["receipt"] = True
    try:
        rows = _samples(store, artifact, fmt, stage, snapshot)
    except (OSError, HTTPException, ValueError, csv.Error):
        missing.append("冻结证据或样本编号无法核实，请检查文件版本、重复编号和缺失项")
        return facts, {}
    facts.update(sample_count=len(rows), label_version=next(iter(rows.values()))[2], evidence=artifact["sha256"])
    if "sample_count" in validation and validation["sample_count"] != len(rows):
        missing.append("回执样本数与冻结证据不符")
        return facts, rows
    # Respect the declared metric, even if its definition is incomplete. Never
    # silently substitute a different metric inferred from a text summary.
    declared = any(k in validation for k in ("metric", "definition", "unit", "value"))
    text = stage.get("result_summary")
    reports = item.result_summary + "\n" + (text if isinstance(text, str) else "")
    if any(unit != validation.get("unit", "条") for unit in reported_units(reports)):
        missing.append("摘要中标明的单位与核验口径不符")
        return facts, rows
    if not declared and re.search(r"指标定义|指标口径|计算口径|metric definition", reports, re.I):
        missing.append("无法仅凭正确数核实摘要中的指标定义")
        return facts, rows
    metric = validation if declared else _reported_metric(item, stage, rows)
    if not metric:
        missing.append("无法从冻结证据核实指标、定义和读数")
        return facts, rows
    for key, label in (("metric", "指标名称"), ("definition", "指标定义"), ("unit", "指标单位")):
        value = metric.get(key)
        if (isinstance(value, str) and value.strip().casefold() not in
                {"", "-", "n/a", "null", "unknown", "未知", "未记录", "未定义", "待定"}):
            facts[key] = value.strip()
        else:
            missing.append("缺少" + label)
    value = metric.get("value")
    if type(value) is int or (type(value) is float and math.isfinite(value)) or not declared:
        facts["value"] = value
    else:
        missing.append("缺少已核实的指标值")
    return facts, rows


def compare_experiments(left_id: str, right_id: str, **owner):
    store, (a, b), parents = _read_pair(left_id, right_id, owner)
    left_gaps, right_gaps = [], []
    left, rows_a = _side(store, a, parents[0], left_gaps)
    right, rows_b = _side(store, b, parents[1], right_gaps)
    missing = [f"{side} · {'、'.join(gaps)}" for side, gaps in (("A", left_gaps), ("B", right_gaps)) if gaps]
    conflicts = []
    if a.workflow_run_id and a.workflow_run_id == b.workflow_run_id:
        missing.append("两条记录引用同一次运行，缺少独立回执")
    for key, label in (("input_versions", "输入版本"), ("metric", "指标名称"), ("unit", "指标单位"),
                       ("definition", "指标定义"), ("label_version", "标签版本")):
        if left.get(key) and right.get(key) and left[key] != right[key]:
            conflicts.append(label + "不同")
    if rows_a and rows_b:
        if rows_a.keys() != rows_b.keys():
            common = len(rows_a.keys() & rows_b.keys())
            conflicts.append(f"样本编号不同，A 有 {len(rows_a)} 条，B 有 {len(rows_b)} 条，仅 {common} 条重合")
        elif any(rows_a[k][:2] != rows_b[k][:2] for k in rows_a):
            conflicts.append("同一编号的分组或真实标签不同")
    state = "incompatible" if conflicts else "insufficient" if missing else "comparable"
    assessment = dict(status=state, left=left, right=right, mismatches=conflicts, missing=missing)
    x, y = a.to_dict(), b.to_dict()
    return {
        "left": x, "right": y, "same_hypothesis": a.hypothesis_id == b.hypothesis_id,
        "differences": {k: {"left": x.get(k), "right": y.get(k)}
                        for k in COMPARISON_FIELDS if x.get(k) != y.get(k)},
        "assessment": assessment,
    }
