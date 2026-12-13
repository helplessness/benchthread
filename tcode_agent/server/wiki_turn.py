"""Collect only host-validated Wiki jobs submitted under one chat turn."""
import asyncio
import uuid
from contextvars import ContextVar
from pathlib import Path

from ..types import Message


turn_jobs = ContextVar("wiki_turn_jobs", default=None)


def register(store, job, *, requested=False):
    scope = turn_jobs.get()
    from ..runtime.async_resume import active_origin
    request = str((active_origin.get() or {}).get("request", "")).casefold()
    if not requested and not any(word in request for word in ("wiki", "维基", "提案")):
        return
    if scope is not None and Path(store.workdir).resolve() == scope[0]:
        scope[1][job["job_id"]] = store


async def receipt(jobs, notify, *, timeout=600, states=None):
    pending = dict(jobs)
    lines = []
    deadline = asyncio.get_running_loop().time() + timeout
    while pending:
        for key, store in list(pending.items()):
            job = await asyncio.to_thread(store.get_job, key)
            status = job["status"]
            doc = job["payload"]["doc_id"]
            if status == "completed":
                pid = job["result"]["proposal_id"]
                proposal = await asyncio.to_thread(store.get_proposal, pid)
                if doc not in proposal["trigger_doc_ids"]:
                    raise ValueError("Wiki 提案来源不匹配")
                pages = proposal["operations"]
                count = sum(len((op.get("page") or {}).get("claims", [])) for op in pages)
                state = "待审核" if proposal["status"] == "pending_review" else proposal["status"]
                lines.append(f"研究 Wiki · {state}：{len(pages)} 项页面修改，{count} 条结论。"
                             f"\n\n论文 `{doc}` · 提案 `{pid}`。请在「研究 Wiki → 待审核」查看。")
                lines.extend(f"- {w}" for w in (proposal.get("validation") or {}).get("warnings", []))
            elif status in {"failed", "cancelled"}:
                lines.append(f"Wiki 任务 `{key}` 未完成：{job['message']}")
            elif asyncio.get_running_loop().time() >= deadline:
                lines.append(f"Wiki 任务 `{key}` 仍在后台运行，请在研究 Wiki 查看进度。")
            else:
                await notify(job)
                continue
            if states is not None:
                states[key] = status
            del pending[key]
        if pending:
            await asyncio.sleep(4)
    return "\n\n".join(lines)


def outcome(states):
    if states and all(v == "completed" for v in states.values()):
        return "completed"
    if states and all(v in {"failed", "cancelled"} for v in states.values()):
        return "failed"
    return "partial"


async def finish_turn(agent, result, *, user_message_id, summary, states):
    """Append the verified receipt without promoting the rest of a mixed request."""
    user = next((m for m in reversed(agent.messages)
                 if m.role == "user" and m.id == user_message_id), None)
    last = (getattr(getattr(agent, "_existing_session", None), "metadata", {}) or {}).get("last_turn") or {}
    if not user or last.get("user_message_id") != user.id:
        last = {}
    if result.role != "assistant" or result.tool_calls:
        result = Message(role="assistant", content="", id=str(uuid.uuid4()))
    if not result.id:
        result.id = str(uuid.uuid4())
    if user and not result.parent_id:
        result.parent_id = user.id
    answer = (result.content or "").strip()
    if summary not in answer:
        result.content = "\n\n".join(filter(None, (answer, summary)))
    result.metadata = {**(result.metadata or {}), "wiki_jobs": states}
    if not answer:
        result.metadata["completion_source"] = "wiki_receipt"
    if agent.messages and agent.messages[-1].id == result.id and agent.messages[-1].role == "assistant":
        agent.messages[-1] = result
    else:
        agent.messages.append(result)

    status = getattr(agent, "_last_outcome_status", "") or last.get("state")
    wiki_status = outcome(states)
    if not status:
        status = wiki_status
    elif status == "completed" and wiki_status != "completed":
        status = "partial" if answer else wiki_status
    previous_extra = last.get("extra") or {}
    validation = dict(getattr(agent, "_last_outcome_validation", None)
                      or previous_extra.get("outcome_validation") or {})
    if status != "completed" and wiki_status != "completed":
        for info in (result.verification, validation):
            if info and (info.get("verification_status") == "VERIFIED" or info.get("verdict") == "pass"):
                info.update(verdict=status, verification_status="PARTIAL" if status == "partial" else "UNVERIFIED")
    agent._last_outcome_status = status
    agent._last_outcome_validation = validation
    turn_id = last.get("turn_id") or getattr(agent, "_active_research_turn_id", "")
    if user and turn_id:
        extra = {**previous_extra, "outcome_status": status,
                 "outcome_validation": validation, "wiki_jobs": states}
        await agent._engine._persist_turn_state(
            turn_id=turn_id, state=status, user_message_id=user.id, final_message_id=result.id,
            extra=extra, clear_active=True,
        )
    return result
