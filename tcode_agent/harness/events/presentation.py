"""Stateless turn and tool message formatting. Console previews are not public events."""

from __future__ import annotations

import json
import re
from contextlib import suppress
from typing import Any

from ...runtime.computer import is_computer_tool
from ...types import ToolCall, ToolResult


def format_elapsed(seconds: float) -> str:
    total = max(0, int(seconds or 0))
    if total < 60:
        return f"{total} 秒"
    minutes, remainder = divmod(total, 60)
    if minutes < 60:
        return f"{minutes} 分 {remainder} 秒" if remainder else f"{minutes} 分钟"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} 小时 {minutes} 分钟" if minutes else f"{hours} 小时"


def tool_call_names_preview(tool_calls: list[Any], *, limit: int = 4) -> str:
    names: list[str] = []
    for tool_call in tool_calls[: max(0, limit)]:
        name = str(getattr(tool_call, "tool_name", "") or "").strip()
        if name:
            names.append(name)
    if len(tool_calls) > limit:
        names.append(f"等 {len(tool_calls)} 个")
    return "、".join(names)


def short_public_text(value: Any, *, limit: int = 72) -> str:
    text = str(value or "").strip().replace("\n", " ")
    text = re.sub(r"\s+", " ", text)
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 3)].rstrip() + "..."


def request_focus_label(user_message: str) -> str:
    text = str(user_message or "").lower()
    if any(marker in text for marker in ("论文", "文献", "pdf", "pmid", "doi")):
        return "文献证据"
    if any(marker in text for marker in ("显卡", "gpu", "cuda", "驱动", "环境")):
        return "环境排查"
    if any(marker in text for marker in ("测试", "test", "pytest", "vitest")):
        return "验证"
    if any(marker in text for marker in ("代码", "修改", "改造", "修复", "实现")):
        return "代码改造"
    return "目标"


def turn_start_process_message(focus: str) -> str:
    if focus == "目标":
        return "我先把这次请求、当前工作区和会话上下文对齐一下。"
    return f"我先把这次{focus}目标、当前工作区和会话上下文对齐一下。"


def preparing_process_message() -> str:
    return "我在扫一眼可用技能、运行状态和已有上下文。"


def context_check_process_message(*, iteration: int) -> str:
    if iteration <= 1:
        return "先看看上下文有没有需要压缩、补齐或避开的地方。"
    return "上一轮结果已经进来，我重新校准一下上下文再继续。"


def tool_preparation_process_message() -> str:
    return "我在整理可用工具，保证下一步能选对入口。"


def model_wait_process_message(*, tool_count: int) -> str:
    if tool_count > 0:
        return f"可用工具已经整理好（{tool_count} 个），我来判断下一步该直接回答还是先取证。"
    return "当前没有可用工具，我先让模型基于已有上下文判断。"


def tool_selection_process_message(count: int, preview: str) -> str:
    if count <= 0:
        return "我看下来不需要额外工具，可以直接整理回答。"
    if count == 1:
        return f"我看下来还需要先取一块关键信息：{preview or '一个工具'}。"
    return f"我看下来还需要先补几块信息：{preview or f'{count} 个工具'}。"


def final_response_process_message() -> str:
    return "现有信息已经够用了，我开始把结果收拢成回复。"


def tool_progress_process_message(
    tool_call: ToolCall,
    *,
    elapsed: str,
) -> str:
    tool_name = str(getattr(tool_call, "tool_name", "") or "").strip()
    normalized = tool_name.lower()
    arguments = getattr(tool_call, "arguments", {}) or {}
    if not isinstance(arguments, dict):
        arguments = {}

    if normalized == "assign_task":
        worker = str(arguments.get("worker_name") or "worker").strip()
        task = str(arguments.get("task") or "").strip()
        subject = f"“{task[:48]}”" if task else "子任务"
        return f"{worker or 'worker'} 还在处理 {subject}，已等待 {elapsed}；我继续同步进度。"
    if normalized == "task":
        task = str(arguments.get("description") or arguments.get("prompt") or "").strip()
        subject = f"“{task[:48]}”" if task else "子任务"
        return f"子代理还在处理 {subject}，已等待 {elapsed}；我继续等它把结果带回来。"
    if normalized == "paper_library_ingest_pdf":
        force_reindex = bool(arguments.get("force_reindex"))
        if force_reindex:
            return f"文献库还在重建这篇 PDF 的文本、表格和图片索引，已运行 {elapsed}。"
        return f"文献库还在入库这篇 PDF，已运行 {elapsed}；我继续等证据索引完成。"
    if normalized in {"bash", "exec", "skill_run", "browser"}:
        return f"{tool_name} 还在跑，已等待 {elapsed}；我继续等结果。"
    return f"{tool_name or '工具'} 还在执行，已等待 {elapsed}；我继续盯着进度。"


