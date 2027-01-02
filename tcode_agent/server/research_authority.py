"""Shared, server-owned scope for optional local executions and discovery subscriptions."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

from fastapi import HTTPException

from ..research.autonomy import ControlStore, ResearchScope
from ..research.config import load_research_settings
from ..research.decision_store import Conflict, digest
from ..session.manager import SessionManager
from . import goal_jobs, research_access
from .state import ServerState


def account_for(store):
    return ControlStore(ServerState.get_workdir(), *store.scope[:2])


def binding(store, *, discovery=False):
    """No credentials in workflow files. Resolve owner, project, account revision and roots live."""
    if not discovery and not load_research_settings().controlled_available:
        raise PermissionError("当前服务仅开放研究建议")
    if discovery and not load_research_settings().discovery_available:
        raise PermissionError("当前服务未开放线索跟踪")
    control = account_for(store)
    try:
        research_access.available(control)
        fresh, grant = research_access._bound(control, store)
        if Path(fresh.workdir).resolve() != Path(store.workdir).resolve():
            raise Conflict("工作区已改变")
        _, revision, _, _ = control.preferences("suggestions")
        return digest(
            [
                grant["binding"],
                revision,
                os.environ.get("TCODE_RESEARCH_DECISION_MODE", ""),
                os.environ.get("TCODE_RESEARCH_EXECUTION_ENABLED", ""),
                discovery,
            ]
        )
    except (HTTPException, RuntimeError, OSError, ValueError, sqlite3.Error, LookupError) as exc:
        raise PermissionError("请先开启研究建议，并核对当前账号、服务和工作区") from exc


def register(store, kind="dispatch"):
    # A locator only, never an authorization. Rebuilt on each explicit registration.
    with account_for(store).db(write=True) as db:
        from ..research.autonomy import register_work
        register_work(db,store.scope,kind)



def unregister(store, kind):
    """Call under the same per-project writer lock as registration."""
    with account_for(store).db(write=True) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='research_wakeups'").fetchone():
            db.execute(
                "DELETE FROM research_wakeups WHERE tenant_id=? AND user_id=? "
                "AND workspace_id=? AND research_id=? AND kind=?",
                (*store.scope, kind),
            )


def recover(control, *, retire_only=False, kinds=None, only=None):
    with control.db() as db:
        if not db or not db.execute("SELECT 1 FROM sqlite_master WHERE name='research_wakeups'").fetchone():
            return
        rows = db.execute(
            "SELECT workspace_id,research_id,kind FROM research_wakeups WHERE tenant_id=? AND user_id=?",
            control.owner,
        ).fetchall()
    for ws, pid, kind in rows:
        group = "cleanup" if kind.startswith("clear_history:") else kind
        if (kinds is not None and group not in kinds) or (only is not None and (ws, pid) not in only):
            continue
        if retire_only and kind != "dispatch":
            continue
        try:
            if group == "cleanup":
                from ..research.history_access import clean
                clean(control,ws,pid,kind)
                continue
            store, _ = research_access._bound(control, ResearchScope(workspace_id=ws, research_id=pid))
            if kind == "dispatch":
                from ..research.continuation_store import ResearchContinuationStore
                from ..research.execution import retire_disabled, wakeup_state

                retire_disabled(store)
                from ..research import paper_queries, question_execution, question_jobs

                paper_queries.retire_disabled(store)
                question_execution.expire(store)
                stepped = not retire_only and question_jobs.advance(store)
                with store.transaction() as snapshot:
                    state = wakeup_state(snapshot, store)
                    checking = question_execution.active(snapshot,store)
                if state == "recover" and not retire_only and not stepped and not checking:
                    ResearchContinuationStore.advance(pid, **store.owner)
                elif state == "idle":
                    # A new approval may have appeared after the read. Use the
                    # same project lock as register() before clearing the locator.
                    with store.transaction(write=True, allow_archived=True) as locked:
                        if wakeup_state(locked, store) == "idle":
                            unregister(store, kind)
            elif kind == "discovery" and not retire_only:
                from ..research.discovery import sweep

                sweep(store)
        except (ValueError, RuntimeError, PermissionError, LookupError, HTTPException, OSError, sqlite3.Error):
            continue


def receipts(session, goal):
    """Use the original accepted set, not the truncated display or model projection."""
    expected = goal_jobs.accepted_ids(goal)
    complete = {
        key: [event["job_id"], digest(event["result_receipt"])]
        for key, event in goal_jobs.verified_acceptances(session, goal).items()
    }
    uncertain = set(goal_jobs.unresolved_claims(goal))
    uncertain.update(
        key
        for key, claim in (goal.get("computation_reviews") or {}).items()
        if claim.get("status") in {"queued", "deduped"} and not claim.get("identifier")
    )
    return dict(
        received=complete,
        missing=sorted(expected - complete.keys()),
        uncertain=sorted(uncertain),
    )


def _open_review(goal):
    return goal.get("review_wait_started_at") is not None or any(
        q.get("status") == "pending" for q in goal.get("questions", [])
    )


def notebook_audit(session, goal, jobs):
    """Keep the outcome of the complete-set check, never grants, full replies or transport data."""
    proof = receipts(session, goal)
    return dict(
        version=1,
        digest=digest(proof),
        received=len(proof["received"]),
        missing=proof["missing"],
        uncertain=len(proof["uncertain"]),
        pending=bool(
            _open_review(goal)
            or goal.get("active_run_id")
            or jobs.get("source") != "local_snapshot"
            or jobs.get("active")
            or jobs.get("collecting")
        ),
    )


def _historical_state(record, session_id, goal_id):
    audit = record.get("computation_audit") or {}
    if (
        record.get("session_id") != session_id
        or record.get("goal_id") != goal_id
        or record.get("id") != digest({k: v for k, v in record.items() if k not in {"id", "saved_at"}})
        or record.get("status") not in {"completed", "stopped"}
        or not isinstance(audit, dict)
        or audit.get("version") != 1
    ):
        raise Conflict("历史目标缺少可核对的完整记录，请改用已核实的来源")
    waiting = ""
    if audit["missing"] or audit["uncertain"] or audit["pending"]:
        waiting = "原目标结束时仍有未核对的作业或审核，请改用已核实的来源"
    return dict(
        identity=dict(session_id=session_id, goal_id=goal_id, record_id=record["id"]),
        status=record["status"],
        receipt=audit,
        input_revision=record["id"],
        waiting=waiting,
        handoff=record["status"] != "completed",
    )


def _material_goals(store, sessions, selected):
    """An earlier export alone cannot attest to a Goal's final queue or its baseline chain."""
    from ..research.batches import review_batches

    live, history, batches = set(), {}, {}
    for item in selected:
        source = item.get("goal")
        if not source:
            continue
        sid = source["session_id"]
        session = sessions.get(sid)
        if (
            not session
            or (session.metadata or {}).get("research_id") != store.research_id
            or Path(session.workdir).resolve() != Path(store.workdir).resolve()
        ):
            raise Conflict("无法核对原目标的课题或工作区")
        current = session.metadata.get("goal_mode") or {}
        stack = [(source["goal_id"], source["batch_id"])]
        seen = set()
        while stack:
            gid, bid = stack.pop()
            if (gid, bid) in seen:
                raise Conflict("原目标的基线引用重复，请先核对")
            seen.add((gid, bid))
            ref = (sid, gid)
            if ref not in batches:
                if current.get("id") == gid:
                    live.add(ref)
                    record = current
                else:
                    record = (session.metadata.get("goal_notebooks") or {}).get(gid) or {}
                    history[ref] = _historical_state(record, sid, gid)
                batches[ref] = {b["id"]: b for b in review_batches(record.get("batches") or [])}
            batch = batches[ref].get(bid)
            if not batch or batch.get("review_note") or (len(seen) == 1 and batch != item["batch"]):
                raise Conflict("目标批次已变化，请重新核对原始记录")
            if batch.get("baseline_id"):
                stack.append((gid, batch["baseline_id"]))
            if batch.get("prior_goal_id"):
                stack.append((batch["prior_goal_id"], batch.get("prior_batch_id")))
    return live, list(history.values())


