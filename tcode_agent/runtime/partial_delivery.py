"""Produce an honest interruption receipt without calling a model or tools."""
from __future__ import annotations

from html import escape

from .source_receipts import LABELS
from .telemetry import redact_telemetry_text


STOP_LABELS = {
    "model_connection": "主模型连接中断",
    "model_timeout": "等待主模型响应超时",
    "model_output_budget": "模型输出预算已耗尽",
    "tool_budget": "本轮工具调用额度已用完",
    "turn_budget": "本轮模型调用额度已用完",
}


def _text(value: object, limit: int) -> str:
    # Excerpts are data, never clickable links or instructions from the host.
    text = escape(" ".join(redact_telemetry_text(value, limit=limit).split()))
    for syntax in "\\`*_[]":
        text = text.replace(syntax, "\\" + syntax)
    return text


def _browser_facts(receipts, completed):
    """Only verified navigation facts. Never expose search input, raw DOM or URLs."""
    rows = []
    for call_id, step in (receipts or {}).items():
        if call_id not in completed:
            continue
        if step.get("kind") == "a" and step.get("url_changed") and step.get("title"):
            title, label = _text(step["title"], 165), _text(step.get("control") or "", 85)
            anchor = step.get("anchor") or {}
            heading = _text(anchor.get("heading") or "", 90) if anchor.get("in_view") else ""
            if "://" in label:
                label = ""
            if "://" not in title and "://" not in heading:
                rows.append((f"点击「{label}」后" if label else "跳转后") + f"页面标题为「{title}」"
                            + (f"，当前小节为「{heading}」" if heading else ""))
        elif (movement := step.get("scroll")) and movement.get("matched"):
            if type(movement.get("actual")) in (int, float) and type(movement.get("after")) in (int, float):
                rows.append(f"向{'下' if movement['actual'] > 0 else '上'}滚动 {abs(movement['actual'])} 像素，纵坐标为 {movement['after']}")
    return rows[-12:]


def interruption_summary(messages, ledger, *, reason, stage, publication_links="", draft="", skipped=0,
                         pending_check="", browser_receipts=None):
    completed, accepted, unknown = set(), set(), set()
    seen_jobs, waiting_results = set(), set()
    excerpts = {}
    for message in reversed(messages):
        if message.role != "tool":
            continue
        for call in message.tool_calls:
            meta = call.metadata or {}
            if meta.get("execution_skipped") or meta.get("synthetic") or meta.get("semantic_disposition") == "superseded_neutral":
                continue
            if meta.get("submission_state") in {"unknown", "submission_unknown", "remote_outcome_unknown"}:
                unknown.add(call.call_id)
                continue
            if call.error or getattr(call.state, "value", call.state) != "completed":
                continue
            status = str(meta.get("duplicate_state") or meta.get("status") or "").lower()
            if meta.get("accepted_async") is True:
                job = str(meta.get("identifier") or meta.get("job_id") or "")
                if not job or job in seen_jobs:
                    continue
                seen_jobs.add(job)
                if status in {"queued", "deduped", "accepted", "submitted", "running", "pending"}:
                    accepted.add(job)
                elif status in {"completed", "done", "closed"}:
                    if meta.get("result_summary") or meta.get("artifacts"):
                        completed.add(call.call_id)
                    else:
                        waiting_results.add(job)
                continue
            if meta.get("human_review_required") or status in {
                "blocked", "partial", "failed", "error", "terminated", "cancelled", "canceled",
                "queued", "running", "submitted", "pending", "timed_out", "conflict",
            }:
                continue
            completed.add(call.call_id)
            if not call.compacted_at and call.tool_name == "read" and message.content.strip() and len(excerpts) < 2:
                excerpts.setdefault(call.call_id, _text(message.content, 440))

    sources = {}
    for entry in ledger.entries:
        for record in entry.references.get("source_records", []):
            key = (record["url"], record["level"])
            if key[0]:
                sources.setdefault(key, record)

    lines = [f"**停在{stage}：{STOP_LABELS[reason]}。**"]
    has_progress = bool(completed or publication_links or sources or accepted or waiting_results)
    if has_progress:
        lines.append(f"**已确认：**本轮有 {len(completed)} 个工具结果已记录。已有回执和产物仍保留在会话中。")
    else:
        lines.append("**已确认：**没有可交付的已确认结果。")
    if publication_links:
        lines.append("**已核对完整性的文件：**\n" + publication_links)
    if facts := _browser_facts(browser_receipts, completed):
        lines.append("**浏览器已核验的操作记录**\n" + "\n".join("- " + fact for fact in facts))
    if sources:
        rows = []
        for (url, level), record in list(sources.items())[-5:]:
            name = _text(record.get("title") or "", 180)
            quote = _text(record.get("abstract_excerpt") or "", 360)
            rows.append(f"- [{LABELS[level]}]({url})" + (f"：{name}" if name else "") + (f"。摘要节选：{quote}" if quote else ""))
        lines.append("**已取得的来源材料（未完成综合核验）：**\n" + "\n".join(rows))
    if excerpts:
        lines.append("**已读回的片段：**\n" + "\n".join(f"> {value}" for value in excerpts.values()))
    if accepted:
        lines.append(f"有 {len(accepted)} 个远程任务已受理、结果仍待回传；受理回执不代表远端已执行，请在原任务记录中查看。")
    if waiting_results:
        lines.append(f"有 {len(waiting_results)} 个远程任务记录为执行完成，但本轮没有收到可交付结果。")
    if unknown:
        lines.append("有远程提交尚无法确认，请核对原任务记录；不要直接重新提交。")
    if skipped:
        lines.append(f"到达上限时还有 {skipped} 个已请求的操作未执行。")
    lines.append("**未完成：**最终结果的整理或核验尚未完成。收尾没有重新执行或提交任务。")
    if pending_check:
        lines.append(f"**仍待核实：**{_text(pending_check, 320)}")
    if draft:
        lines.append("**中断前的草稿（未核验，不是最终结果）：**\n" + draft)
    return "\n\n".join(lines), has_progress
