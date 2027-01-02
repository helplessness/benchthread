"""Versioned study designs, joint predictions and read-only science review."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Literal

from pydantic import Field, FiniteFloat, model_validator

from .decision_materials import materials
from .decision_models import Contract, Key, Write
from .decision_schema import SCOPE_WHERE
from .decision_store import Conflict, DecisionStore, digest, insert, prior, receipt, require_version, uid
from .models import canonical_json, utc_now_iso
from .notifications import record_change
from .sample_statistics import VERSION, Dataset, Design, analyze, measurement_identity, read_table
from .versions import check_input_versions, table_archive, save_table

TASKS = {
    "diagnose": (
        "问题诊断",
        "现象、候选原因、区分观测、已排除项",
        "先核对成本最低的区分项",
        "没有新检查能区分剩余解释时停止",
    ),
    "verify": (
        "假说验证",
        "预测、反证、对照、适用范围",
        "先补齐对照，再检查独立来源",
        "限定结论，不外推到未测试条件",
    ),
    "explore": ("探索性研究", "对象、异常、资料、筛选规则", "在新样本上另行登记预测", "相同数据只能形成线索"),
    "optimize": (
        "参数优化",
        "目标、方向、基线、预算、最小改进",
        "在相同资源下比较增益",
        "边际收益不足、无可行方案或达到上限即停止",
    ),
    "predict": (
        "预测建模",
        "划分单元、时间、来源、指标、防泄漏、保留集",
        "先核对标签与处理版本，再查来源变化",
        "最终保留集仅使用一次",
    ),
    "replicate": (
        "实验复现",
        "原方案、环境、允许差异、误差范围、复现类型",
        "按版本和允许误差检查兼容性",
        "条件不兼容时只报告无法比较",
    ),
    "literature": (
        "文献综合",
        "检索范围、纳入条件、出处、原文、同源关系",
        "查看相反证据并核对原始数据",
        "未取得原文时保留未核实状态",
    ),
    "theory": (
        "理论分析",
        "前提、命题、推导、范围、反例",
        "逐项检查前提和潜在反例",
        "单个算例不能替代一般证明",
    ),
}
ISSUES = {
    "infrastructure": ("基础设施故障", "服务恢复且旧回执已核对"),
    "tool": ("工具失败", "核对输入与工具版本"),
    "quality": ("数据质量问题", "取得同口径的有效读数"),
    "design": ("设计不完整", "补齐必要对照或独立样本"),
    "uncertain": ("结果不确定", "取得能区分解释的新证据"),
    "negative": ("有效负结果", "改用不同条件或重新登记设计"),
    "counter": ("反证", "修订假说并重新审核"),
}
_PLACEHOLDER = re.compile(r"请在批准前补充|待补充|待填写|^[-.？?]+$|\b(?:todo|tbd|placeholder)\b", re.I)
Task = Literal["diagnose", "verify", "explore", "optimize", "predict", "replicate", "literature", "theory"]


class Prediction(Contract):
    hypothesis_id: Key
    revision: int = Field(ge=1, strict=True)
    expected: Literal["met", "missed", "uncertain"] = "met"
    premise: str = Field(default="", max_length=400)
    counterexample: str = Field(default="", max_length=400)


class Register(Write):
    plan_revision: int = Field(ge=1, strict=True)
    task: Task = "verify"
    design: Design = "description"
    groups: list[Key] = Field(default_factory=list, max_length=2)
    meaningful: FiniteFloat = Field(default=0, ge=0, le=1e100)
    unit_of_analysis: Literal["unknown", "object", "batch", "source", "pair"] = "unknown"
    timing: Literal["unknown", "unseen", "seen"] = "unknown"
    stratified: bool = Field(default=False, strict=True)
    comparisons: list[Key] = Field(default_factory=list, max_length=12)
    multiple: Literal["explore", "bonferroni"] = "explore"
    interim: Literal["final", "explore"] = "final"
    holdout: str = Field(default="", max_length=140)
    split: Literal["none", "time", "object", "source"] = "none"
    original_version: str = Field(default="", max_length=120)
    changes: str = Field(default="", max_length=300)
    predictions: list[Prediction] = Field(default_factory=list, max_length=10)
    seed: int = Field(default=1709, ge=0, le=2**31 - 1, strict=True)
    confirm: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def validate_design(self):
        if not self.confirm:
            raise ValueError("请先确认研究设计")
        if self.design in ("paired", "groups"):
            if len(set(self.groups)) != 2:
                raise ValueError("请核对基线组和比较组")
        elif self.groups:
            raise ValueError("单组分析不能选择多个组别")
        if self.design != "description" and self.unit_of_analysis == "unknown":
            raise ValueError("请选择独立单元，或改用描述统计")
        if self.unit_of_analysis == "pair" and self.design != "paired":
            raise ValueError("配对单元只可用于配对设计")
        if self.task == "predict" and (not self.holdout or self.split == "none"):
            raise ValueError("请先选择划分方式和保留集")
        if self.task == "replicate" and not self.original_version:
            raise ValueError("请指定复现所用的原始版本")
        if len({item.casefold() for item in self.comparisons}) != len(self.comparisons):
            raise ValueError("比较项有重复，请核对后再登记")
        if len({p.hypothesis_id for p in self.predictions}) != len(self.predictions):
            raise ValueError("同一步骤中请为每项假说选择一个预测")
        return self


class ReviewNote(Write):
    subject: Key
    kind: Literal["infrastructure", "tool", "quality", "design", "uncertain", "negative", "counter"]
    retry: str = Field(default="", max_length=300)


def _plan(db, s, revision):
    row = s.policy(db)
    require_version(row["plan_revision"], revision)
    item = s.one(
        db,
        "research_plans",
        "plan_revision=? AND generation=? AND continuation_id=?",
        revision,
        row["generation"],
        row["continuation_id"],
    )
    return row, json.loads(item["body"])


def _latest(db, s, exp_id):
    return s.one(
        db, "research_protocols", "experiment_id=? ORDER BY revision DESC LIMIT 1", exp_id, required=False
    )


def _active(db, s):
    from .decision_service import DecisionService

    DecisionService(**s.owner, research_id=s.research_id).require()
    s.one(db, "research_projects", "status='active'", columns="research_id")


def _visible_experiments(s):
    # Session storage uses separate locks. Never call into it under a project write lock.
    from ..session.manager import SessionManager

    sessions = SessionManager.get_all_sync(
        tenant_id=s.tenant_id, user_id=s.user_id, workspace_id=s.workspace_id
    )
    result = set()
    for session in sessions.values():
        metadata = session.metadata or {}
        if metadata.get("research_id") != s.research_id:
            continue
        goal = metadata.get("goal_mode") or {}
        if goal.get("batches") or goal.get("job_receipts") or goal.get("job_ids"):
            result.add((goal.get("experiment") or {}).get("experiment_id"))
    return result


def _prior_data(db, s, exp, plan, visible):
    sources = [
        r[0]
        for r in db.execute(
            f"SELECT input_id FROM research_decision_inputs WHERE {SCOPE_WHERE} "
            "AND experiment_id=? ORDER BY sequence",
            (*s.scope, exp["experiment_id"]),
        )
    ]
    visible_goal = exp["experiment_id"] in visible
    inputs = [
        r[0]
        for r in db.execute(
            f"SELECT dataset_id FROM research_observations WHERE {SCOPE_WHERE} "
            "AND protocol_id IN (SELECT protocol_id FROM research_protocols WHERE experiment_id=?)",
            (*s.scope, exp["experiment_id"]),
        )
    ]
    return dict(
        inputs=sources,
        datasets=inputs,
        workflow=exp["workflow_run_id"],
        visible=bool(
            visible_goal
            or not plan["prospective"]
            or exp["frozen_at"]
            or exp["status"] != "planned"
            or json.loads(exp["goal_records_json"])
            or exp["result_summary"]
            or exp["workflow_run_id"]
            or json.loads(exp["output_artifacts_json"])
            or sources
            or inputs
        ),
    )


def register(s: DecisionStore, cmd: Register):
    from .execution import pending_op, revoke
    from .decision_service import _hypothesis

    request = cmd.model_dump()
    visible = _visible_experiments(s)
    with s.transaction(write=True) as db:
        _active(db, s)
        replay = prior(db, s.scope, cmd.operation_id, "protocol", request)
        if replay:
            return replay
        policy, plan = _plan(db, s, cmd.plan_revision)
        if pending_op(db, s):
            raise Conflict("请先核对正在执行的记录")
        exp = s.one(db, "research_experiments", "experiment_id=?", plan["experiment_id"])
        old = _latest(db, s, exp["experiment_id"])
        revision = old["revision"] if old else 0
        require_version(revision, cmd.expected_revision)
        if old and not cmd.changes:
            raise ValueError("请选择本次修订原因")
        before = _prior_data(db, s, exp, plan, visible)
        if cmd.timing == "seen" or before["visible"]:
            timing = "retrospective"
        elif cmd.timing == "unknown":
            timing = "unknown"
        else:
            timing = "prospective"
        primary = plan["hypothesis"]
        chosen = list(cmd.predictions)
        if not any(p.hypothesis_id == primary["id"] for p in chosen):
            chosen.insert(0, Prediction(hypothesis_id=primary["id"], revision=primary["revision"]))
        rule = plan["observation"]
        predictions = []
        for i, selection in enumerate(chosen, 1):
            h = _hypothesis(s, db, selection.hypothesis_id, selection.revision)
            if selection.hypothesis_id == primary["id"] and selection.revision != plan["hypothesis_revision"]:
                raise Conflict("主假说版本与计划不同")
            if cmd.task != "explore" and any(
                _PLACEHOLDER.search(str(v))
                for v in (
                    h["statement"],
                    h["test_plan"],
                    h["falsification_condition"],
                    selection.premise,
                    selection.counterexample,
                    plan["purpose"],
                    rule["conditions"],
                    rule["method"],
                )
            ):
                raise Conflict("假说或方案仍含占位内容，请先完成修订和批准，或选择探索性研究")
            expected = selection.expected
            opposite = {"met": "未达到计划判据", "missed": "达到计划判据", "uncertain": "需单独核对"}[expected]
            predictions.append(
                dict(
                    prediction_id=f"P{i}",
                    hypothesis=h["id"],
                    revision=h["revision"],
                    statement=h["statement"],
                    premise=selection.premise or rule["conditions"],
                    expected=expected,
                    counterexample=selection.counterexample or h["falsification_condition"] or opposite,
                    evidence=rule["metric"],
                )
            )
        if cmd.holdout and s.one(
            db,
            "research_protocols",
            "json_extract(body,'$.holdout')=? AND "
            "protocol_id IN (SELECT protocol_id FROM research_observations)",
            cmd.holdout,
            required=False,
        ):
            raise Conflict("该保留集已经查看，请改用未参与调整的独立保留集")
        values = cmd.model_dump(
            exclude={"confirm", "expected_revision", "operation_id", "predictions", "timing"}
        )
        # The plan owns the primary metric. Use the same identity rule here
        # as in Register so a differently cased label cannot inflate the correction.
        primary_metric = rule["metric"]
        values["comparisons"] = [primary_metric] + [
            item for item in cmd.comparisons if item.casefold() != primary_metric.casefold()
        ]
        values.update(
            predictions=predictions,
            rule=rule,
            plan_digest=plan["digest"],
            purpose=plan["purpose"],
            source=before,
            variables={
                "metric": rule["metric"],
                "controlled": rule["conditions"],
                "baseline": rule["baseline_required"],
            },
            missing="report_no_imputation",
            outliers="retain",
            exclusions="none",
            timepoint="one_locked_read",
            environment="local-python",
            version=VERSION,
            limits={k: policy[k] for k in plan["limits"]},
            stop=TASKS[cmd.task][3],
            next_check=TASKS[cmd.task][2],
            requires_user_consent=True,
            confirmed_by=s.user_id,
            seen_by_user=cmd.timing,
            prior=old["protocol_id"] if old else "",
            decision_id=policy["current_decision_id"],
        )
        old_values = json.loads(old["body"]) if old else {}
        values["changed"] = sorted(k for k, v in values.items() if old and v != old_values.get(k))
        key, now = uid("protocol"), utc_now_iso()
        row = dict(
            protocol_id=key,
            revision=revision + 1,
            plan_revision=cmd.plan_revision,
            generation=policy["generation"],
            experiment_id=exp["experiment_id"],
            timing=timing,
            locked_at=now,
            digest=digest(values),
        )
        insert(db, "research_protocols", s.scope, **row, body=canonical_json(values))
        from .provenance import edge

        if values["decision_id"]:
            source = s.decision(db, values["decision_id"])
            edge(
                db,
                s,
                ("decision", source["decision_id"], source["revision"]),
                ("protocol", key, revision + 1),
                "context",
                "登记前判断",
            )
        revoke(db, s, "研究设计已变化", reset=True)
        result = dict(**row, body=values)
        receipt(db, s.scope, cmd.operation_id, "protocol", request, result)
        record_change(
            db, s, subject_id=key, subject_type="protocol", event_id=cmd.operation_id, kind="protocol_locked"
        )
        return result


def _load_protocol(db, s, key, *, live=True):
    spec = s.one(db, "research_protocols", "protocol_id=?", key)
    config = json.loads(spec["body"])
    if spec["digest"] != digest(config):
        raise Conflict("登记版本无法核对")
    if live:
        current = _latest(db, s, spec["experiment_id"])
        require_version(current["revision"], spec["revision"])
        policy, plan = _plan(db, s, spec["plan_revision"])
        if policy["generation"] != spec["generation"] or plan["digest"] != config["plan_digest"]:
            raise Conflict("研究计划已变化，请重新登记")
        for p in config["predictions"]:
            h = s.one(db, "research_hypotheses", "hypothesis_id=?", p["hypothesis"])
            if h["revision"] != p["revision"] or h["status"] not in ("approved", "testing"):
                raise Conflict("已锁定的预测涉及变化或撤回的假说，请重新核对")
    return spec, config


def _dataset(db, s, cmd, config):
    warnings, rows = [], []
    basis = dict(
        input_ids=cmd.input_ids,
        source=cmd.source,
        source_version=cmd.source_version,
        origin=cmd.kind,
        method=cmd.method,
        conditions=cmd.conditions,
        unit=cmd.unit,
        columns=cmd.columns,
        supersedes_id=cmd.supersedes_id,
    )
    batches = []
    raw = None
    if cmd.input_ids:
        items = materials(db, s)
        if len(set(cmd.input_ids)) != len(cmd.input_ids):
            raise ValueError("同一份材料不能重复计入")
        seen = set()
        for key in cmd.input_ids:
            item = items.get(key)
            if not item or item["stale"] or not item.get("batch") or item["origin"] in seen:
                raise Conflict("批次同源、不可用或已更正")
            seen.add(item["origin"])
            b = item["batch"]
            batches.append(b)
            if b.get("kind") != cmd.kind:
                raise Conflict("原材料类型与来源声明不同")
            if b.get("metric") != config["rule"]["metric"]:
                warnings.append("metric_mismatch")
            for k in ("unit", "method", "conditions"):
                if b.get(k) != basis[k]:
                    warnings.append(k + "_mismatch")
            rows.extend(dict(value=v, batch=key, group=item["role"]) for v in b["values"])
        basis["origins"] = sorted(seen)
        basis["review_digests"] = {key: items[key].get("review_digest", "") for key in cmd.input_ids}
    elif cmd.supersedes_id:
        old = s.one(
            db, "research_observations", "dataset_id=? AND protocol_id=?", cmd.supersedes_id, cmd.protocol_id
        )
        if s.one(
            db,
            "research_observations",
            "json_extract(body,'$.supersedes_id')=?",
            cmd.supersedes_id,
            required=False,
        ):
            raise Conflict("原数据已有更正，请在最新版本修改")
        saved = json.loads(old["body"])
        if saved["input_ids"]:
            raise Conflict("来自已有批次，请在材料区更正原批次后重新分析")
        rows = list(saved.pop("rows"))
        if not 0 <= cmd.edit_row < len(rows):
            raise ValueError("请核对要更正的行号")
        if rows[cmd.edit_row] == cmd.correction.model_dump():
            raise Conflict("原记录没有变化")
        rows[cmd.edit_row] = cmd.correction.model_dump()
        basis = dict(saved, supersedes_id=cmd.supersedes_id, edit_row=cmd.edit_row)
    elif cmd.csv_base64:
        raw, rows = read_table(cmd)
        basis["filename"] = cmd.filename
    else:
        rows = [r.model_dump() for r in cmd.rows]
    for k in ("unit", "method", "conditions"):
        if basis[k] != config["rule"][k]:
            warnings.append(k + "_mismatch")
    if basis["origin"] != "measurement":
        warnings.append("kind_mismatch")
    if config["task"] in {"explore", "literature", "theory"}:
        warnings.append("exploratory_only")
    if (config["rule"]["statistic"] == "delta") != (config["design"] in {"groups", "paired"}):
        warnings.append("statistic_mismatch")
    if config["rule"]["baseline_required"] and config["design"] == "single":
        warnings.append("baseline_missing")
    if config["task"] == "predict":
        if config["holdout"] != basis["source"] or not all(r.get("unit_id") for r in rows):
            warnings.append("holdout_unverified")
    return dict(basis, rows=rows), warnings, raw, batches


def _count(db, s, protocol_id):
    return db.execute(
        f"SELECT count(*) FROM research_observations WHERE {SCOPE_WHERE} AND protocol_id=?",
        (*s.scope, protocol_id),
    ).fetchone()[0]


def _effects(result, config, dataset_id):
    values = {v.get("interval_outcome", "uncertain") for v in result["strata"]}
    known = result["evidence"] == "registered_estimate" and values in ({"met"}, {"missed"})
    effects = []
    for p in config["predictions"]:
        relation = "inconclusive"
        if known and p["expected"] != "uncertain" and p["premise"] == config["rule"]["conditions"]:
            relation = "consistent" if p["expected"] in values else "inconsistent"
        effects.append(
            dict(
                hypothesis=p["hypothesis"],
                revision=p["revision"],
                prediction_id=p["prediction_id"],
                dataset_id=dataset_id,
                relation=relation,
            )
        )
    return effects


def _already_analyzed(db, s, fingerprint, rows_identity, raw_digest):
    return s.one(
        db,
        "research_observations",
        "(digest=? OR json_extract(result,'$.measurement_identity')=? OR json_extract(result,'$.input_digest')=?)",
        fingerprint,
        rows_identity,
        raw_digest,
        required=False,
        columns="dataset_id",
    )


def save(s, cmd: Dataset):
    request = cmd.model_dump()
    with s.transaction(review=True) as db:
        _active(db, s)
        duplicate = prior(db, s.scope, cmd.operation_id, "dataset", request)
        if duplicate:
            return duplicate
        spec, config = _load_protocol(db, s, cmd.protocol_id)
        source, warnings, raw, batches = _dataset(db, s, cmd, config)
        count = _count(db, s, cmd.protocol_id)
        timing = spec["timing"]
        if count or cmd.supersedes_id or cmd.input_ids:
            # Old one-column readings have no proof of first visibility or sample independence.
            timing = "retrospective"
        if config["task"] == "predict" and count and not cmd.supersedes_id:
            raise Conflict("保留集已打开，不可重复用作最终检验")
    check_input_versions([b for b in batches if b.get("relative_path")], s.workdir)
    # A correction may restore a value from an older version.
    rows_identity = measurement_identity(source["rows"])
    fingerprint = digest(
        [
            rows_identity,
            source["origin"],
            source["unit"],
            source["conditions"],
            source["method"],
            source["supersedes_id"],
        ]
    )
    if timing == "prospective":
        with s.transaction(review=True) as db:
            reused = _already_analyzed(db, s, fingerprint, rows_identity, digest(source["rows"]))
            if reused:
                timing = "retrospective"
                warnings.append("reused_data")
    result = analyze(source["rows"], config, timing=timing, incompatibility=warnings)
    if raw is not None:
        source["relative_path"] = save_table(s.workdir, spec["protocol_id"], cmd.filename, raw)
        source["sha256"] = Path(source["relative_path"]).stem
    with s.transaction(write=True) as db:
        _active(db, s)
        duplicate = prior(db, s.scope, cmd.operation_id, "dataset", request)
        if duplicate:
            return duplicate
        _load_protocol(db, s, cmd.protocol_id)
        if cmd.input_ids:
            check_input_versions([b for b in batches if b.get("relative_path")], s.workdir)
            fresh = _dataset(db, s, cmd, config)[0]
            if fresh != source:
                raise Conflict("原批次已变化，请重新检查")
        existing = s.one(
            db,
            "research_observations",
            "protocol_id=? AND digest=?",
            cmd.protocol_id,
            fingerprint,
            required=False,
        )
        if existing:
            saved = dict(
                dataset_id=existing["dataset_id"], result=json.loads(existing["result"]), duplicate=True
            )
            receipt(db, s.scope, cmd.operation_id, "dataset", request, saved)
            return saved
        require_version(count, cmd.expected_revision)
        require_version(_count(db, s, cmd.protocol_id), count)
        if timing == "prospective" and _already_analyzed(
            db, s, fingerprint, rows_identity, result["input_digest"]
        ):
            raise Conflict("这批记录已经用于另一份复核，请刷新后按事后分析查看")
        if (
            config["task"] == "predict"
            and not cmd.supersedes_id
            and s.one(
                db,
                "research_protocols",
                "json_extract(body,'$.holdout')=? AND "
                "protocol_id IN (SELECT protocol_id FROM research_observations)",
                config["holdout"],
                required=False,
            )
        ):
            raise Conflict("该保留集已打开，请重新选择")
        key = uid("data")
        result["effects"] = _effects(result, config, key)
        result["status"] = "recorded"
        now = utc_now_iso()
        insert(
            db,
            "research_observations",
            s.scope,
            dataset_id=key,
            protocol_id=cmd.protocol_id,
            source=source["source"],
            digest=fingerprint,
            body=canonical_json(source),
            result=canonical_json(result),
            created_at=now,
        )
        from .provenance import edge, index_inputs

        node = ("dataset", key, count + 1)
        index_inputs(db, s, cmd.input_ids, node, "统计复核")
        edge(db, s, ("protocol", cmd.protocol_id, spec["revision"]), node, "design", "按登记设计分析")
        saved = dict(dataset_id=key, result=result, duplicate=False)
        receipt(db, s.scope, cmd.operation_id, "dataset", request, saved)
        record_change(
            db,
            s,
            subject_id=key,
            subject_type="research_dataset",
            event_id=cmd.operation_id,
            kind="observation_corrected" if cmd.supersedes_id else "statistics_saved",
            refs=cmd.input_ids,
        )
        return saved


def _table_bytes(s, protocol_id, source):
    import hashlib
    from ..server.managed_files import opened
    from fastapi import HTTPException

    key = source.get("sha256", "")
    if not re.fullmatch("[0-9a-f]{64}", key):
        raise LookupError("此记录没有原始表格")
    try:
        with opened(Path(s.workdir).resolve(), table_archive(s.workdir, protocol_id) / key) as stream:
            data = stream.read(1024 * 1024 + 1)
    except (HTTPException, OSError) as exc:
        raise LookupError("归档原件缺失或不可访问") from exc
    if len(data) > 1024 * 1024 or hashlib.sha256(data).hexdigest() != key:
        raise Conflict("归档原件内容不符")
    return data


def stale_observation(s, protocol_id, source, inputs, *, verify_files=True):
    """Apply the same revision and origin tests to results, negative notes and exports."""
    if any(k not in inputs or inputs[k]["stale"] for k in source["input_ids"]):
        return True
    if any(
        k not in inputs or v != inputs[k].get("review_digest", "")
        for k, v in source.get("review_digests", {}).items()
    ):
        return True
    if verify_files:
        try:
            if source.get("sha256") or source.get("relative_path"):
                _table_bytes(s, protocol_id, source)
            check_input_versions(
                [
                    inputs[k]["batch"]
                    for k in source["input_ids"]
                    if (inputs[k].get("batch") or {}).get("relative_path")
                ],
                s.workdir,
            )
        except (ValueError, LookupError, OSError):
            return True
    return False


def original(s, key):
    with s.transaction(review=True) as db:
        record = s.one(db, "research_observations", "dataset_id=?", key)
        source = json.loads(record["body"])
    data = _table_bytes(s, record["protocol_id"], source)
    return data, "observations.tsv" if source["filename"].lower().endswith(".tsv") else "observations.csv"


def review(s, cmd: ReviewNote):
    req = cmd.model_dump()
    with s.transaction(write=True) as db:
        _active(db, s)
        old = prior(db, s.scope, cmd.operation_id, "failure_note", req)
        if old:
            return old
        record = s.one(db, "research_observations", "dataset_id=?", cmd.subject, required=False)
        if record:
            proto, cfg = _load_protocol(db, s, record["protocol_id"], live=False)
            result = json.loads(record["result"])
            require_version(proto["revision"], cmd.expected_revision)
            if cmd.kind in {"counter", "negative"} and s.one(
                db,
                "research_observations",
                "json_extract(body,'$.supersedes_id')=?",
                cmd.subject,
                required=False,
            ):
                raise Conflict("原数据已经更正，请核对最新版本")
            if cmd.kind in {"counter", "negative"} and stale_observation(
                s, record["protocol_id"], json.loads(record["body"]), materials(db, s)
            ):
                raise Conflict("原件或来源已变化，请先核对后再记录反证")
            if cmd.kind in {"counter", "negative"} and not any(
                item["relation"] == "inconsistent" for item in result["effects"]
            ):
                raise Conflict("现有资料不足以记录反证，请选择设计或数据问题")
            scope = digest([cfg["rule"], cfg["design"], cfg["predictions"]])
            condition = cfg["rule"]["conditions"]
        else:
            exp = s.one(db, "research_experiments", "experiment_id=?", cmd.subject)
            require_version(exp["hypothesis_revision"], cmd.expected_revision)
            if cmd.kind in {"negative", "counter"}:
                raise Conflict("实验状态不能单独用作反证")
            scope = digest([exp["hypothesis_id"], exp["hypothesis_revision"]])
            condition = exp["title"]
        title, retry = ISSUES[cmd.kind]
        summary = dict(title=title, retry=cmd.retry or retry, scope=scope, condition=condition)
        item = s.one(db, "research_review_notes", "kind=? AND subject=?", cmd.kind, cmd.subject, required=False)
        if item:
            if json.loads(item["body"]) != summary:
                raise Conflict("该项经验已记录")
            saved = dict(note_id=item["note_id"])
            receipt(db, s.scope, cmd.operation_id, "failure_note", req, saved)
            return saved
        key = uid("note")
        insert(
            db,
            "research_review_notes",
            s.scope,
            note_id=key,
            kind=cmd.kind,
            subject=cmd.subject,
            body=canonical_json(summary),
            created_at=utc_now_iso(),
        )
        saved = dict(note_id=key)
        receipt(db, s.scope, cmd.operation_id, "failure_note", req, saved)
        record_change(
            db,
            s,
            subject_id=key,
            subject_type="research_method",
            event_id=cmd.operation_id,
            kind="failure_recorded",
            refs=[cmd.subject],
        )
        return saved


def detail(s, experiment_id, *, dataset_id="", offset=0, kind=""):
    with s.transaction(review=True) as db:
        exp = s.one(db, "research_experiments", "experiment_id=?", experiment_id)
        protocols = [
            dict(dict(row), body=json.loads(row["body"]))
            for row in db.execute(
                f"SELECT protocol_id,revision,plan_revision,locked_at,timing,body,digest FROM research_protocols WHERE {SCOPE_WHERE} "
                "AND experiment_id=? ORDER BY revision DESC",
                (*s.scope, experiment_id),
            )
        ]
        ids = {row["protocol_id"] for row in protocols}
        inputs = materials(db, s)
        sets, replaced, stale = [], set(), {k for k, v in inputs.items() if v["stale"]}
        notes = []
        related = {experiment_id}
        if ids:
            for r in db.execute(
                f"SELECT * FROM research_observations WHERE {SCOPE_WHERE} AND protocol_id IN "
                "(SELECT protocol_id FROM research_protocols WHERE experiment_id=?) ORDER BY sequence DESC",
                (*s.scope, experiment_id),
            ):
                source, result = json.loads(r["body"]), json.loads(r["result"])
                replaced.add(source["supersedes_id"])
                if stale_observation(s, r["protocol_id"], source, inputs):
                    stale.add(r["dataset_id"])
                item = {k: r[k] for k in ("dataset_id", "protocol_id", "digest", "source", "created_at")}
                rows = source.pop("rows")
                source.pop("relative_path", None)
                item.update(result=result, metadata=source, n=len(rows))
                if dataset_id == item["dataset_id"]:
                    item.update(rows=rows[offset : offset + 20], offset=offset)
                sets.append(item)
                related.add(r["dataset_id"])
        for item in sets:
            item["stale"] = item["dataset_id"] in stale | replaced
        for r in db.execute(
            f"SELECT * FROM research_review_notes WHERE {SCOPE_WHERE} AND (?='' OR kind=?) "
            "ORDER BY sequence DESC",
            (*s.scope, kind, kind),
        ):
            if r["kind"] in ISSUES:
                body = json.loads(r["body"])
                same = body["scope"] == digest([exp["hypothesis_id"], exp["hypothesis_revision"]])
                if protocols:
                    cfg = protocols[0]["body"]
                    same |= body["scope"] == digest([cfg["rule"], cfg["design"], cfg["predictions"]])
                if (r["subject"] in related or same) and r["subject"] not in stale | replaced:
                    notes.append(
                        dict(**body, note_id=r["note_id"], kind=r["kind"], subject=r["subject"], matches=same)
                    )
        return dict(
            protocols=protocols,
            datasets=sets,
            notes=notes,
            tasks=TASKS,
            failures={k: v[0] for k, v in ISSUES.items()},
            version=VERSION,
        )
