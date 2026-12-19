"""Account-scoped advice for native goal rounds. No separate planning calls."""

from __future__ import annotations

import asyncio
import logging
import time

from ..learning.manager import LearningManager
from ..learning.observations import digest, unrated_delivery
from ..learning.runtime import start_study
from ..session.manager import SessionManager
from .goal_research import input_revision

_log = logging.getLogger(__name__)


async def initial_mode(session, requested):
    """New goals inherit the account setting. An explicit off always wins."""
    from fastapi import HTTPException

    from ..learning.library import Library, tested_release

    if requested == "off":
        return {}
    preference = await asyncio.to_thread(Library(session).preference)
    if not preference["revision"] or preference["mode"] == "off":
        if requested:
            raise HTTPException(409, "请先在设置中开启 RSI 自我改进")
        return {}
    if not _enabled(session):
        if requested:
            raise HTTPException(409, "请先开启本地经验学习和自适应提示")
        return {}
    if preference["release"] != tested_release()[0]:
        if requested:
            raise HTTPException(409, "请先在设置中开启 RSI 自我改进")
        return {}
    mode = "local" if requested == "local" or preference["mode"] == "observe" else "model"
    return {"improvement_mode": mode, "rsi_revision": preference["revision"],
            "rsi_mode": preference["mode"]}


def _enabled(session):
    config = LearningManager._config(session.workdir, live=True)
    return config.enabled and config.adaptive_enabled


def matches(current, goal, run_id):
    return (current and current.get("id") == goal["id"] and current.get("status") == "running"
            and current.get("run_ids", [])[-1:] == [run_id]
            and current.get("revision", 1) == goal.get("revision", 1)
            and current.get("guidance_version", 0) == goal.get("guidance_version", 0)
            and current.get("improvement_mode") == goal.get("improvement_mode")
            and current.get("rsi_revision") == goal.get("rsi_revision")
            and input_revision(current) == input_revision(goal))


def _prior_turn(session, goal):
    previous = (goal.get("run_ids") or [""])[-1]
    if not previous or goal.get("round_input_revision") != input_revision(goal):
        return []
    result = []
    for message in reversed(session.messages):
        if message.role == "user":
            meta = message.metadata or {}
            if (meta.get("purpose") == "goal_continuation" and meta.get("internal")
                    and meta.get("goal_id") == goal["id"] and meta.get("goal_round_id") == previous
                    and meta.get("goal_revision") == goal.get("revision", 1)
                    and meta.get("goal_guidance_version") == goal.get("guidance_version", 0)):
                return list(reversed(result))
            return []
        if message.role == "tool":
            result.append(message)
    return []


async def prepare(agent, session, goal, run_id):
    """An old goal without account consent continues with its native budget."""
    from .goal_mode import waiting_state

    if not goal.get("rsi_revision") or waiting_state(session):
        return None
    previous = _prior_turn(session, goal)
    validation = goal.get("validation") or {}
    gaps = bool(validation.get("unsupported_claims") or validation.get("failed_criteria"))
    stalled = bool(goal.get("no_progress_rounds") or validation.get("verdict") in ("partial", "repair"))
    study = await asyncio.to_thread(start_study, agent, session, goal["objective"], goal=True,
                                    previous=previous, stalled=stalled, unsupported=gaps)
    if not study or not study.managed or goal["rsi_revision"] != study.state["rsi_revision"]:
        return None
    study.goal_context = {"goal": goal, "run_id": run_id, "binding": _binding(study, goal)}
    study.replay_checked = bool(goal.get("improvement_trial"))
    study.trial["round"] = goal["rounds_used"] + 1
    return study


async def reserve_delivery(study):
    """Protect the goal's budget across concurrently running turns and restarts."""
    from .goal_mode import waiting_state

    def reserve(current):
        live = (current.metadata or {}).get("goal_mode")
        ctx = study.goal_context
        if (not matches(live, ctx["goal"], ctx["run_id"]) or live.get("improvement_trial")
                or live.get("rsi_revision") != study.state.get("rsi_revision")
                or waiting_state(current) or live["deadline"] <= time.time()):
            return False
        live["improvement_trial"] = dict(study.trial)
        live["updated_at"] = time.time()
        return True

    return await SessionManager.mutate(study.session_id, reserve, **study.owner)


async def still_ready(session, goal, run_id, scope):
    """A new question, approval or data change can arrive during planning."""
    from .goal_mode import change_goal, public_goal, waiting_state
    from .goal_research import check_goal_sources

    current = await SessionManager.get(session.id, **scope)
    if not current or SessionManager.is_archived_session(current):
        return False
    live = public_goal(current)
    if not live or live.get("id") != goal["id"] or live.get("run_ids", [])[-1:] != [run_id]:
        return False
    status, reason = waiting_state(current), ""
    if not matches(live, goal, run_id):
        status = status or "ready"
        reason = "目标条件已变更，保留本轮预算记录"
    elif status:
        reason = "已有步骤正在等待处理，未开始新执行"
    elif (live.get("improvement_trial") or {}).get("round") == live["rounds_used"] and any(
            goal.get(k) for k in ("files", "batches", "experiment", "wiki_context", "research_context")):
        try:
            await asyncio.to_thread(check_goal_sources, current, live)
        except (ValueError, LookupError, OSError):
            status, reason = "needs_input", "规划期间关联资料发生变化，请复核后继续"
    if not status:
        return True
    await change_goal(session.id, scope, goal["id"], expected_status="running",
                      expected_updated_at=live["updated_at"], round_revision=goal.get("revision", 1),
                      status=status, reason=reason)
    return False


