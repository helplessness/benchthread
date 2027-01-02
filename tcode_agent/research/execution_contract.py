"""A single, bounded, local workflow. Its input is data, never a command or tool name."""

from __future__ import annotations

from fractions import Fraction
from statistics import median
from typing import Literal

from pydantic import Field

from ..workflow.models import WorkflowStageTemplate, WorkflowTemplate
from .decision import _comparison
from .decision_models import Count, Key, Rule, Write
from .decision_store import Conflict, digest

TEMPLATE = "research.local-evidence-check"
STAGE = "check"
REPORT = "review.json"
COST = dict(runs=1, requests=0, tokens=0, tool_calls=0, cost_micros=0, remote_jobs=0)
MAX_READINGS = 4000


class ExecutionChoice(Write):
    action: Literal["approve", "defer", "reject", "reopen", "withdraw", "handoff", "reconcile"]
    offer_id: Key
    binding: Key


class ExecutionPreference(Write):
    mode: Literal["ask", "suggest", "limited"]
    offer_id: str = Field(default="", max_length=200)
    offer_revision: Count | None = None
    binding: str = Field(default="", max_length=100)
    count: int = Field(default=1, ge=1, le=5, strict=True)
    hours: Literal[1, 8, 24] = 1
    confirm_scope: bool = Field(default=False, strict=True)


class PrepareExecution(Write):
    decision_id: Key
    generation: Count


class PrepareQuestion(Write):
    kind: Literal["question_check"]
    question_id: Key
    follow_revision: Count
    selection: str = Field(default="", max_length=100)


class QuestionChoice(Write):
    kind: Literal["question_check"]
    action: Literal["approve", "defer", "reject", "reopen", "withdraw", "reconcile"]
    offer_id: Key
    binding: Key
    confirm_once: bool = Field(default=False, strict=True)
    analysis_digest: Key | None = None


def template():
    return WorkflowTemplate(
        template_key=TEMPLATE,
        display_name="本地证据复核",
        domain="research",
        description="按已确认的测量计划复核独立批次或核对采样时段。仅处理选定读数。",
        input_contract={"required": ["method", "rule", "measurements"]},
        output_contract={"required": ["summary", "results"]},
        stages=[
            WorkflowStageTemplate(
                stage_id=STAGE,
                label="按计划复核",
                owner="research",
                call_type="local",
                expected_artifacts=[REPORT],
                allowed_tools=[],
            )
        ],
        metadata={"version": "1", "limits": dict(COST, readings=MAX_READINGS)},
    )


def operation(plan, body, selected):
    """No implicit fallback to another branch or a generic workflow template."""
    if (body.get("review") or {}).get("action", "accept") != "accept":
        raise Conflict("已标记为不采纳或待修改。请核对下一步判断")
    if body["quality"] != "usable" or body["blockers"]:
        raise Conflict(body["summary"])
    if (
        body["action"] == "CONCLUDE"
        and "independent_verified" in body["reason_codes"]
        and plan["met"] in {"VERIFY", "REPLICATE", "CONTINUE"}
    ):
        method, target = "independent", plan["hypothesis"]
        title = "复核独立批次"
        step = "逐批重算计划判据，检查去掉单个读数后结果是否改变，保存一份复核报告"
    elif body["action"] == "BRANCH" and plan["alternative"]:
        method, target = "sampling", plan["alternative"]
        title = "核对采样时段"
        step = "按采样时段汇总读数和差异，不替代对照实验，保存一份分布报告"
    else:
        raise Conflict("当前步骤仅提供建议。需按计划选择独立读数或采样时段")
    required = {"observation", "independent" if method == "independent" else "sampling_times"}
    by_role = {m["role"]: m for m in selected}
    if (
        len(by_role) != len(selected)
        or not required <= by_role.keys()
        or set(by_role) - required - {"baseline"}
    ):
        raise Conflict("请只选本次要使用的批次、对应的基线和一份复核材料")
    readings = {}
    for role, material in by_role.items():
        batch = material.get("batch") or {}
        if batch.get("kind") != "measurement" or not batch.get("values") or material["stale"]:
            raise Conflict("请使用可核对的实测记录")
        readings[role] = {
            k: batch[k]
            for k in (
                "kind",
                "metric",
                "values",
                "unit",
                "method",
                "conditions",
                "threshold",
                "direction",
                "min_repeats",
            )
            if k in batch
        }
    if sum(len(batch["values"]) for batch in readings.values()) > MAX_READINGS:
        raise Conflict("超出本地模板支持的读数上限，请分批核对")
    if method == "sampling":
        t = readings["sampling_times"]
        if (
            t["unit"] not in ("h", "小时", "时", "min", "分钟")
            or len(t["values"]) != len(readings["observation"]["values"])
            or any(v < 0 or v >= (1440 if t["unit"] in ("min", "分钟") else 24) for v in t["values"])
            or len(set(t["values"])) < 2
        ):
            raise Conflict("请按读数顺序选择当天的采样时刻，使用小时或分钟，至少包含两个不同时间")
    else:
        other = by_role["independent"]
        if not other.get("independent") or any(
            other["origin"] == item["origin"]
            or other["origin"] in item.get("goal_origins", ())
            or (role == "observation" and item["origin"] in other.get("goal_origins", ()))
            for role, item in by_role.items()
            if role != "independent"
        ):
            raise Conflict("同源或未经核对的材料不能用于独立复核")
    return dict(
        title=title,
        step=step,
        target=target,
        method=method,
        payload=dict(method=method, measurements=readings, rule=plan["observation"]),
    )


