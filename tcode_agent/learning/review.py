"""Reuse an existing independent review without a second provider request.

The model may *propose* a short lesson, never accept it. Proposals live on the
turn until native validation and persistence have finished. No prior lesson,
rating, match or draft is shown to the independent verifier.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from ..prompt.security import scan_prompt_text
from ..runtime.read_material import _workspace_path
from ..runtime.verification import _usage
from .experience import profile, safe_lesson
from .manager import LearningManager
from .observations import CONTROL, digest, owner_of, receipt_state
from .material import SENSITIVE

_log = logging.getLogger(__name__)
# Only ask on a substantial task already going to a standard/strict independent
# verifier. The verifier can abstain. Its criteria, model and caps are unchanged.
_LESSON = (
    "\nFinish the independent verdict first. Complete the same JSON with one final field rsi_lesson. "
    "若证据能定位可纠正的错误，提炼能提前发现该错误的核对方法。{recovery}"
    "写成可用于其他任务的中文问句，保留核对动作。不同任务中可能变化的规则应按当次要求核对，"
    "不预选筛选结果、具体单位、取值或排序方向。不得复述材料、名称、数字、原话、命令或隐私。"
    "scope 取 task 或 general，when 为四至二十四个汉字，checks 为一至两个不同的是否问句，"
    "每句七至四十八个汉字，末尾加中文问号。无具体经验、证据不足或外部故障时填 null。"
    "不得改变验收结论。\n"
)
_SHAPE = ',"rsi_lesson":{"scope":"task","when":"适用情境","checks":["可复用的核对问题是否成立？"]}'


@dataclass
class Review:
    library: object
    state: dict
    sample: str
    candidate: str
    contract_id: str
    contract_version: int
    success_eligible: bool
    sources: tuple[str, ...]
    tools: int
    proposal: dict | None = None
    verdict: str = ""

    @property
    def instruction(self):
        extra = ("本轮有工具恢复或写后回读。若通过，请从实际核对过的约束中提炼最容易遗漏的一项。"
                 if self.success_eligible else "直接通过时填 null。")
        return _LESSON.format(recovery=extra)

    @property
    def example_field(self):
        return _SHAPE

    def observe(self, parsed, verdict, confidence):
        """Do not leak the extra field into ordinary validation, logs or stored answers."""
        # A weak final review cannot validate an earlier repair or rate a recalled lesson.
        self.verdict = verdict if confidence >= .65 else ""
        proposal = parsed.get("rsi_lesson")
        if "rsi_lesson" not in parsed:
            return "omitted"
        if proposal is None:
            return "declined"
        if (self.verdict not in ("pass", "repair", "partial")
                or (verdict == "pass" and not self.success_eligible)):
            return "ineligible"
        if not safe_lesson(proposal):
            return "rejected"
        # Do not memorise a quoted answer, rewritten prompt or embedded instruction.
        text = "".join(proposal["checks"])
        if (proposal["when"] == "适用情境" or "可复用的核对问题" in text
                or any(q.rstrip("？") in source for q in proposal["checks"] for source in self.sources)):
            return "rejected"
        self.proposal = proposal
        return "accepted"

    async def account(self, response, started, decision):
        # This is the entire SHARED call and is already in verification_usage.
        # It must never be added a second time to session totals.
        try:
            usage, status = _usage(getattr(response, "usage", None))
            receipt = {"key": uuid.uuid4().hex, "ms": max(0, round((time.monotonic()-started) * 1000)),
                       "tokens": usage.get("total_tokens") if status == "complete" else None, "decision": decision}
            await asyncio.to_thread(self.library.record_shared_review, self.state, receipt)
        except Exception as exc:  # noqa: BLE001 - optional receipt never fails a native verification
            _log.info("RSI shared review detail unavailable (%s)", type(exc).__name__)


def _trace(messages, ledger, root=None):
    """Fingerprint actual observations, not path, prompt, model prose or timestamps."""
    receipts = {e.call_id: e for e in ledger.entries if e.call_id}
    sources, reads, other = [], set(), set()
    failed, completed = set(), set()
    writes = set()
    recovered = readback = False
    for message in messages:
        if message.role != "tool":
            continue
        for call in message.tool_calls or []:
            name = call.tool_name
            if name in ("glob", "list", "skill", "goal_checkpoint", "todowrite", "todoread", "capability_catalog"):
                if receipt_state(call) in ("deferred", "skipped"):
                    return None
                continue
            if name in CONTROL or name.startswith("mcp_job-protocol-mcp_"):
                return None
            state = receipt_state(call)
            if state in ("skipped", "deferred"):
                return None
            if state == "error":
                failed.add(name)
                continue
            item = receipts.get(call.call_id)
            if not item or item.status != "completed" or state != "completed" or not item.content_hash:
                return None
            text = str(call.output or message.content or "")
            if (len(text) > 65536 or SENSITIVE.search(text)
                    or scan_prompt_text(text, source="learning:trace").blocked):
                return None
            sources.append(text[:4096])
            completed.add(name)
            recovered |= name in failed
            supplied = (call.arguments or {}).get("filePath")
            meta = call.metadata or {}
            path = Path(supplied) if isinstance(supplied, str) and supplied else None
            if path and root is not None:
                path = _workspace_path(root, path, meta)
            if name in ("write", "edit", "multiedit", "apply_patch"):
                writes.add(path)
            elif name == "read":
                if (getattr(call, "truncated", False) or any(meta.get(k) for k in (
                        "external_directory", "prefixOmitted", "hasMore", "truncated", "lineLimitTruncated", "columnOffset"))):
                    return None
                if writes:
                    readback |= bool(path and path in writes)
                else:
                    reads.add(item.content_hash)
            elif not writes:
                other.add(item.content_hash)
    # A renamed file, different prompt, duplicate read or different order is
    # still one sample. Writes, assistant prose and read-back are not inputs.
    evidence = reads or other
    if not evidence or not completed:
        return None
    return digest(sorted(evidence)), bool(recovered or readback), tuple(sources), len(completed)


async def prepare(study, session, ledger, messages, candidate, contract, settings):
    """Called at the native gate for chat, or the authoritative gate for a goal."""
    if (not study or not study.managed or study.shadow or not study.start or not session
            or not settings.get("enabled") or settings.get("mode") not in ("standard", "strict")):
        return
    try:
        if (session.id != study.session_id or owner_of(session) != study.owner
                or not study.library.current(study.state) or ledger.applied_user_guidance):
            return
        config = LearningManager._config(session.workdir, live=True)
        if not config.enabled or not config.adaptive_enabled or not config.reflection_enabled:
            return
        if study.goal_context:
            from ..server.goal_improvement import matches
            from ..server.goal_mode import waiting_state

            ctx = study.goal_context
            live = session.metadata.get("goal_mode")
            if (not matches(live, ctx["goal"], ctx["run_id"]) or waiting_state(session)
                    or live.get("deadline", 0) <= time.time() or live.get("rsi_revision") != study.state["rsi_revision"]):
                return
        target = profile(study)
        if not target or not candidate or SENSITIVE.search(candidate):
            return
        trace = _trace(messages, ledger, study.library.root)
        if not trace:
            return
        sample, recovered, sources, tools = trace
        previous = study.experience.get("review")
        review = Review(study.library, study.state, sample, hashlib.sha256(candidate.encode()).hexdigest(),
                        contract.contract_id, contract.version, recovered,
                        (*sources, study.objective, candidate), tools)
        # A corrected delivery can teach us without counting the superseded
        # draft as a failed task. Never transfer this across a changed contract.
        if (previous and previous.proposal and previous.verdict == "repair"
                and previous.contract_id == contract.contract_id and previous.contract_version == contract.version
                and previous.sample == sample and previous.candidate != review.candidate):
            review.proposal = previous.proposal
        study.experience.update(target=target, review=review)
        ledger.learning_review = review
    except Exception as exc:  # noqa: BLE001 - keep the independent verifier available
        _log.info("RSI review skipped (%s)", type(exc).__name__)


async def commit(study, outcome, *, entry=None, saved=None):
    """Link a proposed change to the committed chat or goal, never a provisional answer."""
    review = study.experience.get("review")
    if not review or review.verdict not in ("pass", "repair", "partial"):
        return
    if entry:
        ref = entry.verification_ref
        if (ref.get("content_sha256") != review.candidate or ref.get("contract_id") != review.contract_id
                or ref.get("contract_version") != review.contract_version or not review.contract_id
                or entry.verification.get("superseded") or entry.source_kind != "turn_complete"):
            return
        trial = study.trial
    elif saved:
        validation = saved.get("validation") or {}
        if (not saved.get("validation_message_id") or validation.get("superseded")
                or validation.get("validator") != "semantic" or saved.get("waiting_questions")
                or saved.get("review_wait_started_at") is not None
                or saved.get("run_ids", [])[-1:] != [study.goal_context["run_id"]]):
            return
        trial = saved.get("improvement_trial") or {}
    else:
        return
    if (outcome == "verified") != (review.verdict == "pass"):
        return
    if trial and trial.get("key") and trial.get("state") != "adopted":
        return
    if not review.proposal and not trial.get("experience_id"):
        return
    config = LearningManager._config(str(study.library.root), live=True)
    if not config.enabled or not config.adaptive_enabled or not config.reflection_enabled:
        return
    row = await asyncio.to_thread(
        study.library.learn, study.state, target=study.experience["target"], sample=review.sample,
        outcome=outcome, proposal=review.proposal, key=trial.get("key", ""), binding=trial.get("binding", ""),
        reflection_id=entry.id if entry else "",
        goal_ref=[study.session_id, _goal_proof(saved)] if saved else None,
    )
    if row:
        await asyncio.to_thread(LearningManager.sync_experience_draft, study, row, config)


def _goal_proof(goal):
    return digest([goal.get(k) for k in ("id", "status", "revision", "guidance_version",
                                         "validation_message_id", "validation", "run_ids")])


async def verified_match(study, candidates):
    """Use a single owner-scoped reflection snapshot for this request only."""
    from ..session.manager import SessionManager

    labels = None
    for row in candidates:
        if not row["origin_ref"] and not row["goal_ref"]:
            continue
        if row["goal_ref"]:
            sid, proof = row["goal_ref"]
            current = await SessionManager.get(sid, **study.owner)
            if (not current or SessionManager.is_archived_session(current) or owner_of(current) != study.owner
                    or Path(current.workdir).resolve() != study.library.root
                    or _goal_proof(current.metadata.get("goal_mode") or {}) != proof):
                continue
        if row["origin_ref"] or row["refs"]:
            if labels is None:
                entries = await asyncio.to_thread(LearningManager._load_reflections, str(study.library.root),
                                                  review_owner=study.owner)
                labels = {entry.id: entry.learning_status for entry in entries
                          if (entry.scope_kind, entry.scope_key) == study.scope
                          and not entry.verification.get("superseded")}
            origin = "success" if row["origin"] == "verified" else "failed"
            if row["origin_ref"] and labels.get(row["origin_ref"]) != origin:
                continue
            if any(labels.get(ref) != "success" for ref in row["refs"]):
                continue
        return row
    return None