def goals(store, experiment_id, body, selected):
    """Either a finished source, or an explicit hand-off of a paused, idle goal."""
    from .goal_decision import identity
    from .goal_research import input_revision

    sessions = SessionManager.get_all_sync(
        tenant_id=store.tenant_id, user_id=store.user_id, workspace_id=store.workspace_id
    )
    expected = body.get("goal") or {}
    linked, states = _material_goals(store, {session.id: session for session in sessions.values()}, selected)
    if expected:
        linked.add((expected["session_id"], expected["goal_id"]))
    for session in sessions.values():
        goal = (session.metadata or {}).get("goal_mode") or {}
        exp = goal.get("experiment") or {}
        ref = (session.id, goal.get("id"))
        if ref not in linked and (exp.get("research_id"), exp.get("experiment_id")) != (
            store.research_id,
            experiment_id,
        ):
            continue
        if not goal.get("id") or Path(session.workdir).resolve() != Path(store.workdir).resolve():
            raise Conflict("请先核对原目标和工作区")
        linked.discard(ref)
        current = identity(session, goal)
        if expected.get("session_id") == session.id and current != expected:
            raise Conflict("原目标或指导已改变，请重新检查")
        receipt = receipts(session, goal)
        status = goal.get("status", "")
        waiting = ""
        if receipt["uncertain"] or receipt["missing"]:
            waiting = "请先核对未收齐的作业回执"
        elif _open_review(goal):
            waiting = "请先处理目标中的审核或提问"
        elif (
            status not in {"paused", "completed", "stopped"}
            or goal.get("active_run_id")
            or ServerState.is_running(session.id)
        ):
            waiting = "当前目标仍在处理，请先暂停或完成目标"
        states.append(
            dict(
                identity=current,
                status=status,
                waiting=waiting,
                receipt=receipt,
                input_revision=input_revision(goal),
                handoff=status != "completed",
            )
        )
    if linked:
        raise Conflict("找不到原目标，请核对其当前归属")
    return sorted(states, key=lambda r: (r["identity"]["session_id"], r["identity"]["goal_id"]))
