"""Collect only host-validated Wiki jobs submitted under one chat turn."""
import asyncio
import logging
import uuid
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable

from ..types import Message


@dataclass
class WikiTurn:
    root: Path
    jobs: dict
    notify: Callable[[dict], Awaitable[None]]
    document_jobs: dict[str, str] = field(default_factory=dict)
    locks: dict[str, asyncio.Lock] = field(default_factory=dict)


turn_jobs: ContextVar[WikiTurn | None] = ContextVar("wiki_turn_jobs", default=None)


async def submit_document(store, doc_id, actor, config, *, requested=False):
    """Coalesce auto-ingest and explicit compile within this chat turn only."""
    from .wiki_api import schedule_document_compile

    scope = turn_jobs.get()
    if scope is None or Path(store.workdir).resolve() != scope.root:
        return await schedule_document_compile(store, doc_id, actor, config)
    async with scope.locks.setdefault(doc_id, asyncio.Lock()):
        key = scope.document_jobs.get(doc_id)
        if key:
            job = await asyncio.to_thread(store.get_job, key)
        else:
            job = await schedule_document_compile(store, doc_id, actor, config)
            scope.document_jobs[doc_id] = job["job_id"]
        await register(store, job, requested=requested)
        return job


async def register(store, job, *, requested=False):
    scope = turn_jobs.get()
    from ..runtime.async_resume import active_origin
    request = str((active_origin.get() or {}).get("request", "")).casefold()
    if not requested and not any(word in request for word in ("wiki", "维基", "提案")):
        return
    if scope is None or Path(store.workdir).resolve() != scope.root:
        return
    if job["job_id"] in scope.jobs:
        return
    scope.jobs[job["job_id"]] = store
    # The delegated worker may spend minutes preparing its own response before
    # the parent reaches receipt(). Let an open inbox discover the job now.
    if job.get("status") in {"queued", "running"}:
        try:
            await scope.notify(job)
        except Exception:
            # A disconnect does not undo submission. Don't trigger a retry.
            logging.getLogger(__name__).warning("Wiki progress notification failed", exc_info=True)


async def receipt(jobs, notify, *, timeout=600, states=None, review_targets=None, compact=False):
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
                if review_targets is not None and proposal["status"] == "pending_review":
                    review_targets[key] = pid
                pages = proposal["operations"]
                review = (proposal.get("review_model") or {}).get("operations")
                if review is not None and len(review) == len(pages):
                    count = sum(len(op.get("claim_changes", [])) for op in review)
                    label = "结论变更"
                else:
                    count = sum(len((op.get("page") or {}).get("claims", [])) for op in pages)
                    label = "结论"
                state = "待审核" if proposal["status"] == "pending_review" else proposal["status"]
                title = f"研究 Wiki · {state}：{len(pages)} 项页面修改，{count} 条{label}。"
                if incomplete := ((job.get("result") or {}).get("coverage") or {}).get("incomplete_chunks"):
                    title += f"有 {incomplete} 个片段未完成，可在提案中补抽。"
                warnings = (proposal.get("validation") or {}).get("warnings", [])
                if compact and proposal["status"] == "pending_review":
                    if warnings:
                        title += f"请查看提案中的 {len(warnings)} 项审核提示。"
                    lines.append(title)
                else:
                    lines.append(f"{title}\n\n论文 `{doc}` · 提案 `{pid}`。")
                    lines.extend(f"- {w}" for w in warnings)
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


async def finish_turn(agent, result, *, user_message_id, summary, states, review_targets=None):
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
        # The agent may have composed its response before the job finished.
        # Preserve independent work but distinguish it from the final receipt.
        heading = "**Wiki 最终回执**（任务状态以此为准）" if answer and summary else ""
        result.content = "\n\n".join(filter(None, (answer, heading, summary)))
    result.metadata = {**(result.metadata or {}), "wiki_jobs": states}
    result.metadata.pop("wiki_review_targets", None)
    if review_targets:
        result.metadata["wiki_review_targets"] = review_targets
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