def _binding(study, goal):
    return digest([goal["id"], goal.get("revision", 1), goal.get("guidance_version", 0),
                   goal.get("objective"), goal.get("criteria"), goal.get("guidance", []),
                   input_revision(goal), study.environment, study.version, study.state["revision"],
                   study.inputs.task, study.library.key, study.shadow, study.state.get("rsi_revision", 0)])


def receipt(study, goal):
    """Commit delivery with the native round, so later verification can label it."""
    if not study or not study.managed:
        return {}
    trial = dict(study.trial)
    writes = study.experience.get("write_proofs")
    if not trial.get("key") and trial.get("state") != "shadow":
        if not writes:
            return {}
        from ..learning.feedback import _prior_advice
        trial = dict(_prior_advice(study))
        if not trial:
            return {}
    elif (trial.get("recipe") or trial.get("experience_id")) and "recipe" not in study.delivered:
        trial.update(state="unused")
    if writes and trial.get("state") == "adopted":
        trial["write_proofs"] = [*trial.get("write_proofs", []), *writes][:16]
    return {"improvement_trial": trial}


async def finish(study, session, goal, saved, provider=None):
    """Label a comparison only after the supervisor has committed its own verdict."""
    from ..guard.proof_levels import proof_level_satisfies
    from .goal_mode import goal_completion_verified

    if not study or not study.managed or not study.environment or not saved:
        return
    validation = saved.get("validation") or {}
    ctx = study.goal_context
    missed = (not study.shadow and ctx.get("delivery")
              and (saved.get("pending_text_repair") or {}).get("missing_reply")
              and saved.get("validation_message_id") and validation.get("validator") == "semantic"
              and validation.get("missing_deliverables") and not validation.get("superseded")
              and saved.get("run_ids", [])[-1:] == [ctx["run_id"]]
              and ctx["binding"] == _binding(study, saved) == _binding(study, goal)
              and _enabled(session))
    if missed:
        await asyncio.to_thread(study.library.note_missing_reply, study.state, *ctx["delivery"])
    trial = saved.get("improvement_trial") or {}
    # A first learning opportunity has no past advice or delivery receipt.
    seed = not trial and study.experience.get("review") is not None
    binding = ctx.get("binding") if seed else trial.get("binding")
    if (not (seed or trial.get("key"))
            or binding != _binding(study, saved)
            or binding != _binding(study, goal) or not _enabled(session)):
        return
    if study.shadow:
        return
    if unrated_delivery(validation):
        # A disagreement (even a later reconciliation) is not a labelled
        # example for either the local recovery policy or the experience bank.
        if trial.get("key") and saved["status"] in {"completed", "needs_input"}:
            await asyncio.to_thread(study.library.settle, study.state, trial["key"], trial["binding"],
                                    outcome="unrated", delivered=trial.get("state") == "adopted")
        return
    # Advisory controls delivery. Even an advisory review must have the
    # independent supervisor's verified verdict and the required proof.
    if (goal_completion_verified(saved) and validation.get("validator") in {"deterministic", "semantic"}
          and saved.get("validation_message_id") and not validation.get("unsupported_claims")
          and validation.get("required_proof_level") and validation.get("achieved_proof_level")
          and proof_level_satisfies(validation["achieved_proof_level"], validation["required_proof_level"])
          and not validation.get("missing_deliverables") and validation.get("delivery_state") != "modification_requested"
          and not validation.get("failed_criteria") and not validation.get("needs_user_confirmation")
          and not validation.get("superseded")):
        outcome = "verified"
    elif missed or saved["status"] in {"needs_input", "blocked"} and (
            saved.get("no_progress_rounds", 0) >= 2 or validation.get("failed_criteria")):
        outcome = "unresolved"
    else:
        return
    if trial.get("key"):
        from ..learning.review import bound_writes
        bound = outcome == "verified" and trial.get("experience_id") and bound_writes(study.experience.get("review"), saved)
        settled = await asyncio.to_thread(study.library.settle, study.state, trial["key"], trial["binding"],
                                          outcome=outcome, delivered=trial.get("state") == "adopted",
                                          **({"write_bound": True} if bound else {}))
        if not settled:
            return
    if study.experience.get("review") and saved["status"] in {"completed", "needs_input"}:
        from ..learning.review import commit
        if saved["status"] == "completed" or saved.get("pause_cause") == "verification_failed":
            await commit(study, outcome, saved=saved, provider=provider)


async def optional(action, *args):
    try:
        return await action(*args)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - optional planning cannot interrupt supervision
        _log.warning("Goal improvement unavailable (%s); continuing native supervision", type(exc).__name__)
        return None
