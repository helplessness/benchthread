"""Explicit research observations. A successful job is never a measurement by itself."""
from __future__ import annotations

import base64
import csv
import hashlib
import io
import math
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, field_validator


INLINE_READINGS = 20


class BatchInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    request_id: str = Field(pattern=r"^[A-Za-z0-9_-]{8,100}$")
    label: str = Field(min_length=1, max_length=100)
    kind: Literal["measurement", "prediction", "literature"]
    metric: str = Field(min_length=1, max_length=80)
    unit: str = Field(min_length=1, max_length=40)
    conditions: str = Field(min_length=1, max_length=400)
    method: str = Field(default="", max_length=160)
    reference: str = Field(default="", max_length=400)
    job_id: str = Field(default="", max_length=180)
    values: list[FiniteFloat] = Field(default_factory=list, max_length=1000)
    min_repeats: int = Field(default=1, ge=1, le=1000, strict=True)
    baseline_id: str = Field(default="", max_length=150)
    supersedes_id: str = Field(default="", max_length=150)
    correction_reason: str = Field(default="", max_length=400)
    threshold: FiniteFloat | None = None
    direction: Literal["le", "ge"] = "le"
    filename: str = Field(default="", max_length=180)
    csv_base64: str = Field(default="", max_length=1_400_000)
    column: str = Field(default="", max_length=100)

    @field_validator("values", "threshold", mode="before")
    @classmethod
    def numbers_only(cls, value):
        if value is not None and any(type(item) not in (int, float) for item in (value if isinstance(value, list) else [value])):
            raise ValueError("请输入有限数值")
        return value


def _csv_values(data: BatchInput) -> tuple[bytes, list[float]]:
    if not data.filename or any(c in data.filename for c in "/\\\r\n\x00") or not data.filename.lower().endswith((".csv", ".tsv")):
        raise ValueError("请提供 CSV 或 TSV 文件名")
    if data.values or not data.column:
        raise ValueError("导入文件时请指定一个读数列，不要同时填写手动读数")
    try:
        raw = base64.b64decode(data.csv_base64, validate=True)
        if len(raw) > 1024 * 1024:
            raise ValueError("表格超过 1 MiB，请先选择需要比较的行或通过聊天附上完整文件")
        rows = csv.reader(io.StringIO(raw.decode("utf-8-sig"), newline=""),
                          delimiter="\t" if data.filename.lower().endswith(".tsv") else ",", strict=True)
        header = [x.strip() for x in next(rows, [])]
        if header.count(data.column) != 1:
            raise ValueError("请指定唯一的数值列名。表头含 " + "、".join(header[:8])[:200])
        i = header.index(data.column)
        values = []
        for row in rows:
            if not row:
                continue
            if len(row) != len(header) or not row[i].strip():
                raise ValueError(f"表格第 {rows.line_num} 行列数不符或缺少读数")
            try:
                value = float(row[i])
                if not math.isfinite(value):
                    raise ValueError
            except ValueError:
                raise ValueError(f"表格第 {rows.line_num} 行需要有限数值") from None
            values.append(value)
            if len(values) > 1000:
                raise ValueError("单次比较支持 1000 个读数，请拆分批次")
        return raw, values
    except (UnicodeDecodeError, csv.Error, base64.binascii.Error):
        raise ValueError("请检查文件编码及格式，支持 UTF-8 的 CSV 或 TSV") from None


def review_batches(batches):
    """Compute supersession and downstream review flags without altering any saved verdict."""
    replaced = {b["supersedes_id"]: b["label"] for b in batches if b.get("supersedes_id")}
    # Historical exports may appear in a different order from the original notebook.
    children = {}
    for b in batches:
        if b.get("baseline_id"):
            children.setdefault(b["baseline_id"], set()).add(b["id"])
    rows, affected = [], set(replaced)
    pending = list(affected)
    while pending:
        unseen = children.get(pending.pop(), set()) - affected
        affected.update(unseen)
        pending.extend(unseen)
    for batch in batches:
        row = dict(batch)
        if batch["id"] in replaced:
            row["review_note"] = "已由「" + replaced[batch["id"]] + "」更正"
        elif batch["id"] in affected:
            row["review_note"] = "原基线已更正，比较需复核"
        rows.append(row)
    return rows