def calculate(payload):
    """Pure, bounded calculation. Replaying the original local receipt has no external effects."""
    data, method = payload["measurements"], payload["method"]
    baseline = data.get("baseline", {})
    rule = Rule.model_validate(payload["rule"])
    results = {}
    if method == "sampling":
        grouped = {}
        factor = 1 if data["sampling_times"]["unit"] in ("min", "分钟") else 60
        for t, v in zip(data["sampling_times"]["values"], data["observation"]["values"], strict=True):
            hour = int(t * factor // 60)
            grouped.setdefault(hour, []).append(Fraction(str(v)))
        rows = [
            dict(hour=k, count=len(v), mean=float(sum(v) / len(v)), median=float(median(v)))
            for k, v in sorted(grouped.items())
        ]
        results.update(by_hour=rows, times=len(grouped), readings=sum(row["count"] for row in rows))
        summary = f"读数分布在 {len(rows)} 个小时段，样本数 {sum(r['count'] for r in rows)}。仅描述分布，尚不能确认时段效应。"
    elif method == "independent":
        for role in ("observation", "independent"):
            sample = data[role]
            quality, comparison, _, _ = _comparison(rule, sample, baseline)
            if quality != "usable" or not comparison["meets_threshold"]:
                raise Conflict("本次结果与计划记录不一致，请核对")
            values = [Fraction(str(v)) for v in sample["values"]]
            n, total = len(values), sum(values)
            base = baseline.get("values", [])
            offset = (
                sum(Fraction(str(v)) for v in base) / len(base) if rule.statistic == "delta" else Fraction(0)
            )
            threshold = Fraction(str(rule.threshold))
            reduced = [(total - v) / (n - 1) - offset for v in values] if n > 1 else []
            changed = sum(v > threshold if rule.direction == "le" else v < threshold for v in reduced)
            results[role] = dict(
                comparison,
                median=float(median(values)),
                minimum_value=float(min(values)),
                maximum_value=float(max(values)),
                sensitivity_changes=changed if reduced else None,
                sensitivity_below_minimum=n - 1 < comparison["minimum"],
            )
        summary = (
            f"原批次均值 {results['observation']['mean']:g}，独立批次均值 "
            f"{results['independent']['mean']:g} {rule.unit}。两批均达到计划判据。"
            "去掉单个读数只用于敏感性检查，不增加独立样本数。"
        )
    else:
        raise Conflict("模板与已核对的步骤不同")
    return dict(method=method, summary=summary, results=results, input_digest=digest(payload), version=1)
