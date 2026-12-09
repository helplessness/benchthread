"""Decode Job Protocol receipts returned through MCP."""

from typing import Any

from .job_input import decode_json_object


def decode_job_receipt(raw: Any, *, legacy_wrappers: bool = False) -> dict[str, Any]:
    """Prefer structured data and reject MCP tool errors before interpreting it."""
    if not isinstance(raw, dict):
        return {}
    if raw.get("isError"):
        raise RuntimeError("Job Protocol 返回 MCP 工具错误，未取得有效回执")

    structured = raw.get("structuredContent")
    if isinstance(structured, dict):
        return structured
    if legacy_wrappers:
        nested = raw.get("result")
        if isinstance(nested, dict):
            for key in ("structuredContent", "data"):
                if isinstance(nested.get(key), dict):
                    return nested[key]
            return nested
        data = raw.get("data")
        if isinstance(data, dict):
            return data

    content = raw.get("content")
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "text":
                continue
            text = block.get("text")
            if not isinstance(text, str):
                continue
            decoded = decode_json_object(text)
            if isinstance(decoded, dict):
                return decoded
    return raw
