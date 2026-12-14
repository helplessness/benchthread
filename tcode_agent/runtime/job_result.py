"""Business result classification and lightweight job-file projections."""

import json
import os
import stat
import sys
import threading
from collections import OrderedDict
from dataclasses import dataclass
from itertools import chain
from pathlib import Path
from typing import Any

from .job_input import decode_json_object
from .output_budget import project_json, skip_whitespace


_FAILED_STATES = {"failed", "error", "cancelled", "canceled", "terminated", "timed_out"}
_RESULT_FIELDS = ("target_result", "structuredContent", "result", "data", "summary", "content", "text")
_ERROR_EXCERPT_LIMIT = 220


def job_failure_reason(payload: Any) -> str:
    """Find explicit failure markers in a job's structured result or text blocks."""
    if isinstance(payload, str):
        payload = decode_json_object(payload)
    if isinstance(payload, list):
        for item in payload:
            if reason := job_failure_reason(item):
                return reason
    if not isinstance(payload, dict):
        return ""
    if payload.get("isError"):
        return "tool_result_is_error"
    for key in ("status", "state", "result_status"):
        value = payload.get(key)
        if str(value or "").strip().lower() in _FAILED_STATES:
            return f"{key}={value}"
    for key in ("result_code", "validated", "success", "ok"):
        if payload.get(key) is False:
            return f"{key}=false"
    for key in _RESULT_FIELDS:
        if key in payload and (reason := job_failure_reason(payload[key])):
            return reason
    return ""


def _first_error_line(value: str) -> str:
    start = skip_whitespace(value)
    if start == len(value):
        return ""
    end = value.find("\n", start)
    if end < 0:
        end = len(value)
    # Keep normalization bounded even when one log line is very long.
    while value[end - 1].isspace():
        offset = max(start, end - 4096)
        trimmed = value[offset:end].rstrip()
        end = offset + len(trimmed)
        if trimmed:
            break

    prefix = ""
    for offset in range(start, end, 4096):
        chunk = value[offset:min(end, offset + 4096)].replace("\r", "")
        prefix += chunk[:_ERROR_EXCERPT_LIMIT + 1 - len(prefix)]
        if len(prefix) > _ERROR_EXCERPT_LIMIT:
            return prefix[:_ERROR_EXCERPT_LIMIT - 3] + "..."
    return prefix


def _error_excerpt(data: dict[str, Any]) -> str:
    structured = data.get("structuredContent")
    keys = ("error", "message", "detail", "reason", "stderr", "traceback")
    values = (structured.get(key) for key in keys) if isinstance(structured, dict) else ()
    messages = (value.get("message") if isinstance(value, dict) else value for value in values)
    content = data.get("content")
    blocks = ()
    if isinstance(content, list):
        blocks = (item.get("text") if isinstance(item, dict) else item for item in content)
    for value in chain(messages, blocks):
        if not isinstance(value, str) or not (excerpt := _first_error_line(value)):
            continue
        lower = excerpt.lower()
        if "json parse failed" in lower or "submit_job.input" in lower:
            return "submit_job.input JSON 解析失败（常见于命令引号/转义问题）"
        if "missing required argument" in lower:
            return "参数缺失（请检查 input_config 与必填字段）"
        if "module not found" in lower or "modulenotfounderror" in lower:
            return "运行环境缺少依赖或 PYTHONPATH 配置异常"
        return excerpt
    return "任务执行失败（未返回明确错误细节）"


def _result_summary(payload: Any) -> tuple[str, str] | None:
    if not isinstance(payload, dict):
        return None
    is_error = bool(payload.get("isError"))
    failure = job_failure_reason(payload)
    failed = bool(failure)
    limit = 260 if failed else 500
    structured = payload.get("structuredContent")
    content = payload.get("content")
    if is_error:
        summary = _error_excerpt(payload)
    elif isinstance(structured, (dict, list)):
        summary, _ = project_json(structured, max_chars=limit)
    elif isinstance(content, list) and content:
        first = content[0]
        summary = str(first.get("text", "") if isinstance(first, dict) else first)
    else:
        summary, _ = project_json(payload, max_chars=limit)
    if failure and not is_error and summary:
        summary = f"{summary[:limit]}\n[detected_failure] {failure}"
    return ("Failed" if failed else "Done", summary[:limit])


def _path_values(value: Any):
    if isinstance(value, str):
        if text := value.strip():
            yield text
    elif isinstance(value, dict):
        for child in value.values():
            yield from _path_values(child)
    elif isinstance(value, list):
        for child in value:
            yield from _path_values(child)


def _output_paths(payload: Any):
    if isinstance(payload, dict):
        for key, value in payload.items():
            if key.strip().lower() in {"output_path", "output_paths"}:
                yield from _path_values(value)
            else:
                yield from _output_paths(value)
    elif isinstance(payload, list):
        for value in payload:
            yield from _output_paths(value)


@dataclass(frozen=True, slots=True)
class JobResultProjection:
    summary: tuple[str, str] | None
    output_paths: tuple[str, ...] | None


@dataclass(frozen=True, slots=True)
class _CachedProjection:
    signature: tuple[int, ...]
    result: JobResultProjection
    size: int


_PROJECTION_CACHE_BYTES = 8 * 1024 * 1024
_cached_projections: OrderedDict[Path, _CachedProjection] = OrderedDict()
_cached_projection_bytes = 0
_projection_lock = threading.Lock()


def _signature(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _cache_projection(path: Path, signature: tuple[int, ...], result: JobResultProjection) -> None:
    global _cached_projection_bytes
    paths = result.output_paths or ()
    summary_size = sys.getsizeof(result.summary)
    if result.summary is not None:
        summary_size += sys.getsizeof(result.summary[1])
    size = summary_size + sys.getsizeof(paths) + sum(map(sys.getsizeof, paths))
    if size > _PROJECTION_CACHE_BYTES:
        # Tracker reconciliation can still reuse the summary of a large result.
        result = JobResultProjection(result.summary, None)
        size = summary_size

    with _projection_lock:
        if previous := _cached_projections.pop(path, None):
            _cached_projection_bytes -= previous.size
        _cached_projections[path] = _CachedProjection(signature, result, size)
        _cached_projection_bytes += size
        while len(_cached_projections) > 128 or _cached_projection_bytes > _PROJECTION_CACHE_BYTES:
            _, evicted = _cached_projections.popitem(last=False)
            _cached_projection_bytes -= evicted.size


def read_job_result(path: Path, *, include_paths: bool = True) -> JobResultProjection | None:
    """Reuse a file version's summary and paths without retaining the raw result."""
    try:
        path = path.resolve()
        info = path.stat()
        if not stat.S_ISREG(info.st_mode):
            return None
        signature = _signature(info)
        with _projection_lock:
            cached = _cached_projections.get(path)
            if cached and cached.signature == signature and (
                not include_paths or cached.result.output_paths is not None
            ):
                _cached_projections.move_to_end(path)
                return cached.result
        with path.open(encoding="utf-8") as stream:
            if _signature(os.fstat(stream.fileno())) != signature:
                return None
            payload = json.load(stream)
            if _signature(os.fstat(stream.fileno())) != signature:
                return None
        projection = JobResultProjection(_result_summary(payload), tuple(dict.fromkeys(_output_paths(payload))))
    except (OSError, ValueError, RuntimeError):
        return None

    _cache_projection(path, signature, projection)
    return projection
