"""Public stage updates shared by interactive turns and workflow actors."""

from __future__ import annotations

import re
from typing import Any

from .public_progress import commentary_text


def topic_text(value: Any) -> str:
    """Decode only the explicit public fields. Reject the whole note on unsafe input."""
    if not isinstance(value, dict) or value.keys() - {"title", "summary", "strategic_intent"}:
        return ""
    parts = []
    for field, limit in (("title", 60), ("summary", 240), ("strategic_intent", 160)):
        raw = value.get(field, "")
        if not isinstance(raw, str) or len(raw) > limit:
            return ""
        if not raw.strip():
            continue
        text = commentary_text(raw, limit=limit)
        if not text:
            return ""
        # A short title labels a topic; it isn't a sentence to announce.
        if field != "title" and text not in parts:
            parts.append(text)
    if not isinstance(value.get("summary"), str) or not value["summary"].strip():
        return ""
    if len(parts) == 2 and not parts[0].endswith(tuple("。！？.!?；;：:，,")):
        parts[0] += "。" if re.search(r"[\u3400-\u9fff]", parts[0]) else "."
    return " ".join(parts)


# Only public categories, never the raw tool name, arguments, output or private reasoning.
_STAGES = {
    "discover": (
        "先看看这里能用哪些工具，再选一条能直接核对结果的路径。",
        "I’ll check which capabilities are available here before choosing how to proceed.",
    ),
    "sources": (
        "只看题录还不能判断原文支持哪些结论，先确认这里能查到哪些资料。",
        "A citation alone can’t establish what the paper supports. I’ll check which sources are accessible.",
    ),
    "tables": (
        "表格转成文字时容易串列。先确认能否查看原页，方便把数值和列标题对上。",
        "Extracted tables can shift columns. I’ll check whether I can match values to headers on the original page.",
    ),
    "validation": (
        "先确认这里能跑哪些检查，才能判断测试结果覆盖了哪些情况。",
        "I’ll check which tests can run here so we know what the results cover.",
    ),
    "numeric": (
        "我先核对原始数值，确认哪些记录应该计入，避免漏算或重复计算。",
        "I’ll check the source values and which records to include so nothing gets missed or counted twice.",
    ),
    "inspect": (
        "先看原始材料，确认哪些信息已经有依据、哪些还需要核对。",
        "I’ll check the source material to see what it supports and what still needs verification.",
    ),
    "search": (
        "先找能直接核对的来源，再判断现有信息是否足以回答这个问题。",
        "I’ll look for sources I can check directly before drawing a conclusion.",
    ),
    "change": (
        "接下来会动到现有内容，改完还得核对实际效果。",
        "I’m preparing the changes. Their effect still needs to be checked.",
    ),
    "delegate": (
        "这部分会交给协作任务处理，等结果返回后再核对它能支持哪些结论。",
        "I’ll delegate this part and check what the result actually supports when it comes back.",
    ),
    "check": (
        "接下来要对照修改后的内容，确认实际结果是否符合要求。",
        "I’ll check the changed content against the requested result.",
    ),
    "retry": (
        "刚才的操作没有成功，我会继续核对。",
        "The last operation failed. I’ll continue checking.",
    ),
    "retry_command": (
        "刚才的命令执行失败，我会再运行一条命令核对。",
        "The last command failed. I’ll run another check.",
    ),
    "retry_inspect": (
        "上一步没有成功，我会直接核对原始材料。",
        "The last step failed. I’ll check the source material directly.",
    ),
    "command": (
        "仅凭现有信息还不能确认，先看实际运行时会发生什么。",
        "I’ll check what happens when this runs, since the current information alone isn’t conclusive.",
    ),
    "other": (
        "先看看这一步实际返回什么，再判断还缺哪些信息。",
        "I’ll check the result of this step to see what information is still missing.",
    ),
}


