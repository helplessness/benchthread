"""On-demand evaluation of existing accepted receipts. No collection, retries or job submission."""

from __future__ import annotations

import asyncio
import sqlite3
from collections import defaultdict
from pathlib import Path

from fastapi import HTTPException

from . import goal_jobs, goal_research
from .goal_mode import owner
from ..presentation.research_result import SCHEMA, matches_result
from ..research.decision_store import digest
from ..runtime.shared_tracker import SharedTracker
from ..runtime.workspace_registry import registry_workspace
from ..session.manager import SessionManager
from ..tools.base import ToolContext


def _access(session, server, tool):
    from ..agent.agents import BuiltinAgents
    from ..config.task_snapshot import TaskConfigSnapshotStore
    from ._shared import _proxy_policy_denial
    from .state import ServerState

    # Reopening a receipt must not create an agent, a worktree, a provider
    # or a replacement snapshot. An absent historical policy is not a grant.
    meta = session.metadata or {}
    name = session.agent_name or "build"
    info = BuiltinAgents.get(name)
    if not info or name == "plan" or not meta.get("config_snapshot_id"):
        return False
    policy = TaskConfigSnapshotStore.read_agent_policy(
        meta["config_snapshot_id"],
        session.workdir,
        fingerprint=meta.get("config_fingerprint"),
        name=name,
        task_ids={key for key in (session.id, session.parent_id) if key},
    )
    recorded = BuiltinAgents.apply_config(info, policy)
    context = ToolContext(
        session.id,
        "review-source",
        name,
        asyncio.Event(),
        extra={"workdir": session.workdir, **owner(session)},
    )
    with registry_workspace(session.workdir):
        return _proxy_policy_denial(
            context, server, tool, agent=ServerState.agents.get(session.id), recorded=recorded
        ) is None


def _approved(session, goal, review_id, claim):
    review = SharedTracker.get_review(review_id=review_id, workdir=session.workdir)
    if (
        not review
        or review.get("status") != "approved"
        or review.get("execution_disposition") == "revise_before_execute"
    ):
        return None
    data = review.get("review_data") or {}
    grant = data.get("goal_computation") or {}
    server, tool = review.get("tool_server"), review.get("tool_name")
    prior = (review.get("resume_result") or {}).get("approved_action") or {}
    if (
        data.get("session_id") != session.id
        or data.get("origin_request_id") not in (goal.get("run_ids") or [])
        or any(data.get(k) and data[k] != v for k, v in owner(session).items())
        or data.get("proxy_source") != "job_protocol_submit"
        or grant.get("goal_id") != goal["id"]
        or prior.get("identifier")
        and prior["identifier"] != claim["identifier"]
        or not server
        or not tool
        or server != claim.get("server")
        or tool != claim.get("tool")
        or not _access(session, server, tool)
    ):
        return None
    args = review.get("approved_tool_args_override") or review.get("tool_args") or {}
    return dict(
        server=server,
        tool=tool,
        origin=data["origin_request_id"],
        version=grant.get("tool_version"),
        input_revision=grant.get("input_revision"),
        configuration=digest(args),
    )