def collect_public_result_paths(value: Any, *, depth: int = 0) -> list[str]:
    if depth > 4:
        return []
    paths: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            if len(paths) >= 4:
                break
            key_text = str(key or "").lower()
            if (
                isinstance(item, str)
                and item.strip()
                and any(marker in key_text for marker in ("path", "file", "artifact"))
            ):
                paths.append(short_public_text(item, limit=96))
            elif isinstance(item, (dict, list)):
                paths.extend(collect_public_result_paths(item, depth=depth + 1))
    elif isinstance(value, list):
        for item in value[:8]:
            if len(paths) >= 4:
                break
            paths.extend(collect_public_result_paths(item, depth=depth + 1))
    return [path for index, path in enumerate(paths) if path and path not in paths[:index]]


def result_public_artifact(result: ToolResult, output_text: str) -> str:
    direct = short_public_text(
        getattr(result, "output_path", "") or "",
        limit=96,
    )
    if direct:
        return direct
    paths = collect_public_result_paths(getattr(result, "metadata", {}) or {})
    if paths:
        return paths[0]
    text = str(output_text or "")
    if text.strip().startswith(("{", "[")):
        with suppress(Exception):
            parsed = json.loads(text)
            paths = collect_public_result_paths(parsed)
            if paths:
                return paths[0]
    match = re.search(
        (
            r"(/[^ \n\r\t'\"<>]+(?:\.json|\.csv|\.md|\.txt|\.pdf|"
            r"\.png|\.jpg|\.xlsx|\.py|\.ts|\.tsx))"
        ),
        text,
    )
    return short_public_text(match.group(1), limit=96) if match else ""


def result_public_count(result: ToolResult, output_text: str) -> str:
    candidates: list[tuple[str, Any]] = []

    def collect(value: Any, *, depth: int = 0) -> None:
        if depth > 3 or len(candidates) >= 4:
            return
        if isinstance(value, dict):
            for key, item in value.items():
                key_text = str(key or "").lower()
                if isinstance(item, (int, float)) and any(
                    marker in key_text for marker in ("count", "total", "matched", "downloaded")
                ):
                    candidates.append((key_text, item))
                elif isinstance(item, (dict, list)):
                    collect(item, depth=depth + 1)
        elif isinstance(value, list):
            for item in value[:8]:
                collect(item, depth=depth + 1)

    collect(getattr(result, "metadata", {}) or {})
    text = str(output_text or "")
    if text.strip().startswith(("{", "[")):
        with suppress(Exception):
            collect(json.loads(text))
    if not candidates:
        return ""
    key, value = candidates[0]
    label = "候选" if "candidate" in key else "结果"
    return f"{label} {int(value)} 个"


def tool_result_process_message(
    tool_call: ToolCall,
    result: ToolResult,
    *,
    failed: bool,
) -> str:
    tool_name = str(getattr(tool_call, "tool_name", "") or "").strip()
    normalized = tool_name.lower()
    error_text = str(getattr(result, "error", "") or "").strip()
    output_text = str(getattr(result, "output", "") or "").strip()
    combined = f"{error_text}\n{output_text}"[:5000].lower()
    if failed:
        if any(
            marker in combined
            for marker in (
                "无权直接使用",
                "permission",
                "allowed_agents",
                "not authorized",
            )
        ):
            return "这个工具需要换到有权限的 agent 执行，我会按权限提示调整路径。"
        if any(
            marker in combined
            for marker in (
                "no such file",
                "no such directory",
                "没有那个文件",
                "找不到",
                "errno 2",
                "errn 2",
            )
        ):
            return "当前环境访问不到这个路径，我会改用工作区路径或论文标识符继续。"
        if any(
            marker in combined
            for marker in (
                "invalid api key",
                "incorrect api key",
                "401",
                "鉴权",
                "认证",
            )
        ):
            return "模型服务返回鉴权错误，当前步骤被环境配置挡住了。"
        if "timeout" in combined or "timed out" in combined or "超时" in combined:
            return "这个工具超时了，我会保留失败原因并换更稳的路径继续。"
        failed_tool_name = tool_name if re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", tool_name) else "工具"
        return f"{failed_tool_name} 返回错误，我会保留失败状态并调整下一步。"

    public_tool_name = tool_name if re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", tool_name) else "工具"
    if is_computer_tool(normalized):
        return "这次界面操作已返回状态；我会先核对实际变化，再决定下一步。"
    if normalized in {"read", "grep", "glob"}:
        return "文件读取步骤已返回；我会根据可核对的信息继续判断。"
    if normalized in {"write", "edit"}:
        return "文件操作已返回；我会继续检查结果是否符合要求。"
    if normalized in {"bash", "exec"}:
        return "本地命令已返回；我会根据退出状态和输出继续判断。"
    if normalized in {"task", "assign_task"}:
        return "执行者返回了阶段状态；我会先核对再合并到当前任务。"
    return f"{public_tool_name} 已返回；我会先核对结果，再决定下一步。"


def tool_result_console_line(result: ToolResult) -> str:
    """Show actionable validation errors even when a tool produced no output."""
    error = str(result.error or "").strip()
    label, text, limit = ("错误", error, 800) if error else ("结果", str(result.output or ""), 100)
    preview = text[:limit] + ("..." if len(text) > limit else "")
    return f"{label}: {preview}"
