"""Bounded data-only projections from completed calls. No file, code or tool selectors."""
from __future__ import annotations

from hashlib import sha256
import json
import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from ..types import ToolState

Key = Annotated[str, StringConstraints(pattern=r"^[A-Za-z][A-Za-z0-9_.-]{0,63}$")]
Label = Annotated[str, StringConstraints(min_length=1, max_length=256)]
Text = Annotated[str, StringConstraints(max_length=8192)]
Reference = Annotated[str, StringConstraints(min_length=1, max_length=500)]
Scalar = str | int | float | bool | None
HANDLE = re.compile(r"cmp-[a-f0-9]{64}")


class _Data(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class Column(_Data):
    key: Key
    label: Label
    unit: str = Field(default="", max_length=32)
    kind: Literal["text", "number", "boolean"] = "text"


class Sort(_Data):
    key: Key
    order: Literal["asc", "desc"] = "asc"


class Detail(_Data):
    label: Label
    text: Text
    source_refs: list[Reference] = Field(default_factory=list, max_length=100)


class Row(_Data):
    candidate_id: Label
    label: Label
    fields: dict[Key, Scalar] = Field(max_length=32)
    details: list[Detail] = Field(default_factory=list, max_length=100)
    sources: list[Reference] = Field(default_factory=list, max_length=200)


class Comparison(_Data):
    schema_id: Literal["tcode.comparison-data.v1"] = Field(alias="schema")
    result_id: Label
    title: Label
    item_type: Key
    columns: list[Column] = Field(min_length=1, max_length=32)
    sort: Sort | None = None
    max_selection: int = Field(default=20, ge=0, le=20)
    actions: dict[Key, Label] = Field(default_factory=dict, max_length=12)
    note: Text = ""
    candidates: list[Row] = Field(min_length=1, max_length=200)
    evidence: dict[Reference, Text] = Field(default_factory=dict, max_length=500)


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":")).encode()


def payload(value, *, limit=512_000):
    """Reject ambiguous identities or lossy coercions before storing or using data."""
    if not isinstance(value, dict) or value.get("schema") != "tcode.comparison-data.v1":
        raise ValueError("invalid_comparison")
    if len(canonical(value)) > limit:
        raise ValueError("comparison_too_large")
    result = Comparison.model_validate(value)
    kinds = {c.key: c.kind for c in result.columns}
    if len(kinds) != len(result.columns) or (result.sort and result.sort.key not in kinds):
        raise ValueError("invalid_comparison_columns")
    ids, refs = set(), set()
    for row in result.candidates:
        if not row.candidate_id.strip() or row.candidate_id in ids or row.fields.keys() - kinds.keys():
            raise ValueError("invalid_candidate_identity_or_fields")
        ids.add(row.candidate_id)
        for key, field in row.fields.items():
            expected = {"text": (str,), "number": (float, int), "boolean": (bool,)}[kinds[key]]
            if field is not None and type(field) not in expected:
                raise ValueError("invalid_field_type")
            if type(field) is int and abs(field) > 2**53 - 1:
                raise ValueError("unsafe_numeric_precision")
        for detail in row.details:
            row.sources.extend(detail.source_refs)
        row.sources = list(dict.fromkeys(row.sources))
        if len(row.sources) > 200:
            raise ValueError("too_many_references")
        refs.update(row.sources)
    if result.evidence.keys() - refs:
        raise ValueError("unbound_comparison_evidence")
    data = result.model_dump(by_alias=True, exclude_unset=False)
    if len(canonical(data)) > limit:
        raise ValueError("comparison_too_large")
    return data


def record_receipt(message, call, result):
    """Run in the host after successful execution and review, never on chat text."""
    info = result.metadata or {}
    if (message.role != "tool" or call.state != ToolState.COMPLETED or call.error or result.error
            or info.get("isError") or info.get("human_review_required") or info.get("execution_skipped")
            or info.get("accepted_async") or info.get("outcome_unknown")):
        return
    content = info.get("structuredContent", info.get("structured_content"))
    value = content.get("comparison") if isinstance(content, dict) else info.get("comparison")
    if value is not None:
        try:
            message.metadata["comparison"] = payload(value)
        except (ValueError, TypeError, RecursionError, OverflowError):
            # An invalid optional projection cannot change the tool outcome.
            return


def source_receipt(message):
    info = getattr(message, "metadata", None) or {}
    value = info.get("comparison")
    if not isinstance(value, dict) or getattr(message, "error", None):
        return None
    if message.role == "tool" and len(message.tool_calls) == 1:
        call = message.tool_calls[0]
        if call.state == ToolState.COMPLETED and not call.error and call.tool_name:
            return call.tool_name, value
    if (message.role == "system" and info.get("internal") is True and info.get("platform_event") is True
            and info.get("event_type") == "retained_comparison" and isinstance(info.get("tool"), str)):
        return info["tool"], value
    return None


def receipts(session):
    """The newest receipt for a result supersedes any prior snapshot in this session."""
    seen = set()
    for message in reversed(getattr(session, "messages", [])):
        source = source_receipt(message)
        if not source:
            continue
        tool, value = source
        try:
            data = payload(value)
            identity = [session.id, tool, data["result_id"]]
            run = "cmp-" + sha256(canonical(identity)).hexdigest()
            if run not in seen:
                seen.add(run)
                yield {**data, "run_id": run, "tool": tool,
                       "result_digest": sha256(canonical([identity, data])).hexdigest()}
        except (ValueError, TypeError, RecursionError, OverflowError):
            continue
