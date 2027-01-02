"""Per-call plugin delegation limits and sanitization of nested tool receipts."""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ...types import ToolCall

if TYPE_CHECKING:
    from ..tool_executor import AgentToolExecutor


_PLUGIN_DELEGATED_METADATA_KEYS = {
    "artifact",
    "artifacts",
    "artifact_ref",
    "artifact_refs",
    "content_type",
    "count",
    "encoding",
    "mime_type",
    "partial",
    "retryable",
    "schema_version",
    "status",
    "truncated",
    "warning",
    "warnings",
}
_PLUGIN_DELEGATED_FORBIDDEN_KEY_PARTS = {
    "authorization",
    "command",
    "container",
    "cookie",
    "credential",
    "env",
    "host",
    "password",
    "path",
    "secret",
    "token",
    "url",
}


def _plugin_delegated_value(value: Any, *, depth: int = 0) -> Any:
    """把委派工具元数据压缩为不含宿主路径和凭据的 JSON 视图。"""

    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value[:4000]
    if depth >= 5:
        return "<depth-limit>"
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for raw_key, item in list(value.items())[:100]:
            key = str(raw_key or "")[:128]
            lowered = key.lower()
            if any(part in lowered for part in _PLUGIN_DELEGATED_FORBIDDEN_KEY_PARTS):
                continue
            result[key] = _plugin_delegated_value(item, depth=depth + 1)
        return result
    if isinstance(value, (list, tuple, set)):
        return [_plugin_delegated_value(item, depth=depth + 1) for item in list(value)[:100]]
    return str(value)[:1000]


def _plugin_delegated_metadata(metadata: Any) -> dict[str, Any]:
    """只向未知插件返回状态和 Artifact 类的最小工具元数据。"""

    if not isinstance(metadata, dict):
        return {}
    safe: dict[str, Any] = {}
    for raw_key, value in metadata.items():
        key = str(raw_key or "")[:128]
        lowered = key.lower()
        if lowered not in _PLUGIN_DELEGATED_METADATA_KEYS and "artifact" not in lowered:
            continue
        if any(part in lowered for part in _PLUGIN_DELEGATED_FORBIDDEN_KEY_PARTS):
            continue
        safe[key] = _plugin_delegated_value(value)
    return safe


def _plugin_delegated_error(error: Any, *, workdir: str) -> str | None:
    """把委派错误压缩并删除工作区、用户目录、Runner 地址和 Token。"""

    if error is None:
        return None
    message = str(error)
    replacements = {
        str(workdir or "").strip(): "<workspace>",
        str(Path.home()): "<home>",
        str(os.environ.get("TCODE_SANDBOX_RUNNER_URL", "") or "").strip(): "<runner>",
        str(os.environ.get("TCODE_SANDBOX_RUNNER_TOKEN", "") or "").strip(): "<redacted>",
    }
    for value, replacement in replacements.items():
        if len(value) > 1:
            message = message.replace(value, replacement)
    return message[:4000]


def plugin_invoker(
    executor: AgentToolExecutor, tool_call: ToolCall
) -> Callable[..., Awaitable[dict[str, Any]]]:
    """Keep the delegation count local to one parent tool context."""
    delegated_call_count = 0

    async def invoke_plugin_tool(
        delegated_tool_id: str,
        delegated_arguments: dict[str, Any],
        *,
        source_plugin: str,
        parent_call_id: str,
    ) -> dict[str, Any]:
        """让隔离插件重新进入当前 Agent 的完整工具执行管线。"""

        nonlocal delegated_call_count
        delegated_call_count += 1
        maximum_calls = max(
            1,
            min(
                int(os.environ.get("TCODE_PLUGIN_MAX_DELEGATED_CALLS", "16") or 16),
                128,
            ),
        )
        if delegated_call_count > maximum_calls:
            raise PermissionError("plugin delegated tool call limit exceeded")
        parent_metadata = dict(getattr(tool_call, "metadata", {}) or {})
        depth = int(parent_metadata.get("plugin_delegation_depth") or 0) + 1
        maximum_depth = max(
            1,
            min(
                int(os.environ.get("TCODE_PLUGIN_MAX_DELEGATION_DEPTH", "3") or 3),
                8,
            ),
        )
        if depth > maximum_depth:
            raise PermissionError("plugin delegated tool depth exceeded")
        nested = ToolCall(
            tool_name=str(delegated_tool_id),
            call_id=(
                f"{str(parent_call_id or tool_call.call_id or 'plugin')}:nested:{delegated_call_count}"
            )[:240],
            arguments=dict(delegated_arguments or {}),
            metadata={
                "plugin_delegated": True,
                "plugin_source": str(source_plugin),
                "plugin_parent_call_id": str(parent_call_id or tool_call.call_id or ""),
                "plugin_delegation_depth": depth,
            },
        )
        result = await executor.execute(nested)
        return {
            "title": result.title,
            "output": result.output,
            "error": _plugin_delegated_error(
                result.error,
                workdir=str(getattr(executor.agent, "workdir", "") or ""),
            ),
            "metadata": _plugin_delegated_metadata(result.metadata),
            "truncated": bool(result.truncated),
        }

    return invoke_plugin_tool