def make_observation(data: BatchInput, previous: list[dict], *, received: set[str]) -> tuple[dict, bytes]:
    if data.job_id and (data.job_id not in received or data.kind != "prediction"):
        raise ValueError("只可把本目标已确认的 MCP 回执关联为计算来源，不能当作实测")
    if data.kind == "literature" and not data.reference:
        raise ValueError("请注明文献出处")
    if not data.csv_base64 and (data.filename or data.column):
        raise ValueError("缺少原始表格")
    if bool(data.supersedes_id) != bool(data.correction_reason):
        raise ValueError("请指定被更正的批次并注明原因")
    record_id = "batch-" + data.request_id
    # An idempotent retry must see the same history that preceded the original write.
    original = next((i for i, row in enumerate(previous) if row["id"] == record_id), len(previous))
    previous = review_batches(previous[:original])
    if data.supersedes_id:
        source = next((row for row in previous if row["id"] == data.supersedes_id), None)
        if not source or any(b.get("supersedes_id") == source["id"] for b in previous):
            raise ValueError("原批次不存在或已有更正，请查看最新记录")
        if source["kind"] != data.kind:
            raise ValueError("更正不能改变数据来源类别，请新建批次")
        # The correction would immediately invalidate any comparison made
        # against its own predecessor or a downstream result of that record.
        affected = {data.supersedes_id}
        for row in previous:
            if row.get("baseline_id") in affected:
                affected.add(row["id"])
        if data.baseline_id in affected:
            raise ValueError("所选基线依赖被更正的记录，请选择独立基线或单独保存")
    raw, values = _csv_values(data) if data.csv_base64 else (b"", data.values)
    if not values:
        raise ValueError("请提供至少一个读数")
    record = data.model_dump(exclude={"csv_base64", "request_id"})
    record.update(id=record_id, values=values)
    if not raw and len(values) > INLINE_READINGS:
        # Preserve all readings for native analysis without injecting a long
        # array into every prompt. The preview computes bytes but writes none.
        raw = ("value\n" + "".join(f"{v}\n" for v in values)).encode("ascii")
        record.update(filename="readings.csv", column="value", generated_table=True)
    if raw:
        record["sha256"] = hashlib.sha256(raw).hexdigest()
    # Decimal avoids a spurious threshold miss on e.g. the mean of 0.1 and 0.2.
    mean = sum(Decimal(str(item)) for item in values) / len(values)
    record["mean"] = float(mean)
    issues = []
    if data.kind != "measurement":
        issues.append("仅作参考，不计入实测判断")
    baseline = None
    if data.baseline_id:
        baseline = next((item for item in previous if item["id"] == data.baseline_id), None)
        if not baseline or baseline["id"] == record["id"]:
            raise ValueError("基线不存在，请重新选择")
        if baseline["kind"] != "measurement":
            issues.append("基线不是实测")
        if baseline.get("review_note"):
            issues.append("基线需复核，请重选")
        for field, label in (("metric", "指标"), ("unit", "单位"), ("conditions", "条件"), ("method", "方法")):
            if record[field] != baseline[field]:
                issues.append(label + "不同")
        if len(baseline["values"]) < max(data.min_repeats, baseline["min_repeats"]):
            issues.append("基线重复次数不足")
    if len(values) < max(data.min_repeats, baseline["min_repeats"] if baseline else 1):
        issues.append("本批重复次数不足")
    record["issues"] = issues
    if not issues:
        if baseline:
            other = sum(Decimal(str(item)) for item in baseline["values"]) / len(baseline["values"])
            delta = float(mean - other)
            if not math.isfinite(delta):
                raise ValueError("读数差值超出范围")
            record["delta"] = delta
        if data.threshold is not None:
            threshold = Decimal(str(data.threshold))
            record["meets_threshold"] = mean <= threshold if data.direction == "le" else mean >= threshold
    return record, raw
