"""Optional, veto-only desktop goal decisions. No planner fallback or raw transcript."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time

import httpx

from ..runtime.fast_decisions import configured_jev, duplicate_free, parse_scores, validate_input
from ..runtime.verification import VerificationCall, _usage
from .corroboration import lost_subject
from .experience import safe_lesson
from .material import SENSITIVE
from .observations import digest

_log = logging.getLogger(__name__)
TIMEOUT = 3.5  # Allows a cold self-hosted decision, bounded across connect and read.
_ERRORS = {"timeout", "unavailable", "quota", "invalid"}
_STATUS = _ERRORS | {"ok", "filtered", "started", "circuit", "cancelled"}
# A noul scores a single proposition. Multi-clause questions with embedded
# exceptions give little separation on the self-hosted vision model.
_QUESTIONS = {
    "recall": {
        "conflict": "The suggested check contradicts the task.",
        "useful": "Following the suggestion helps with this task.",
    },
    "review": {
        "unsupported": "The suggested check is unrelated to the observed task.",
        "transferable": "The suggested check would help with a similar task.",
        "unrelated": "The previously delivered check is irrelevant to the observed actions.",
        "relevant": "The recorded actions demonstrate the previously delivered check.",
    },
}
_RELATED = "The suggested check is directly relevant to this task."
_TOPICS = re.compile(
    r"升序|降序|分组|去重|取整|保留|剔除|逐行|过滤|合并|匹配|排序|汇总|统计|比较|测试|对比|重试|"
    r"回读|读回|新建|写入|最早|最新|时间|日期|数值|条数|空白行|区间|边界|字符|字段|表头|表格|图像|图片|"
    r"\b(?:csv|tsv|jsonl?|group|sort|filter|merge|deduplicate|count|sum|read|write|test|image|date)\b", re.I)
_REASONS = {"conflict", "off_topic", "unsupported", "unrelated", "retained", "abstained"}


def check_receipts(rows):
    if not isinstance(rows, list) or len(rows) > 512:
        raise ValueError
    for row in rows:
        if (not isinstance(row, dict) or row["phase"] not in _QUESTIONS or row["status"] not in _STATUS
                or not all(isinstance(row[k], str) for k in ("version", "key", "service", "fingerprint"))
                or type(row["at"]) not in (int, float) or not math.isfinite(row["at"])
                or type(row["ms"]) is not int or row["ms"] < 0
                or (row["tokens"] is not None and (type(row["tokens"]) is not int or row["tokens"] < 0))
                or (row["cost"] is not None and (type(row["cost"]) not in (int, float)
                    or not math.isfinite(row["cost"]) or row["cost"] < 0))):
            raise ValueError
        if "scores" in row:
            scores = row["scores"]
            if (row.get("reason") not in _REASONS or not isinstance(scores, dict)
                    or not scores.keys() <= _QUESTIONS[row["phase"]].keys() | {"related"}
                    or not all(type(v) is int and 0 <= v <= 1000 for v in scores.values())):
                raise ValueError


def cooling_down(rows, service, now):
    # Circuit skips do not extend the cool-down. A successful probe resets it.
    recent = [r for r in reversed(rows) if r["service"] == service
              and r["status"] not in ("circuit", "cancelled") and 0 <= now - r["at"] < 300]
    if not recent:
        return False
    if recent[0]["status"] == "quota":
        return True
    if recent[0]["status"] == "started" and now - recent[0]["at"] < TIMEOUT + 1:
        return True
    return (len(recent) >= 2 and now - recent[0]["at"] < 60
            and all(row["status"] in _ERRORS for row in recent[:2]))


def summary(rows):
    calls = [r for r in rows if r["status"] != "circuit"]
    return {"calls": len(calls), "skipped": len(rows) - len(calls),
            "recall": sum(r["phase"] == "recall" for r in calls),
            "review": sum(r["phase"] == "review" for r in calls),
            "abstained": sum(r.get("reason") == "abstained" for r in calls),
            "off_topic": sum(r.get("reason") == "off_topic" for r in calls),
            "fallback": sum(r["status"] in _ERRORS for r in calls),
            "filtered": sum(r["status"] == "filtered" for r in calls),
            "tokens": sum(r["tokens"] or 0 for r in calls), "ms": sum(r["ms"] for r in calls),
            "unknown": sum(r["tokens"] is None for r in calls),
            "cost": sum(r["cost"] or 0 for r in calls),
            "unknown_cost": sum(r["cost"] is None for r in calls)}


def _requirements(study):
    goal = study.goal_context["goal"]
    return "\n".join([study.objective, goal.get("criteria", ""), *goal.get("guidance", [])])


def _features(study, target, previous, proposal, outcome, rounds):
    # No excerpts from the user, file contents, args, paths or answers. All
    # free text originates in the same validated, short Chinese check format.
    request = _requirements(study)
    if SENSITIVE.search(request) or study.wiki_page:
        return
    topics = list(dict.fromkeys(t.lower() for t in _TOPICS.findall(request)))[:24]
    state = [f"Task: {target['kind']} {target['operation']} {' '.join(topics)}"]
    for label, lesson in (("Previously delivered check" if outcome else "Suggested check", previous),
                          ("Suggested check", proposal)):
        if lesson:
            if not safe_lesson(lesson):
                return
            state.append(f"{label}: {''.join(lesson['checks'])}")
    if outcome:
        state.append(f"Observed actions: {'; '.join(rounds[-8:])}. Outcome: {outcome}")
    return "\n".join(state)


def _decide(scores):
    """Only explicit opposition or two very low applicability scores can veto."""
    useful = scores.get("useful", scores.get("transferable", 1))
    neutral = scores.get("unrelated", 0) >= .9 and scores.get("relevant", 1) <= .2
    if scores.get("conflict", 0) >= .9 and useful <= .2:
        return True, neutral, "conflict"
    if scores.get("unsupported", 0) >= .9 and useful <= .2:
        return True, neutral, "unsupported"
    if scores.get("related", 1) <= .15 and useful <= .2:
        return True, neutral, "off_topic"
    if neutral:
        return False, True, "unrelated"
    supported = scores.get("useful", scores.get("transferable", scores.get("relevant", 0))) >= .7
    return False, False, "retained" if supported else "abstained"


async def assess(study, session, target, *, previous=None, proposal=None, outcome="", rounds=()):
    """Return (suppress lesson, withhold feedback). Abstain on any uncertainty or outage."""
    ctx = study.goal_context
    if (not ctx or study.shadow or not study.managed or not (previous or proposal)
            or ctx["goal"].get("improvement_mode") != "model"
            or ctx["goal"].get("deadline", 0) - time.time() < TIMEOUT + 1):
        return False, False
    try:
        backend = configured_jev(str(study.library.root), goal_rsi=True)
        if not backend:
            return False, False
        evidence = _features(study, target, previous, proposal, outcome, rounds)
        if not evidence:
            return False, False
        phase = "review" if outcome else "recall"
        questions = dict(_QUESTIONS[phase])
        # Generic format and IO labels cannot disprove a match whose subject
        # is visible only locally. Never add the missing text to the payload.
        projected = evidence.splitlines()[0]
        suggested = proposal if outcome else previous
        if (backend.protocol == "vjev" and suggested and len(set(_TOPICS.findall(projected))) >= 2
                and not lost_subject(suggested, _requirements(study), projected)):
            questions["related"] = _RELATED
        if outcome:
            if not proposal:
                for name in ("unsupported", "transferable"):
                    questions.pop(name)
            if not previous:
                for name in ("unrelated", "relevant"):
                    questions.pop(name)
        validate_input(evidence, questions)
        key = digest([study.library.key, ctx["goal"]["id"], phase])
        service = digest([backend.protocol, backend.model, backend.base_url])
        fingerprint = digest([ctx["binding"], service, evidence, questions])
        decision = await asyncio.to_thread(study.library.reserve_jev, study.state, key, phase, service, fingerprint)
        if decision != "call":
            return decision == "filtered", False
        study.experience["jev_requested"] = phase
        return await _request(study, session, backend, key, phase, evidence, questions)
    except Exception as exc:  # Credentials, optional storage and errors must not affect supervision.
        _log.info("RSI local fallback (%s)", type(exc).__name__)
        return False, False


async def _request(study, session, backend, key, phase, evidence, questions):
    started, status, usage = time.monotonic(), "unavailable", None
    detail = {}
    try:
        async with VerificationCall(backend, session=session, source="rsi_jev", role=phase) as call:
            async with asyncio.timeout(TIMEOUT):
                call.response = await backend.chat(state=evidence, questions=questions)
            usage = call.response.usage
            scores = parse_scores(json.loads(call.response.content, object_pairs_hook=duplicate_free), questions)
        # A strong veto may only remove advice/credit. No new suggestion,
        # promotion, verdict, permission or retry can originate here.
        reject, neutral, reason = _decide(scores)
        detail = {"reason": reason, "scores": {k: round(v * 1000) for k, v in scores.items()}}
        status = "filtered" if reject or neutral else "ok"
        return reject, neutral
    except asyncio.CancelledError:
        status = "cancelled"
        raise
    except (TimeoutError, httpx.TimeoutException):
        status = "timeout"
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in (401, 402, 403, 429):
            status = "quota"
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        usage = usage or getattr(exc, "usage", None)
        status = "invalid"
    finally:
        receipt, known = _usage(usage)
        tokens = receipt["total_tokens"] if known == "complete" else None
        cost = usage.get("cost") if backend.protocol == "openrouter" and isinstance(usage, dict) else None
        await asyncio.to_thread(study.library.finish_jev, study.state, key, status,
                                round((time.monotonic() - started) * 1000), tokens, cost, **detail)
    return False, False
