"""Strict, bounded result semantics. This projection cannot make a tool callable."""

from __future__ import annotations

import hashlib
import json
import re

from .job_results import JOB_RESULT_SCHEMA, TABLE_SCHEMA

EXTENSION = "tcode.result-semantics.v1"
SCHEMA = "tcode.reproduction.v1"
_TOKEN = re.compile(r"^[\w.:%/°µ+\-]{1,96}$")


def _token(value):
    return value if isinstance(value, str) and _TOKEN.fullmatch(value) else ""


def _digest(value):
    text = json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


def _partial(value):
    """Reject explicitly incomplete previews even if an outer collector reports success."""
    if isinstance(value, list):
        return any(_partial(item) for item in value)
    if not isinstance(value, dict):
        return False
    if any(
        value.get(flag)
        for flag in (
            "truncated",
            "is_truncated",
            "has_more",
            "preview_only",
            "is_preview",
            "partial",
            "next_page_token",
            "next_cursor",
            "preview",
            "rows_preview",
        )
    ):
        return True
    if (
        "rows" in value
        and "total_rows" in value
        and (not isinstance(value["rows"], list) or len(value["rows"]) != value["total_rows"])
    ):
        return True
    return any(_partial(item) for item in value.values())


def bind_result(review, job_id, inline):
    if not review or not inline:
        return review
    try:
        if _partial(json.loads(inline)):
            return dict(review, truncated=True)
        return dict(review, record_digest=_digest([job_id, review, inline]))
    except (ValueError, TypeError, RecursionError):
        return dict(review, truncated=True)


def matches_result(review, job_id, inline):
    if not isinstance(review, dict) or not review.get("record_digest"):
        return False
    fields = dict(review)
    fields.pop("record_digest")
    return bind_result(fields, job_id, inline) == review


def semantics(source):
    """Read from the collector's versioned presentation, never from summary text or free-form output."""
    if (
        not isinstance(source, dict)
        or source.get("validated") is not True
        or source.get("status") != "completed"
    ):
        return {}
    result = source.get("presentation")
    if not isinstance(result, dict) or not result:
        return {}
    rejected = {"schema": SCHEMA, "issues": ["结果清单版本或作业号不一致"]}
    if (
        result.get("schema") != JOB_RESULT_SCHEMA
        or not source.get("job_id")
        or source.get("job_id") != result.get("job_id")
        or result.get("status") not in {"succeeded", "completed", "success"}
    ):
        return rejected
    producer = result.get("producer") or {}
    if not isinstance(producer, dict):
        return rejected
    version = _token(producer.get("software_version"))
    issues = []
    if not version:
        issues.append("工具版本未知")
    summary = result.get("summary")
    if not isinstance(summary, dict) or not summary.get("title"):
        return rejected
    metrics = summary.get("metrics", [])
    tables = result.get("tables", [])
    if not isinstance(metrics, list) or not isinstance(tables, list) or len(metrics) > 64 or len(tables) > 64:
        return rejected
    units = set()
    missing = False
    truncated = any(
        bool(c.get(k))
        for c in (source, result, summary)
        for k in ("truncated", "preview_only", "is_preview", "partial", "has_more")
    )
    for item in metrics:
        if not isinstance(item, dict):
            return rejected
        if type(item.get("value")) in (int, float):
            units.add(_token(item.get("unit")))
    for table in tables:
        if (
            not isinstance(table, dict)
            or table.get("schema") != TABLE_SCHEMA
            or not isinstance(table.get("rows"), list)
            or not isinstance(table.get("columns"), list)
        ):
            return rejected
        count = len(table["rows"])
        total = table.get("total_rows", table.get("row_count"))
        truncated |= bool(
            table.get("truncated") or table.get("has_more") or type(total) is not int or total != count
        )
        for column in table["columns"]:
            if not isinstance(column, dict):
                return rejected
            if column.get("type") in {"number", "float", "integer"}:
                units.add(_token(column.get("unit")))
    if not units or "" in units:
        missing = True
        issues.append("单位未注明")
    if truncated:
        issues.append("预览不完整")
    meta = source.get("result_semantics")
    # The optional sidecar must be outside tool output, explicitly advertised,
    # and bound to the same job and the same presentation schema.
    known = source.get("result_capabilities")
    if not (
        isinstance(known, list)
        and EXTENSION in known
        and isinstance(meta, dict)
        and meta.get("schema") == EXTENSION
        and meta.get("job_id") == source["job_id"]
        and meta.get("presentation_schema") == JOB_RESULT_SCHEMA
    ):
        meta = {}
        issues.append("未提供可核对的复算条件")
    if meta.get("quality_checked") is not True or result.get("warnings"):
        issues.append("质量检查待核对")
    try:
        fingerprint = _digest({"metrics": metrics, "tables": tables})
    except (TypeError, ValueError, RecursionError):
        return rejected
    seed = meta.get("seed")
    if meta.get("deterministic") is not True and (type(seed) is not int or abs(seed) > 2**53 - 1):
        issues.append("随机性未知")
    fields = {
        key: _token(meta.get(key))
        for key in (
            "environment",
            "code_version",
            "model_version",
            "input_revision",
            "configuration",
            "output_type",
            "unit_source",
        )
    }
    if meta and not all(fields.values()):
        issues.append("配置或环境不完整")
    return dict(
        schema=SCHEMA,
        version=version,
        producer=_token(producer.get("server")),
        tool=_token(producer.get("tool")),
        result_type=_token(result.get("result_type")),
        issues=issues,
        truncated=truncated,
        units=sorted(units - {""})[:16],
        unit_known=not missing,
        presentation_digest=fingerprint,
        deterministic=meta.get("deterministic") is True,
        seed=seed if type(seed) is int and abs(seed) <= 2**53 - 1 else None,
        **fields,
    )


def pin_contract(context, server, tool, payload):
    """Use the already-admitted describe response, without a discovery call or a new permission."""
    extra = getattr(context, "extra", None)
    if not isinstance(extra, dict):
        return
    versions = extra.get("_result_versions")
    if not isinstance(versions, dict):
        versions = extra["_result_versions"] = {}
    key = json.dumps([server, tool], ensure_ascii=False)
    payload = payload if isinstance(payload, dict) else {}
    capabilities = payload.get("result_capabilities")
    version = _token(payload.get("software_version"))
    if isinstance(capabilities, list) and EXTENSION in capabilities and version:
        versions[key] = version
    else:
        versions.pop(key, None)


def version_for(context, server, tool):
    extra = getattr(context, "extra", None)
    versions = extra.get("_result_versions") if isinstance(extra, dict) else None
    if isinstance(versions, dict):
        return _token(versions.get(json.dumps([server, tool], ensure_ascii=False))) or None
    return None
