"""Shared helpers for workflow input resolution and clarification."""

from __future__ import annotations

import json
from ..plugins.packaged import LEGACY_WORKFLOWS
from typing import Any, Optional


def _clean_mapping(payload: Optional[dict[str, Any]]) -> dict[str, Any]:
    cleaned: dict[str, Any] = {}
    if not isinstance(payload, dict):
        return cleaned
    for key, value in payload.items():
        if value is None:
            continue
        if isinstance(value, str):
            normalized = value.strip()
            if not normalized:
                continue
            cleaned[key] = normalized
            continue
        cleaned[key] = value
    return cleaned


def serialize_answer(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, ensure_ascii=False)
    return str(value).strip()


def contract_items(input_contract: Optional[dict[str, Any]], key: str) -> list[dict[str, Any]]:
    """Normalize strings and named input fields without adding domain defaults."""
    contract = input_contract if isinstance(input_contract, dict) else {}
    raw_items = contract.get(key)
    if not isinstance(raw_items, list):
        return []

    items: list[dict[str, Any]] = []
    for raw in raw_items:
        if isinstance(raw, str):
            field = raw.strip()
            if field:
                items.append({"field": field})
            continue
        if not isinstance(raw, dict):
            continue
        field = str(raw.get("field") or raw.get("name") or raw.get("key") or "").strip()
        if not field:
            continue
        item = dict(raw)
        item["field"] = field
        items.append(item)
    return items


def _workflow_input_contract_items(
    input_contract: Optional[dict[str, Any]] = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Only records that predate contracts inherit the historical field list."""
    if input_contract is None:
        input_contract = LEGACY_WORKFLOWS["missing_input_contract"]
    required = contract_items(input_contract, "required")
    optional = contract_items(input_contract, "optional")
    return required, optional


def missing_required_fields_from_contract(
    input_payload: Optional[dict[str, Any]],
    input_contract: Optional[dict[str, Any]] = None,
) -> list[str]:
    resolved = _clean_mapping(input_payload)
    required, _ = _workflow_input_contract_items(input_contract)
    missing: list[str] = []
    for item in required:
        field = str(item.get("field") or "").strip()
        if field and not serialize_answer(resolved.get(field)):
            missing.append(field)
    return missing


def _question_definition(
    item: dict[str, Any],
    *,
    required: bool,
) -> Optional[dict[str, Any]]:
    """把一个合同字段转换为可执行问题定义。

    必填字段缺失时始终允许询问；可选字段默认跳过，只有插件在合同中显式
    声明 ``ask: true`` 或 ``ask_optional: true`` 时才进入同步问答。
    """

    field = str(item.get("field") or "").strip()
    if not field:
        return None

    question = str(
        item.get("question")
        or item.get("prompt")
        or f"请补充 workflow 输入字段 `{field}`。"
    ).strip()
    recommendation = item.get("recommendation")
    ask_optional = item.get("ask", item.get("ask_optional", False))
    return {
        "field": field,
        "question": question,
        "required": required,
        "recommendation": str(recommendation or "").strip(),
        "ask_optional": bool(ask_optional),
    }


def infer_answer_from_context(
    payload: Optional[dict[str, Any]],
    resource_context: Optional[dict[str, Any]],
) -> Optional[str]:
    request = dict(payload or {})
    metadata = dict(request.get("metadata") or {})
    workflow_inputs = _clean_mapping(metadata.get("workflow_inputs") if isinstance(metadata, dict) else {})
    field = str(metadata.get("workflow_field") or "").strip()
    return (serialize_answer(workflow_inputs.get(field)) or None) if field else None


def build_workflow_questions(
    input_payload: Optional[dict[str, Any]],
    resource_context: Optional[dict[str, Any]],
    input_contract: Optional[dict[str, Any]] = None,
    template_key: str = "",
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    """Only ask about declared fields. An attachment is not a field binding."""
    required_items, optional_items = _workflow_input_contract_items(input_contract)
    resolved_inputs = _clean_mapping(input_payload)
    autofilled = {}
    questions: list[dict[str, Any]] = []

    def _append_question(definition: dict[str, Any]) -> None:
        field = str(definition.get("field") or "").strip()
        required = bool(definition.get("required"))
        if not required and not bool(definition.get("ask_optional", True)):
            return
        if serialize_answer(resolved_inputs.get(field)):
            return
        questions.append(
            {
                "question": str(definition.get("question") or "").strip(),
                "required": required,
                "type": "custom",
                "known_context": _workflow_context_summary(resolved_inputs, autofilled),
                "recommendation": str(definition.get("recommendation") or "").strip(),
                "metadata": {
                    "workflow_field": field,
                    "workflow_template_key": str(template_key or "").strip(),
                    "workflow_inputs": dict(resolved_inputs),
                    "autofilled_fields": dict(autofilled),
                },
            }
        )

    seen: set[str] = set()
    for raw_item, required in [(item, True) for item in required_items] + [(item, False) for item in optional_items]:
        definition = _question_definition(raw_item, required=required)
        if definition is None:
            continue
        field = str(definition.get("field") or "")
        dedupe_key = f"{field}:{definition.get('required')}"
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        _append_question(definition)

    return resolved_inputs, questions, autofilled


def _workflow_context_summary(
    resolved_inputs: dict[str, Any],
    autofilled: Optional[dict[str, Any]] = None,
) -> str:
    """生成供澄清界面展示的有限输入摘要，兼容领域字段和插件自定义字段。"""

    lines: list[str] = []
    for field in sorted(resolved_inputs)[:30]:
        value = serialize_answer(resolved_inputs.get(field))
        if not value:
            continue
        lines.append(f"{field}: {value[:400]}")
    if autofilled:
        fields = ", ".join(sorted(str(key) for key in autofilled if autofilled.get(key)))
        if fields:
            lines.append(f"autofilled_fields: {fields}")
    return "\n".join(lines)
