"""Budgeted continuation. Managed plans allocate only through a bound, explicit grant."""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any

from ..workflow.input_bindings import request_binding_field
from ..workflow.manager import WorkflowRunManager
from .config import load_research_settings
from .decision_schema import SCOPE_WHERE
from .decision_store import Conflict, DecisionStore, insert, prior, receipt, require_version, root_key, uid
from .experiment_store import ResearchExperimentStore
from .models import utc_now_iso
from .store import ResearchEventStore
from .workflow_usage import run_usage

TERMINAL = {"completed", "failed", "error", "cancelled", "canceled", "terminated"}
ACTIVE = {"pending", "queued", "running", "validating", "waiting_external_job",
          "collecting", "review_pending", "revising", "recovering"}
_LIMITS = ("max_runs", "max_minutes", "max_tokens", "max_tool_calls", "max_failures", "max_cost_micros")
_ADVANCE_LOCK = threading.RLock()


@dataclass(frozen=True)
class ResearchContinuation:
    continuation_id: str
    tenant_id: str
    user_id: str
    workspace_id: str
    research_id: str
    status: str
    max_runs: int
    max_minutes: int
    max_tokens: int
    max_tool_calls: int
    max_failures: int
    max_cost_micros: int
    runs_started: int
    tokens_used: int
    tool_calls_used: int
    failures_used: int
    cost_used_micros: int
    checkpoint_every: int
    selected_hypothesis_id: str
    stop_reason: str
    best_experiment_id: str
    final_summary: str
    idempotency_key: str
    created_at: str
    updated_at: str
    generation: int = 1
    revision: int = 1
    plan_revision: int = 0
    phase: str = "legacy"
    started_at: str = ""
    current_decision_id: str = ""
    current_experiment_id: str = ""
    source_run_id: str = ""
    workspace_key: str = ""
    cost_status: str = "unknown"
    active_runs: int | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data.pop("workspace_key")
        return data


def update_policy(db, row, **values):
    changed = {k: v for k, v in values.items() if row[k] != v}
    if not changed:
        return
    cur = db.execute(
        "UPDATE research_continuations SET " + ",".join(f"{k}=?" for k in changed) +
        ",revision=revision+1,updated_at=? WHERE continuation_id=? AND revision=?",
        (*changed.values(), utc_now_iso(), row["continuation_id"], row["revision"]),
    )
    if not cur.rowcount:
        raise Conflict("策略已变化，请刷新后核对")


def research_inputs(seed, hypothesis, contract):
    """Bind only the named request. Never recover the original by parsing user text."""
    field = request_binding_field(contract)
    inputs = dict(seed.input_payload or {})
    original = (seed.metadata or {}).get("research_base_request", inputs.get(field))
    if not field or not isinstance(original, str) or not original.strip():
        raise ValueError("request_binding_required")
    if (seed.metadata or {}).get("created_from") == "continuous_research" and not seed.metadata.get("research_base_request"):
        raise ValueError("base_request_required")
    context = {key: hypothesis[key] for key in ("revision", "statement", "rationale", "test_plan", "falsification_condition")}
    context["id"] = hypothesis["hypothesis_id"]
    inputs["research_hypothesis"] = context
    inputs[field] = (
        original + "\n\n[研究实验约束]\n假设：" + context["statement"] +
        "\n验证计划：" + context["test_plan"] + "\n证伪条件：" + context["falsification_condition"] +
        "\n本轮必须围绕该假设执行，并分别报告支持证据、反证和验收结果。"
    )
    return inputs, original


