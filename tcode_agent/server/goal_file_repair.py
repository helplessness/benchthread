"""One tool-free reply after a sealed, bounded file delivery. Never certify the file here."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import replace
from pathlib import Path

from ..guard import goal_content
from ..learning.observations import digest, receipt_state
from ..runtime.evidence_ledger import EvidenceLedger
from ..runtime.goal_evidence import matches_goal_round
from ..runtime.read_material import local_receipt_path
from ..session.manager import SessionManager


def _budget_notice(message):
    meta = message.metadata or {}
    return (
        message.role == "user"
        and meta.get("internal") is True
        and not meta.get("goal_id")
        and meta.get("purpose") in {"turn_budget_boundary", "tool_budget_boundary"}
        and not message.tool_calls
    )


def _snapshot(session, goal, messages, interrupted):
    """Reconstruct from preserved receipts on every admission. Never persist raw material twice."""
    runs = goal.get("run_ids", [])
    if (
        not runs
        or len(set(runs)) != len(runs)
        or goal.get("waiting_questions")
        or goal.get("pending_preparation_job")
        or goal.get("pending_source_followup")
        or (session.metadata or {}).get("active_turn")
    ):
        return None
    messages = [m for m in messages if not _budget_notice(m)]
    boundaries = [i for i, m in enumerate(messages) if m.role == "user"][-len(runs) :]
    if len(boundaries) != len(runs):
        return None
    for i, pos in enumerate(boundaries):
        msg = messages[pos]
        meta = msg.metadata or {}
        if (
            not matches_goal_round(meta, {**goal, "run_ids": runs[: i + 1]})
            or not msg.id
            or meta.get("superseded_by_guidance")
            or meta.get("turn_interruption")
            or meta.get("goal_source_followup")
            or getattr(msg, "input_images", None)
        ):
            return None
    last = messages[boundaries[-1]]
    if interrupted:
        turn = (session.metadata or {}).get("last_turn") or {}
        if (
            turn.get("state") != "failed"
            or turn.get("user_message_id") != last.id
            or turn.get("session_id") != session.id
            or turn.get("final_message_id")
            or (turn.get("extra") or {}).get("model_interruption")
            not in {"model_timeout", "model_connection", "model_output_budget"}
            or messages[-1].role != "tool"
        ):
            return None
    history = messages[boundaries[0] :]
    ledger = EvidenceLedger.from_messages(history)
    delivery = goal_content.prepare_delivery(goal, history, ledger, session.workdir)
    if not delivery or not delivery.inputs or not delivery.observed:
        return None
    root = Path(session.workdir).resolve()
    observed = []
    written = False
    current = False
    seen = set()
    pending = {}
    for msg in history:
        if msg is last:
            current = True
        if msg.role == "assistant":
            for request in msg.tool_calls or ():
                if not request.call_id or request.call_id in pending or request.call_id in seen:
                    return None
                pending[request.call_id] = request.tool_name
            continue
        if msg.role == "user" and not pending and not msg.tool_calls:
            continue
        if msg.role != "tool":
            return None
        if not msg.tool_calls or len(msg.tool_calls) != 1:
            return None
        (call,) = msg.tool_calls
        state = receipt_state(call)
        if not call.call_id or call.call_id in seen or pending.pop(call.call_id, None) != call.tool_name:
            return None
        seen.add(call.call_id)
        if state == "completed" and call.tool_name in {"glob", "goal_checkpoint"} and not written:
            continue
        path = local_receipt_path(root, call)
        if not path:
            return None
        output = root / path == delivery.path
        if (
            current
            and not written
            and output
            and call.tool_name == "read"
            and state == "error"
            and (call.metadata or {}).get("read_error_kind") == "not_found"
        ):
            continue
        if state != "completed":
            return None
        if call.tool_name == "write" and current and output and not written:
            written = True
        elif call.tool_name == "read" and written == output:
            value = delivery.observed if output else delivery.inputs.get(path.name)
            if not value or not goal_content.matches_read(root / path, value):
                return None
            observed.append((call.call_id, str(path), value))
        else:
            return None
    if pending or not written or not observed or root / observed[-1][1] != delivery.path:
        return None
    return digest(
        [
            session.id,
            str(root),
            goal["id"],
            runs,
            goal["objective"],
            goal["criteria"],
            goal.get("revision", 1),
            goal.get("guidance_version", 0),
            sorted(delivery.before_write),
            sorted(seen),
            observed,
        ]
    )


async def snapshot(session, goal, *, interrupted=False, messages=None):
    try:
        if messages is None:
            messages = SessionManager.visible_messages(session)
        return await asyncio.to_thread(_snapshot, session, goal, messages, interrupted)
    except (OSError, RuntimeError, TypeError, ValueError, KeyError, AttributeError):
        # Optional recovery cannot turn an invalid or missing receipt into an
        # endless running goal, especially when handling a provider exception.
        return None


async def reconsider(session, goal, scope, settings, delivery, reply, contract, ledger, provider):
    """Resolve a semantic rejection only with a matching blind derivation and a fresh native pass.

    Neither call receives the first verdict or the proposed lesson. Never retry a
    disagreement, modify a file, or let the derivation alone authorise delivery.
    """
    from ..guard.outcome_guard import validate_outcome
    from . import goal_improvement
    from .auth import session_result_verification_settings
    from .goal_mode import public_goal, waiting_state

    if not delivery.inputs or not delivery.observed or goal["deadline"] - time.time() < 5:
        return None
    mode = settings["mode"]
    reply_id, candidate = reply.id, str(reply.content)
    reply_metadata = digest(reply.metadata or {})
    proof = await snapshot(session, goal)
    if not proof:
        return None

    async def unchanged():
        latest = await SessionManager.get(session.id, **scope)
        if not latest or SessionManager.is_archived_session(latest) or waiting_state(latest):
            return False
        live = public_goal(latest)
        if not goal_improvement.matches(live, goal, goal["run_ids"][-1]):
            return False
        now = await session_result_verification_settings(latest)
        if not now["enabled"] or now["mode"] != mode:
            return False
        history = SessionManager.visible_messages(latest)
        if (
            not history
            or history[-1].role != "assistant"
            or history[-1].id != reply_id
            or history[-1].content != candidate
            or digest(history[-1].metadata or {}) != reply_metadata
        ):
            return False
        return await snapshot(latest, live, messages=history) == proof

    if not await unchanged():
        return None
    status, issue = await goal_content.check(delivery, goal, provider, session, mode, first_only=True)
    if issue or status != "matched" or goal["deadline"] - time.time() < 5 or not await unchanged():
        return None
    try:
        async with asyncio.timeout(goal["deadline"] - time.time()):
            result = await validate_outcome(
                candidate,
                contract,
                replace(ledger, learning_review=None),
                provider=provider,
                workspace_root=session.workdir,
                verification_enabled=True,
                verification_mode=mode,
                usage_session=session,
            )
    except TimeoutError:
        return None
    if (
        result.validator == "semantic"
        and result.verdict == "pass"
        and result.validator_confidence >= 0.65
        and result.verification_status == "VERIFIED"
        and result.goal_status == "SATISFIED"
        and not (result.needs_user_confirmation or result.confirmation_requested)
        and not result.failed_criteria
        and not result.unsupported_claims
        and not result.missing_deliverables
        and await unchanged()
        and time.time() < goal["deadline"]
    ):
        return result
    return None


async def plan(session, goal, settings, *, interrupted=False):
    if (
        not settings.get("enabled")
        or settings.get("mode") not in {"standard", "strict"}
        or goal["rounds_used"] >= goal["max_rounds"]
        or goal["deadline"] <= time.time()
        or goal.get("text_repair_run_id")
        and goal.get("text_repair_revision", 1) == goal.get("revision", 1)
    ):
        return None
    proof = await snapshot(session, goal, interrupted=interrupted)
    if proof:
        return {
            "file_proof": proof,
            "interrupted": interrupted,
            "mode": settings["mode"],
            "guidance_version": goal.get("guidance_version", 0),
        }


async def still_current(session, goal, proof, messages, run):
    """Verify the old boundary again after the new chat review. Never count new tools."""
    pos = next(
        (
            i
            for i, m in enumerate(messages)
            if m.role == "user" and (m.metadata or {}).get("goal_round_id") == run
        ),
        None,
    )
    if (
        pos is None
        or not matches_goal_round(messages[pos].metadata, {**goal, "run_ids": [*goal["run_ids"], run]})
        or any((m.role != "assistant" or m.tool_calls) and not _budget_notice(m) for m in messages[pos + 1 :])
    ):
        return False
    return bool(proof and await snapshot(session, goal, messages=messages[:pos]) == proof)


def prompt(goal):
    return (
        "仅补交本次目标的最终聊天答复，不调用工具，不再次写入。已有文件和原始读取记录保留，"
        "内容仍需独立验收。根据原目标、完成条件与已有回执给出所需正文和交付路径。"
        "若只需告知文件位置，简短说明即可。不复用草稿中的引文标识，不给文件操作或报错添加引文。"
        "需要引用原文时，只按本轮可核对的原始记录逐字绑定。材料不能支持时说明缺口。"
        "以下为原始任务数据。\n"
        + json.dumps({"目标": goal["objective"], "完成条件": goal["criteria"]}, ensure_ascii=False)
    )