def _stage(calls) -> str:
    names = {c.tool_name for c in calls}
    if names & {"write", "edit", "multiedit", "apply_patch"}:
        return "change"
    if names & {"task", "assign_task"}:
        return "delegate"
    if names & {"websearch", "webfetch", "web_search", "web_fetch", "internet_content"}:
        return "search"
    if names & {"read", "inspect_file", "glob", "grep", "look_at", "artifact_browse", "artifact_read",
                "evidence_search", "knowledge_search", "session_status", "session_list"}:
        return "inspect"
    if names & {"capability_catalog", "tool_search", "skill", "skill_load", "list_workers"}:
        return "discover"
    if names & {"bash", "execute_code", "skill_run"}:
        return "command"
    return "other"


def _opening(stage: str, request: str) -> str:
    # Workflow prompts include internal contracts and examples. Do not use
    # those as evidence of the user's intent, or quote any part of the prompt.
    if stage not in {"inspect", "discover", "search"}:
        return stage
    if request.startswith("你正在执行一个持久化 workflow 的单个阶段。"):
        request = " ".join(line for line in request.splitlines()[:7] if line.startswith(("阶段名称：", "阶段说明：")))
    if re.search(r"论文|文献|原文|\b(?:pdf|paper|doi|pmid)\b", request, re.I):
        if re.search(r"表格|[一二三四五六七八九十\d]张表|表\s*\d|\btables?\b", request, re.I):
            return "tables"
        if stage != "inspect":
            return "sources"
    if stage == "inspect" and re.search(
        r"合计(?!划)|求和|总计|总和|总额|平均值|均值|中位数|"
        r"\b(?:sum of|grand total|average of|median of|(?:calculate|compute|find|check) (?:the )?(?:total|average|median|mean|sum))\b",
        request, re.I,
    ):
        return "numeric"
    if stage == "discover" and re.search(r"回归测试|运行测试|跑测试|\b(?:pytest|vitest|run tests)\b", request, re.I):
        return "validation"
    return stage


def action_update(messages, calls, *, prose: str, structured: str) -> tuple[str, dict]:
    """Choose one public note per decision, scoped to this turn or latest steer."""
    from ..message_context import is_real_user_message

    previous = []
    receipt = None
    request = ""
    for message in reversed(messages):
        meta = message.metadata or {}
        if is_real_user_message(message, include_image_only=True) or meta.get("guidance_handoff"):
            request = message.content or ""
            break
        if meta.get("superseded_by_guidance") or meta.get("internal"):
            continue
        if not previous and message.role == "tool" and receipt is None and message.tool_calls:
            receipt = message.tool_calls[0]
        if message.presentation == "commentary" and message.content:
            previous.append(message)

    stage = _stage(calls)
    retry_note = ""
    # Keep raw orchestration JSON, markup and reasoning out of both views.
    # A preview can arrive before host receipt validation. Never treat a model
    # note as an acknowledgement, even if its execution id looks plausible.
    native = commentary_text(prose)
    structured = commentary_text(structured)
    if native or structured:
        text = native or structured
        if previous and previous[0].content.strip() == text.strip():
            return "", {}
        return text, {"action_stage": stage, "action_source": "native" if native else "topic"}

    if not calls or all(c.tool_name in {"goal_checkpoint", "memory", "relay_to_main"} for c in calls):
        return "", {}
    if previous:
        if (previous[0].metadata or {}).get("commentary_only") and not receipt:
            return "", {}
        seen = {(m.metadata or {}).get("action_stage") for m in previous}
        if receipt and (receipt.error or getattr(receipt.state, "value", "") == "error"):
            if stage == "inspect":
                retry_note = "retry_inspect"
            elif stage == "command" and _stage([receipt]) == "command":
                retry_note = "retry_command"
            stage = "retry"
        elif (stage == "inspect" and receipt and _stage([receipt]) == "change"
              and getattr(receipt.state, "value", "") == "completed"
              and (receipt.metadata or {}).get("ok") is not False):
            stage = "check"
        elif stage not in {"change", "delegate"}:
            return "", {}
        if stage in seen:
            return "", {}
    english = bool(re.search("[A-Za-z]", request) and not re.search(r"[\u3400-\u9fff]", request))
    opening = _opening(stage, request) if not previous else stage
    return _STAGES[retry_note or opening][english], {"action_stage": stage, "action_source": "fallback"}