class ResearchContinuationStore:
    @classmethod
    def get(cls, research_id: str, *, tenant_id: str, user_id: str, workspace_id: str,
            workdir: str | None = None) -> ResearchContinuation | None:
        db = ResearchEventStore.read_connection(workdir)
        if db is None:
            return None
        scope = tenant_id, user_id, workspace_id, research_id
        with closing(db):
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='research_continuations'").fetchone():
                return None
            row = db.execute(f"SELECT * FROM research_continuations WHERE {SCOPE_WHERE}", scope).fetchone()
            if not row or (dict(row).get("workspace_key") and row["workspace_key"] != root_key(workdir)):
                return None
            data = dict(row)
            if data.get("plan_revision") and data["status"] == "paused" and data["phase"] != "user_paused":
                from .schema import schema_version
                if schema_version(db) >= 29:
                    pending = db.execute(f"SELECT state FROM research_execution_offers WHERE {SCOPE_WHERE} "
                                         "AND decision_id=? AND state IN ('pending','waiting_goal') LIMIT 1",
                                         (*scope, data["current_decision_id"])).fetchone()
                    if pending:
                        data["phase"] = "waiting_goal" if pending[0] == "waiting_goal" else "awaiting_approval"
            active, usage = cls._statistics(db, data, scope, workdir)
            return ResearchContinuation(**data, active_runs=active, cost_status=usage["cost_status"])

    @classmethod
    def start(cls, research_id, **kwargs):
        return cls.start_once(research_id, **kwargs)[0]

    @classmethod
    def start_once(cls, research_id: str, *, max_runs: int, max_minutes: int, max_tokens: int = 0,
                   max_tool_calls: int = 0, max_failures: int = 0, max_cost_micros: int = 0,
                   checkpoint_every: int = 1, tenant_id: str, user_id: str, workspace_id: str,
                   workdir: str | None = None, source_experiment_id="", operation_id="",
                   expected_revision=None, generation=None):
        limits = (max_runs, max_minutes, max_tokens, max_tool_calls, max_failures, max_cost_micros)
        if min(max_runs, max_minutes, checkpoint_every) < 1 or min(limits) < 0:
            raise ValueError("continuous research requires hard run and time limits")
        if not load_research_settings().continuation_active:
            raise PermissionError("当前站点未开启后台续跑")
        store = DecisionStore(tenant_id, user_id, workspace_id, research_id, workdir)
        config = dict(zip(_LIMITS, limits), checkpoint_every=checkpoint_every)
        request = {**config, "source": source_experiment_id, "expected": expected_revision, "generation": generation}
        seed_id = ""
        created = False
        with store.transaction(write=True) as db:
            current = store.policy(db, required=False)
            if current and current["plan_revision"]:
                raise Conflict("当前课题已切换至研究建议，请刷新并核对计划")
            replay = operation_id and prior(db, store.scope, operation_id, "start", request)
            if not replay:
                if current:
                    if any(current[k] != value for k, value in config.items()):
                        raise Conflict("已有研究周期，请明确调整预算。已用额度将保留")
                    if source_experiment_id and current["current_experiment_id"] != source_experiment_id:
                        raise Conflict("已有研究来源，请先核对原周期")
                else:
                    if expected_revision is not None:
                        require_version(0, expected_revision)
                    approved = db.execute(
                        f"SELECT hypothesis_id FROM research_hypotheses WHERE {SCOPE_WHERE} "
                        "AND status IN ('approved','testing') ORDER BY updated_at,hypothesis_id LIMIT 1", store.scope,
                    ).fetchone()
                    candidates = db.execute(
                        f"SELECT * FROM research_experiments WHERE {SCOPE_WHERE} AND workflow_run_id<>'' "
                        "AND (?='' OR experiment_id=?) ORDER BY created_at LIMIT 2",
                        (*store.scope, source_experiment_id, source_experiment_id),
                    ).fetchall()
                    if source_experiment_id and not candidates:
                        raise LookupError("指定的来源实验不可用")
                    seed = candidates[0] if len(candidates) == 1 else None
                    reason = ("no_approved_hypothesis" if not approved else "seed_required" if not candidates
                              else "select_source_experiment" if not seed else "")
                    now = utc_now_iso()
                    seed_id = seed["workflow_run_id"] if seed else ""
                    insert(db, "research_continuations", store.scope, continuation_id=uid("continuation"),
                           status="paused" if reason else "running", stop_reason=reason,
                           phase="review_required" if reason else "executing", **config,
                           selected_hypothesis_id=approved[0] if approved else "",
                           current_experiment_id=seed["experiment_id"] if seed else "", source_run_id=seed_id,
                           workspace_key=root_key(workdir), idempotency_key=f"{research_id}:{':'.join(map(str,limits))}:{checkpoint_every}",
                           started_at=now, created_at=now, updated_at=now)
                    created = True
                if operation_id:
                    receipt(db, store.scope, operation_id, "start", request,
                            {"continuation_id": store.policy(db)["continuation_id"]})
        if created and seed_id:
            cls._bind_seed(store, seed_id)
        return cls.reconcile(research_id, **store.owner), created

    @classmethod
    def _bind_seed(cls, store, run_id):
        run = WorkflowRunManager.get(run_id, workdir=store.workdir)
        metadata = dict(zip(("tenant_id", "user_id", "workspace_id", "research_id"), store.scope))
        if run and not any((run.metadata or {}).get(k) not in (None, "", v) for k, v in metadata.items()):
            WorkflowRunManager.merge_input_payload(run_id, metadata=metadata,
                                                   workdir=store.workdir, expected_version=run.version)
        else:
            with store.transaction(write=True) as db:
                row = store.policy(db)
                if row["status"] == "running":
                    update_policy(db, row, status="paused", phase="reconciling", stop_reason="seed_unavailable")

    @classmethod
    def set_status(cls, research_id, status, **owner):
        return cls.control(research_id, {"running": "resume", "paused": "pause"}[status], **owner)[0]

    @classmethod
    def control(cls, research_id, action, *, expected_revision=None, generation=None,
                operation_id="", limits=None, source_experiment_id="", **owner):
        store = DecisionStore(research_id=research_id, **owner)
        request = dict(expected_revision=expected_revision, generation=generation, limits=limits,
                       source_experiment_id=source_experiment_id)
        replay = False
        seed = ""
        with _ADVANCE_LOCK, store.transaction(write=True, allow_archived=action in {"pause", "stop"}) as db:
            current = store.policy(db)
            replay = bool(operation_id and prior(db, store.scope, operation_id, action, request))
            if not replay:
                if action != "pause" and (operation_id or current["plan_revision"] or action in {"stop", "extend"}):
                    if not operation_id:
                        raise Conflict("请刷新后核对当前周期")
                    require_version(current["revision"], expected_revision)
                    require_version(current["generation"], generation)
                if action == "pause":
                    if current["status"] != "stopped":
                        update_policy(db, current, status="paused", phase="user_paused",
                                      stop_reason=current["stop_reason"] or "user_paused")
                elif action == "stop":
                    update_policy(db, current, status="stopped", phase="user_stopped", stop_reason="user_stopped")
                elif action == "extend":
                    if not limits or set(limits) - set(_LIMITS):
                        raise ValueError("请核对新预算")
                    for key, value in limits.items():
                        if type(value) is not int or value < 0 or (value < current[key] and current[key] > 0):
                            raise ValueError("追加预算不能降低已有上限")
                    extra = {}
                    if current["stop_reason"].endswith("_limit_reached"):
                        extra = dict(status="paused", phase="user_paused", stop_reason="budget_updated")
                    update_policy(db, current, **extra, **limits)
                elif action == "resume" and current["plan_revision"]:
                    settings = load_research_settings()
                    if not settings.analysis_available or settings.mode_for(*store.scope[:2]) != "suggest":
                        raise PermissionError("当前站点未开放建议模式")
                    if current["phase"] != "user_paused" or current["status"] == "stopped" or source_experiment_id:
                        raise Conflict("请核对当前计划状态")
                    phase, reason = "plan_ready", "plan_ready"
                    if current["current_decision_id"]:
                        saved = store.decision(db, current["current_decision_id"])
                        body = json.loads(saved["body"])
                        phase = body["phase"]
                        reason = body["reason_codes"][0]
                    update_policy(db, current, status="paused", phase=phase, stop_reason=reason)
                elif action == "resume":
                    if not load_research_settings().continuation_active:
                        raise PermissionError("当前站点未开启后台续跑")
                    if current["status"] == "stopped":
                        raise Conflict("续跑已停止，请先核对停止原因和预算")
                    changes = {}
                    if source_experiment_id:
                        if current["source_run_id"]:
                            raise Conflict("不能替换正在使用的来源")
                        selected = store.one(db, "research_experiments", "experiment_id=? AND workflow_run_id<>''",
                                             source_experiment_id)
                        seed = selected["workflow_run_id"]
                        changes = dict(current_experiment_id=source_experiment_id, source_run_id=seed)
                    update_policy(db, current, status="running", phase="executing", stop_reason="", **changes)
                else:
                    raise ValueError("无效的研究操作")
                if current["plan_revision"] and action in {"pause", "stop", "extend"}:
                    from .execution import revoke
                    revoke(db, store, "已暂停、停止或变更预算", reset=True)
                if operation_id:
                    receipt(db, store.scope, operation_id, action, request, {"revision": store.policy(db)["revision"]})
        if seed:
            cls._bind_seed(store, seed)
        if current["plan_revision"] and not replay and action in {"pause", "stop", "extend"}:
            cls.advance(research_id, **owner)
        return cls.reconcile(research_id, **owner), not replay

    _usage = staticmethod(run_usage)

    @classmethod
    def _statistics(cls, db, row, scope, workdir):
        runs = db.execute(
            f"SELECT workflow_run_id,created_by,created_at FROM research_experiments WHERE {SCOPE_WHERE} "
            "AND workflow_run_id<>''", scope,
        ).fetchall()
        start = row.get("started_at") or row["created_at"]
        auto = {r[0] for r in runs if r[1] == "continuous_research" and r[2] >= start}
        ids = auto | ({row["source_run_id"]} if row.get("source_run_id") else set())
        if not row.get("workspace_key") and not ids:
            ids = {r[0] for r in runs}  # unbound legacy policies, report uncertainty
        loaded = {r: WorkflowRunManager.get(r, workdir=workdir) for r in ids}
        measured = [cls._usage(loaded[r]) for r in auto if loaded[r]]
        active = None if any(not v for v in loaded.values()) else sum(
            str(v.status).lower() not in TERMINAL for v in loaded.values())
        if row.get("plan_revision"):
            pending = db.execute(f"SELECT state FROM research_continuation_ops WHERE {SCOPE_WHERE} "
                                 "AND generation=? AND kind='dispatch' AND state NOT IN ('settled','void')",
                                 (*scope, row["generation"])).fetchone()
            if pending:
                active = None if pending[0] == "uncertain" or active is None else active + 1
        pricing = ("known" if len(measured) == len(auto) and all(x[4] for x in measured) else
                   "partial" if any(x[5] for x in measured) else "unknown")
        usage = {"runs_started": max(row["runs_started"], len(auto)), "cost_status": pricing}
        for i, name in enumerate(("tokens_used", "tool_calls_used", "failures_used", "cost_used_micros")):
            usage[name] = min(2**63 - 1, max(row[name], sum(x[i] for x in measured)))
        return active, usage

    @classmethod
    def reconcile(cls, research_id, **owner):
        """Explicit settlement only. Do not hold a write transaction during file reads."""
        store = DecisionStore(research_id=research_id, **owner)
        store.prepare_write()
        with store.transaction() as db:
            row = store.policy(db)
            active, usage = cls._statistics(db, row, store.scope, store.workdir)
        pricing = usage.pop("cost_status")
        started = row["started_at"] or (row["created_at"] if not row["plan_revision"] else "")
        elapsed = ((datetime.now(timezone.utc) - datetime.fromisoformat(started.replace("Z", "+00:00")))
                   .total_seconds() / 60) if started else 0
        values = (usage["runs_started"], elapsed, usage["tokens_used"], usage["tool_calls_used"],
                  usage["failures_used"], usage["cost_used_micros"])
        codes = ("run", "time", "token", "tool_call", "failure", "cost")
        limit = next((code + "_limit_reached" for k, n, code in zip(_LIMITS, values, codes)
                      if row[k] and n >= row[k]), "")
        with store.transaction(write=True, allow_archived=True) as db:
            current = store.policy(db)
            if current["revision"] != row["revision"]:
                return cls.get(research_id, **owner)
            if row["plan_revision"]:
                from .execution import pending_op
                # The last slot is charged at link. Its receipt, not a GET or
                # periodic reconciliation, determines the final result.
                if pending_op(db, store):
                    return ResearchContinuation(**current, cost_status=pricing, active_runs=active)
                if limit and row["phase"] not in {"user_paused", "user_stopped", "route_closed"}:
                    usage.update(status="stopped", phase="budget_exhausted", stop_reason=limit)
            elif limit and (row["status"] == "running" or row["stop_reason"].endswith("_limit_reached")):
                usage.update(status="stopped", phase="budget_exhausted", stop_reason=limit)
                best = None
                if active == 0:
                    best = db.execute(
                        f"SELECT experiment_id,result_summary FROM research_experiments WHERE {SCOPE_WHERE} "
                        "AND frozen_at<>'' AND status='completed' AND decision='recommended' AND result_summary<>'' "
                        "AND created_by='continuous_research' AND created_at>=? ORDER BY updated_at DESC LIMIT 1",
                        (*store.scope, started),
                    ).fetchone()
                usage.update(best_experiment_id=best[0] if best else "", final_summary=best[1] if best else "")
            elif row["status"] == "running" and active is None:
                usage.update(status="paused", phase="reconciling", stop_reason="seed_unavailable")
            elif row["status"] == "running" and row["max_cost_micros"] and pricing != "known":
                usage.update(status="paused", phase="reconciling", stop_reason="cost_unknown")
            update_policy(db, current, **usage)
            result = store.policy(db)
        return ResearchContinuation(**result, cost_status=pricing, active_runs=active)

    @classmethod
    def advance(cls, research_id, *, completed_run_id="", **owner):
        existing = cls.get(research_id, **owner)
        if existing and existing.plan_revision:
            from .dispatch import advance
            advance(DecisionStore(research_id=research_id, **owner), completed_run_id)
            return None
        with _ADVANCE_LOCK:
            if not existing or not load_research_settings().continuation_active:
                return None
            if completed_run_id and completed_run_id != existing.source_run_id:
                return None
            policy = cls.reconcile(research_id, **owner)
            if policy.status != "running" or policy.plan_revision:
                return None
            store = DecisionStore(research_id=research_id, **owner)
            with store.transaction() as db:
                status = db.execute(f"SELECT status FROM research_projects WHERE {SCOPE_WHERE}", store.scope).fetchone()
                seeds = db.execute(
                    f"SELECT * FROM research_experiments WHERE {SCOPE_WHERE} AND workflow_run_id<>'' "
                    "AND (?='' OR (experiment_id=? AND workflow_run_id=?)) LIMIT 2",
                    (*store.scope, policy.source_run_id, policy.current_experiment_id, policy.source_run_id),
                ).fetchall()
                approved = db.execute(
                    f"SELECT * FROM research_hypotheses WHERE {SCOPE_WHERE} AND status IN ('approved','testing')",
                    store.scope,
                ).fetchall()
            if status[0] == "archived":
                return cls._pause(store, policy, "project_archived")
            if not approved:
                return cls._pause(store, policy, "no_approved_hypothesis")
            if len(seeds) != 1:
                return cls._pause(store, policy, "select_source_experiment" if seeds else "seed_required")
            parent = seeds[0]
            seed = WorkflowRunManager.get(parent["workflow_run_id"], workdir=store.workdir)
            if not seed or any((seed.metadata or {}).get(k) not in ("", None, parent[k])
                               for k in ("tenant_id", "user_id", "workspace_id", "research_id", "experiment_id")):
                return cls._pause(store, policy, "seed_unavailable")
            status = str(seed.status).lower()
            if status in ACTIVE:
                return seed
            if status != "completed":
                return cls._pause(store, policy, "seed_" + (status if status in TERMINAL else "blocked"))
            if not parent["frozen_at"]:
                return cls._pause(store, policy, "seed_not_frozen")
            from .versions import check_input_versions
            try:
                check_input_versions(json.loads(parent["output_artifacts_json"] or "[]"), parent["execution_workdir"])
            except (ValueError, OSError):
                return cls._pause(store, policy, "input_version_changed")
            if parent["decision"] in {"rejected", "merged"}:
                return cls._pause(store, policy, "branch_closed")
            hypothesis = next((h for h in approved if h["hypothesis_id"] == parent["hypothesis_id"]), None)
            if not hypothesis or hypothesis["revision"] != parent["hypothesis_revision"]:
                return cls._pause(store, policy, "hypothesis_review_required")
            snapshot = json.loads(parent["run_snapshot_json"] or "{}")
            current = ResearchExperimentStore.workflow_run_snapshot(seed.run_id, store.workdir)
            if snapshot.get("template_digest") and current.get("template_digest") != snapshot["template_digest"]:
                return cls._pause(store, policy, "workflow_template_changed")
            expected = snapshot.get("environment", {})
            if parent["execution_mode"] == "shared_workspace" and any(
                    expected.get(k) and current.get("environment", {}).get(k) != expected[k]
                    for k in ("git_commit", "workspace_digest")):
                return cls._pause(store, policy, "execution_environment_changed")
            from ..workflow.registry import WorkflowTemplateRegistry
            template = WorkflowTemplateRegistry.get(seed.template_key)
            if not template:
                return cls._pause(store, policy, "template_unavailable")
            try:
                inputs, original = research_inputs(seed, hypothesis, template.input_contract)
            except ValueError:
                return cls._pause(store, policy, "request_binding_required")
            with store.transaction() as db:
                latest = store.policy(db)
                if latest["revision"] != policy.revision or latest["status"] != "running" or latest["plan_revision"]:
                    return None
                existing = store.one(db, "research_experiments", "parent_experiment_id=? AND workflow_run_id<>''",
                                     parent["experiment_id"], required=False)
            if existing:
                return cls._pause(store, policy, "existing_successor")
            # Legacy-only allocation. No model output or suggestion enters this path.
            metadata = {**dict(seed.metadata or {}), "created_from": "continuous_research",
                        "research_id": research_id, "research_hypothesis_id": hypothesis["hypothesis_id"],
                        "parent_workflow_run_id": seed.run_id, "research_base_request": original,
                        "continuation_id": policy.continuation_id, "continuation_generation": policy.generation}
            metadata.pop("experiment_id", None)
            run = WorkflowRunManager.create_run(template_key=seed.template_key, session_id=seed.session_id,
                                                input_payload=inputs, metadata=metadata, workdir=store.workdir)
            child = ResearchExperimentStore.create_experiment(
                research_id=research_id, hypothesis_id=hypothesis["hypothesis_id"],
                title=f"持续研究第 {policy.runs_started + 1} 轮", reason="既有持续研究控制器在上一轮结束后创建",
                workflow_run_id=run.run_id, parent_experiment_id=parent["experiment_id"],
                execution_mode=parent["execution_mode"], created_by="continuous_research", **owner,
            )
            with store.transaction(write=True) as db:
                row = store.policy(db)
                require_version(row["revision"], policy.revision)
                update_policy(db, row, selected_hypothesis_id=hypothesis["hypothesis_id"],
                              current_experiment_id=child.experiment_id, source_run_id=run.run_id,
                              workspace_key=root_key(store.workdir))
            cls.reconcile(research_id, **owner)
            return WorkflowRunManager.get(run.run_id, workdir=store.workdir)

    @staticmethod
    def _pause(store, policy, reason):
        with store.transaction(write=True, allow_archived=True) as db:
            row = store.policy(db)
            if row["status"] == "running" and row["revision"] == policy.revision:
                update_policy(db, row, status="paused", phase="review_required", stop_reason=reason)

    @classmethod
    def advance_all(cls, workdir: str | None = None) -> list[Any]:
        if not load_research_settings().continuation_active:
            return []
        conn = ResearchEventStore.read_connection(workdir)
        if conn is None:
            return []
        with closing(conn):
            from .schema import schema_version
            extra = (" OR EXISTS (SELECT 1 FROM research_continuation_ops o WHERE o.tenant_id=c.tenant_id "
                     "AND o.user_id=c.user_id AND o.workspace_id=c.workspace_id AND o.research_id=c.research_id "
                     "AND o.kind='dispatch' AND o.state NOT IN ('settled','void'))" if schema_version(conn) >= 29 else "")
            rows = conn.execute("SELECT * FROM research_continuations c WHERE status='running'" + extra).fetchall()
        runs = []
        for row in rows:
            try:
                run = cls.advance(row["research_id"], tenant_id=row["tenant_id"], user_id=row["user_id"],
                                  workspace_id=row["workspace_id"], workdir=workdir)
                if run is not None:
                    runs.append(run)
            except (LookupError, ValueError, PermissionError):
                continue
        return runs
