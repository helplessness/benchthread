"""Extract a proposal in the existing independent review.

The model may *propose* a short lesson, never accept it. Proposals live on the
turn until native validation and persistence have finished. No prior lesson,
rating, match or draft is shown to the independent verifier. A separate
comparison, if eligible, runs only after the goal verdict is committed.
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
from ..runtime.read_material import _workspace_path, partial_read
from ..runtime.verification import _usage
from .corroboration import agreement, applicable, substantive
from .experience import GOAL_PROOF_VERSION, compatible_questions, profile, safe_lesson
from .manager import LearningManager
from .material import SENSITIVE
from .observations import CONTROL, digest, owner_of, receipt_state, unrated_delivery

_log = logging.getLogger(__name__)
# Only ask on a substantial task already going to a standard/strict independent
# verifier. The verifier can abstain. Its criteria, model and caps are unchanged.
_LESSON = (
    "\nFinish the independent verdict first. Complete the same JSON with one final field rsi_lesson. "
    "若证据能定位可纠正的错误，提炼能提前发现该错误的核对方法。{recovery}"
    "写成可用于其他任务的中文问句，保留核对动作。不同任务中可能变化的规则应按当次要求核对，"
    "不预选筛选结果、具体单位、取值或排序方向。不得复述材料、名称、数字、原话、命令或隐私。"
    "scope 取 task 或 general，when 为四至二十四个汉字，checks 为{checks}，"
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
    rounds: tuple[str, ...] = ()
    writes: tuple[str, ...] = ()
    goal_directions: frozenset[int] | None = None
    verification_mode: str = ""
    carried: bool = False

    @property
    def instruction(self):
        extra = ("本轮有工具恢复或写后回读。若通过，请从实际核对过的约束中提炼最容易遗漏的一项。"
                 if self.success_eligible else "直接通过时填 null。")
        if self.rounds:
            # Never pass user strings, tool arguments, assistant summaries or a
            # previous lesson to the verifier as part of the learning prompt.
            path = self.rounds if len(self.rounds) <= 8 else (*self.rounds[:2], "…", *self.rounds[-6:])
            extra = ("本次目标同一版需求的执行记录（仅用于提炼经验，不能作为通过依据）：" + "；".join(path)
                     + "。只选一项容易算错或遗漏的实质约束，写一个独立核对问题。"
                     "优先选择会改变结果数值或归属的条件。尽量用“是否按…核对…？”先写判定依据，再写核对对象。"
                     "保留区分对象的限定词、运算次序和适用条件，不添加同义解释或反例。"
                     "不混入另一项检查、通用格式或文件操作。"
                     "确认文件不存在、新建或回读不算经验。没有独立核对价值时填 null。不要猜测因果。"
                     "情境用纯汉字短语，不含标点。问句仅用汉字、中文逗号或顿号及末尾的问号。"
                     "不提具体主体、工具名、路径、参数、权限或审批。"
                     + ("通过时也可提炼。" if self.success_eligible else "直接通过时填 null。"))
            if self.goal_directions and any((d ^ 1) in self.goal_directions for d in self.goal_directions):
                extra += "若不同对象的规则方向不同，概括如何分别核对各自的条件，不把单一方向推广到其他对象。"
        return _LESSON.format(recovery=extra, checks="只含一个是否问句的数组" if self.rounds else "一至两个不同的是否问句")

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
        if self.goal_directions is not None and not compatible_questions(proposal, self.goal_directions):
            self.proposal = None
            return "incompatible"
        if self.rounds and verdict == "pass" and not all(map(substantive, proposal["checks"])):
            self.proposal = None
            return "ineligible"
        self.proposal = proposal
        self.carried = False
        return "accepted"

    async def account(self, response, started, decision):
        # This is the entire SHARED call and is already in verification_usage.
        # It must never be added a second time to session totals.
        try:
            usage, status = _usage(getattr(response, "usage", None))
            receipt = {"key": uuid.uuid4().hex, "ms": max(0, round((time.monotonic()-started) * 1000)),
                       "tokens": usage.get("total_tokens") if status == "complete" else None, "decision": decision}
            if decision == "incompatible":
                # Keep the on-disk enum readable by earlier clients. Never save the rejected question.
                receipt.update(decision="rejected", direction_conflict=True)
            await asyncio.to_thread(self.library.record_shared_review, self.state, receipt)
        except Exception as exc:  # noqa: BLE001 - optional receipt never fails a native verification
            _log.info("RSI shared review detail unavailable (%s)", type(exc).__name__)


def _goal_history(history, study, live):
    """Return only the contiguous, ordered suffix sealed for this goal and its current inputs.

    Model-visible history can be compacted. Use the same preserved transcript as
    the supervisor, but never cross a new request, a changed version, consent or
    a round without a host binding (including old, pre-upgrade continuations).
    """
    ctx = study.goal_context
    runs = live.get("run_ids", [])
    if not runs or runs[-1] != ctx["run_id"] or len(set(runs)) != len(runs):
        return []
    index, start = len(runs) - 1, len(history)
    for pos in range(len(history) - 1, -1, -1):
        msg = history[pos]
        if msg.role != "user":
            continue
        meta = msg.metadata or {}
        if (index < 0 or meta.get("internal") is not True or meta.get("purpose") != "goal_continuation"
                or meta.get("goal_id") != live["id"] or meta.get("goal_round_id") != runs[index]
                or meta.get("goal_revision") != live.get("revision", 1)
                or meta.get("goal_guidance_version") != live.get("guidance_version", 0)
                or meta.get("goal_rsi_binding") != ctx["binding"] or not msg.id
                or meta.get("superseded_by_guidance") or meta.get("turn_interruption")):
            break
        if index == len(runs) - 1:
            if not study.start and meta.get("goal_rsi_repair") is True:
                study.start = msg.id
            if msg.id != study.start:
                return []
        start = pos
        index -= 1
    return history[start:]


def _trace(messages, ledger, root=None, *, rounds=None, write_proofs=None, goal=None):
    """Fingerprint actual observations, not path, prompt, model prose or timestamps."""
    receipts = {e.call_id: e for e in ledger.entries if e.call_id}
    seen = set()
    sources, reads, other = [], set(), set()
    failed, completed = set(), set()
    writes = set()
    delivery_reads = None
    run = ""
    recovered = readback = corrected = False
    for message in messages:
        if rounds is not None and message.role == "user":
            run = (message.metadata or {}).get("goal_round_id")
            correction = bool(rounds and (message.metadata or {}).get("goal_rsi_repair"))
            corrected |= correction
            rounds.append({"验收后修正"} if correction else set())
        if message.role != "tool":
            continue
        for call in message.tool_calls or []:
            step = rounds[-1] if rounds else set()
            name = call.tool_name
            if name in ("glob", "list", "skill", "goal_checkpoint", "todowrite", "todoread", "capability_catalog"):
                if receipt_state(call) in ("deferred", "skipped"):
                    return None
                continue
            if name in CONTROL or name.startswith("mcp_job-protocol-mcp_"):
                return None
            if not call.call_id or call.call_id in seen:
                return None
            seen.add(call.call_id)
            state = receipt_state(call)
            if state in ("skipped", "deferred"):
                return None
            supplied = (call.arguments or {}).get("filePath")
            meta = call.metadata or {}
            path = Path(supplied) if isinstance(supplied, str) and supplied else None
            if path and root is not None:
                path = _workspace_path(root, path, meta)
            action = (name, path)
            if state == "error":
                if goal and name == "read" and path in writes:
                    return None  # A failed readback cannot corroborate the delivery.
                if rounds is not None and name == "read" and meta.get("read_error_kind") == "not_found":
                    step.add("文件不存在")
                    if path:
                        failed.add(action)
                    continue
                failed.add(action)
                step.add("工具失败")
                continue
            item = receipts.get(call.call_id)
            if not item or item.status != "completed" or state != "completed" or not item.content_hash:
                return None
            text = str(call.output or message.content or "")
            if (len(text) > 65536 or SENSITIVE.search(text)
                    or scan_prompt_text(text, source="learning:trace").blocked):
                return None
            if name == "read" and partial_read(call):
                # A later spot check must neither erase the original full
                # receipt nor turn it into a different learning sample. Only
                # the goal verifier can prove this receipt is redundant.
                if not (goal and rounds is not None and root and path and text == message.content):
                    return None
                if delivery_reads is None:
                    from ..runtime.goal_evidence import _requested_reads

                    delivery_reads = _requested_reads(goal, messages, root, file_delivery=True)
                if not delivery_reads or call.call_id in delivery_reads:
                    return None
                continue
            sources.append(text[:4096])
            completed.add(name)
            if action in failed:
                recovered = True
                step.add("重试成功")
                failed.remove(action)
            if name in ("write", "edit", "multiedit", "apply_patch"):
                failed.discard(("read", path))
                writes.add(path)
                if write_proofs is not None:
                    write_proofs.append(digest([run, name, call.call_id]))
                step.add("写入")
            elif name == "read":
                if meta.get("external_directory"):
                    return None
                if path and path in writes:
                    readback = True
                    step.add("写后回读")
                elif not writes or (rounds is not None and path and None not in writes):
                    step.add("读取")
                    reads.add(item.content_hash)
            elif not writes:
                step.add("工具完成")
                other.add(item.content_hash)
    # A renamed file, different prompt, duplicate read or different order is
    # still one sample. Writes, assistant prose and read-back are not inputs.
    evidence = reads or other
    if not evidence or not completed:
        return None
    return digest(sorted(evidence)), bool(recovered or readback or corrected), tuple(sources), len(completed)


async def prepare(study, session, ledger, messages, candidate, contract, settings, *, goal_history=None):
    """Called at the native gate for chat, or the authoritative gate for a goal."""
    if (not study or not study.managed or study.shadow or not session
            or not settings.get("enabled") or settings.get("mode") not in ("standard", "strict")):
        return
    try:
        if (session.id != study.session_id or owner_of(session) != study.owner
                or not study.library.current(study.state) or ledger.applied_user_guidance):
            return
        config = LearningManager._config(session.workdir, live=True)
        if not config.enabled or not config.adaptive_enabled or not config.reflection_enabled:
            return
        rounds = live = None
        if study.goal_context:
            from ..server.goal_improvement import matches
            from ..server.goal_mode import waiting_state

            ctx = study.goal_context
            live = session.metadata.get("goal_mode")
            if (not matches(live, ctx["goal"], ctx["run_id"]) or waiting_state(session)
                    or live.get("deadline", 0) <= time.time() or live.get("rsi_revision") != study.state["rsi_revision"]):
                return
            if goal_history is not None:
                messages = _goal_history(goal_history, study, live)
                rounds = []
        if not study.start:
            return
        target = profile(study)
        if not target or not candidate or SENSITIVE.search(candidate):
            return
        writes = []
        trace = _trace(messages, ledger, study.library.root, rounds=rounds, write_proofs=writes, goal=live)
        if not trace:
            return
        sample, recovered, sources, tools = trace
        previous = study.experience.get("review")
        first_round = len(live["run_ids"]) - len(rounds) + 1 if rounds else 1
        review = Review(study.library, study.state, sample, hashlib.sha256(candidate.encode()).hexdigest(),
                        contract.contract_id, contract.version, recovered,
                        (*sources, study.objective, candidate), tools, writes=tuple(writes),
                        verification_mode=settings["mode"],
                        goal_directions=frozenset(target["directions"]) if study.goal_context else None,
                        rounds=tuple(f"第{i}轮" + ("、".join(sorted(tags)) or "无工具证据")
                                     for i, tags in enumerate(rounds or (), first_round)))
        # A corrected delivery can teach us without counting the superseded
        # draft as a failed task. Never transfer this across a changed contract.
        if (previous and previous.proposal and previous.verdict == "repair"
                and previous.contract_id == contract.contract_id and previous.contract_version == contract.version
                and previous.sample == sample and previous.candidate != review.candidate):
            review.proposal = previous.proposal
            review.carried = True
        study.experience.update(target=target, review=review)
        ledger.learning_review = review
    except Exception as exc:  # noqa: BLE001 - keep the independent verifier available
        _log.info("RSI review skipped (%s)", type(exc).__name__)


def bound_writes(review, saved):
    """Match the provider's write request(s) to the completed tools, independently of the lesson."""
    validation = saved["validation"]
    trial = saved.get("improvement_trial") or {}
    first = trial.get("round")
    end = len(saved.get("run_ids", []))
    if (not review or getattr(review, "carried", False) or not review.writes or unrated_delivery(validation)
            or list(review.writes) != trial.get("write_proofs")
            or type(first) is not int or not 1 <= first <= end
            or end - first >= len(review.rounds)
            or validation.get("content_check") != "matched"):
        return False
    after = review.rounds[first - end - 1:]
    return (any("写入" in item for item in after) and any("写后回读" in item for item in after)
            and not any("验收后修正" in item or "工具失败" in item for item in after))