def _assess(event, expected, *, current, source_ok):
    """A matching two-job recomputation never establishes independently acquired measurements."""
    result = dict(
        traceable=False,
        retrievable=False,
        reconstructable=False,
        replicated=False,
        independent=False,
        issues=[],
        level="待核对回执",
    )
    receipt = event.get("result_receipt") or {}
    if (
        not expected
        or not goal_jobs._validated(event)
        or not event.get("job_id")
        or receipt.get("job_id") != event["job_id"]
        or event.get("delivery_status") == "pending"
        or event.get("target_server") != expected["server"]
        or event.get("target_tool") != expected["tool"]
        or event.get("origin_request_id") != expected["origin"]
    ):
        result["issues"].append("未能核对原审批、工具权限或完整回执")
        return result
    data = receipt.get("reproduction")
    if not isinstance(data, dict):
        data = {}
    # The result is only retrievable if the original whole collector JSON is still
    # present. A path, preview, artifact id or catalog cannot supply missing records.
    inline = goal_jobs._inline_result(event)
    result.update(traceable=True, level="记录可追溯", tool=expected["tool"])
    issues = result["issues"]
    if not source_ok or not expected.get("input_revision") or current != expected["input_revision"]:
        issues.append("原输入不可取或与批准版本不同")
    if not inline or data.get("truncated") is True:
        issues.append("完整结果不可取")
    elif data and not matches_result(data, event["job_id"], inline):
        issues.append("回执无法与当前结果逐一核对")
    if issues:
        return result
    result.update(retrievable=True, level="原件可取")
    if data.get("schema") != SCHEMA:
        issues.append("缺少可核对的版本化结果清单")
        return result
    issues.extend(data.get("issues") or [])
    result["version"] = data.get("version")
    result["units"] = data.get("units", [])
    if not expected.get("version") or data.get("version") != expected["version"]:
        issues.append("缺少原工具版本或版本不符")
    if (
        expected["tool"] != data.get("tool")
        or expected["server"] != data.get("producer")
        or expected["configuration"] != data.get("configuration")
        or current != data.get("input_revision")
    ):
        issues.append("来源、输入或配置不匹配")
    required = (
        "version",
        "environment",
        "code_version",
        "model_version",
        "unit_source",
        "configuration",
        "output_type",
    )
    if (
        not all(data.get(k) for k in required)
        or not data.get("unit_known")
        or not data.get("presentation_digest")
    ):
        issues.append("重建条件不足")
    if not issues:
        result.update(
            reconstructable=True,
            level="复算条件已记录",
            _group=digest(
                [data[k] for k in required]
                + [
                    current,
                    data.get("seed"),
                    data.get("deterministic"),
                    data.get("units"),
                    expected["tool"],
                    expected["server"],
                ]
            ),
            _signature=digest([inline, data["presentation_digest"]]),
            _job=event["job_id"],
        )
    return result


def compare(items):
    groups = defaultdict(lambda: defaultdict(set))
    for r in items:
        if r.get("_group"):
            groups[r["_group"]][r["_signature"]].add(r["_job"])
    for result in items:
        group = result.pop("_group", "")
        if not group:
            continue
        result.pop("_job")
        signatures = groups[group]
        jobs = signatures[result.pop("_signature")]
        if len(signatures) > 1:
            result["issues"].append("相同条件下的输出有差异")
        elif len(jobs) > 1:
            result.update(replicated=True, level="同输入复算一致")
    return items


def inspect(store, experiment_id):
    with store.transaction() as db:
        store.one(db, "research_experiments", "experiment_id=?", experiment_id, columns="experiment_id")
    rows = []
    sessions = SessionManager.get_all_sync(
        tenant_id=store.tenant_id, user_id=store.user_id, workspace_id=store.workspace_id
    )
    for session in sessions.values():
        metadata = session.metadata or {}
        goal = metadata.get("goal_mode") or {}
        if (
            metadata.get("research_id") != store.research_id
            or (goal.get("experiment") or {}).get("experiment_id") != experiment_id
            or owner(session) != dict(zip(("tenant_id", "user_id", "workspace_id"), store.scope[:3]))
            or not session.workdir
            or Path(session.workdir).resolve() != Path(store.workdir).resolve()
        ):
            continue
        claims = [
            (key, v)
            for key, v in (goal.get("computation_reviews") or {}).items()
            if v.get("identifier") and v.get("status") in {"queued", "deduped"}
        ]
        if not claims:
            continue
        events = goal_jobs.verified_acceptances(session, goal)
        try:
            goal_research.check_goal_sources(session, goal)
            source_ok = True
        except (HTTPException, ValueError, LookupError, OSError, PermissionError):
            source_ok = False
        current = goal_research.input_revision(goal)
        for key, claim in claims:
            try:
                expected = _approved(session, goal, key, claim)
            except (HTTPException, ValueError, LookupError, OSError, sqlite3.Error, RuntimeError):
                expected = None
            item = _assess(events.get(claim["identifier"], {}), expected, current=current, source_ok=source_ok)
            rows.append(dict(item, identifier=claim["identifier"]))
    return dict(
        items=compare(rows), scope="只核对本实验当前目标的已有回执。复算使用原输入，独立验证另需新样本。"
    )