def _corroborated(review, saved, lesson, origin):
    """The blind reviewer must independently identify the same check.

    A delivered hint plus a completed goal is not evidence it was useful.
    The review does not see the hint. A corrected draft or a later unrelated
    failure cannot be credited to the earlier suggestion either.
    """
    if not review.proposal or not bound_writes(review, saved):
        return ""
    return agreement(lesson, review.proposal, origin, saved.get("objective", ""))


def _verified_delivery(goal):
    """A usable reminder is not necessarily a verified source of positive feedback."""
    validation = goal.get("validation") or {}
    return (goal.get("status") == "completed" and bool(goal.get("validation_message_id"))
            and validation.get("validator") == "semantic" and validation.get("verdict") == "pass"
            and validation.get("content_check") == "matched" and not validation.get("superseded")
            and not validation.get("unsupported_claims") and not unrated_delivery(validation))


async def commit(study, outcome, *, entry=None, saved=None, provider=None):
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
        if (not saved.get("validation_message_id") or validation.get("superseded") or unrated_delivery(validation)
                or validation.get("validator") != "semantic" or saved.get("waiting_questions")
                or saved.get("review_wait_started_at") is not None
                or saved.get("run_ids", [])[-1:] != [study.goal_context["run_id"]]):
            return
        trial = saved.get("improvement_trial") or {}
        if (outcome == "verified" and (study.experience["target"]["kind"] == "artifact"
                                       or any("写入" in item for item in review.rounds))
                and validation.get("content_check") != "matched"):
            return  # No successful artifact lesson from procedural receipts alone.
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
    proposal = review.proposal
    corroboration = ""
    if saved:
        from ..server.goal_improvement import _binding
        from ..session.manager import SessionManager
        from . import equivalence
        from .jev import assess

        async def bound_session():
            session = await SessionManager.get(study.session_id, **study.owner)
            live = (session.metadata or {}).get("goal_mode") if session else None
            if (live and not SessionManager.is_archived_session(session) and owner_of(session) == study.owner
                    and Path(session.workdir).resolve() == study.library.root
                    and _goal_proof(live) == _goal_proof(saved)
                    and live.get("improvement_trial") == saved.get("improvement_trial")
                    and live.get("improvement_mode") == saved.get("improvement_mode")
                    and live.get("rsi_revision") == saved.get("rsi_revision")
                    and _binding(study, live) == study.goal_context["binding"]):
                return session

        session = await bound_session()
        if not session:
            return
        previous = None
        if proposal and not compatible_questions(proposal, set(study.experience["target"]["directions"])):
            return
        if trial.get("experience_id"):
            selected = [r for r in study.state.get("experience", []) if r["id"] == trial["experience_id"]]
            source = {}
            applied = await verified_match(study, selected, source=source)
            if not applied:
                return
            # A chat reflection can supply a hint but has no sealed goal
            # requirements. Even verbatim agreement cannot rate it here.
            if (source and source["conditions"] == _conditions(saved)
                    and (outcome != "verified" or source["verified"] and _verified_delivery(saved))):
                corroboration = _corroborated(review, saved, applied["lesson"], source["objective"])
                if (not corroboration and outcome == "verified" and proposal and bound_writes(review, saved)
                        and await equivalence.assess(study, session, review, saved, applied, source["objective"],
                                                     provider, [study.session_id, _goal_proof(saved)])):
                    corroboration = "semantic"
            if corroboration:
                previous = applied["lesson"]
            else:
                trial = {}  # Keep the supervisor's outcome, with no vote on the hint.
        if not proposal and not previous:
            return
        veto, neutral = await assess(study, session, study.experience["target"], previous=previous,
                                     proposal=proposal, outcome=outcome, rounds=review.rounds)
        if not await bound_session() or (previous and not await verified_match(study, selected)):
            return
        if veto:
            proposal = None
        if neutral or veto:
            # Keep the native outcome receipt, without assigning a vote to the hint.
            trial = {}
        if not proposal and not trial.get("experience_id"):
            return
    row = await asyncio.to_thread(
        study.library.learn, study.state, target=study.experience["target"], sample=review.sample,
        outcome=outcome, proposal=proposal, key=trial.get("key", ""), binding=trial.get("binding", ""),
        reflection_id=entry.id if entry else "",
        goal_ref=[study.session_id, _goal_proof(saved)] if saved else None,
        corroboration=corroboration if trial.get("experience_id") else "",
    )
    if row:
        await asyncio.to_thread(LearningManager.sync_experience_draft, study, row, config)


def _goal_proof(goal):
    fields = ("id", "objective", "criteria", "guidance", "status", "revision", "guidance_version",
              "validation_message_id", "validation", "run_ids")
    return GOAL_PROOF_VERSION + ":" + digest([goal.get(k) for k in fields])


def _conditions(goal):
    return goal.get("criteria") or "", goal.get("guidance") or []


async def verified_match(study, candidates, *, source=None):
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
            objective = current.metadata["goal_mode"].get("objective", "")
            if study.goal_context and not applicable(row["lesson"], objective, study.objective):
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
        if source is not None and row["goal_ref"]:
            source["objective"] = objective
            source["conditions"] = _conditions(current.metadata["goal_mode"])
            source["verified"] = row["origin"] == "verified" and _verified_delivery(current.metadata["goal_mode"])
        return row
    return None
