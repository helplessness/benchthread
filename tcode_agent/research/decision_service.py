"""Research advice lives alongside existing Goal and Workflow state, never in their dispatch path."""
from __future__ import annotations

import json
from pathlib import Path

from ..workflow.manager import WorkflowRunManager
from ..workflow.registry import WorkflowTemplateRegistry
from . import questions
from .config import load_research_settings
from .continuation_store import ACTIVE, ResearchContinuationStore, update_policy
from .decision import RULES_VERSION, DecisionInput, evaluate
from .decision_materials import materials, public_input, save_material
from .decision_models import DecisionPreview, DecisionRecord, DecisionReview, PlanConfirm, PlanDraft
from .decision_schema import SCOPE_WHERE
from .decision_store import Conflict, DecisionStore, digest, insert, prior, receipt, require_version, root_key, uid
from .models import canonical_json, utc_now_iso
from .notifications import publish_decision, record_change
from .questions import decision_view
from .versions import check_input_versions


def _hypothesis(store, db, key, revision):
    item = store.one(db, "research_hypotheses", "hypothesis_id=?", key)
    if item["revision"] != revision or item["status"] not in {"approved", "testing"}:
        raise Conflict("假说已变化或尚未批准，请重新核对")
    return dict(id=key, **{k: item[k] for k in ("revision", "statement", "test_plan", "falsification_condition")})


def _file_facts(exp):
    return {key: sorted([r.get("relative_path", ""), r.get("sha256", "")] for r in json.loads(exp[key]))
            for key in ("input_artifacts_json", "output_artifacts_json")}


def _plan(store, db, draft: PlanDraft):
    current = store.policy(db, required=False)
    exp = store.one(db, "research_experiments", "experiment_id=?", draft.experiment_id)
    primary = _hypothesis(store, db, exp["hypothesis_id"], draft.hypothesis_revision)
    require_version(exp["hypothesis_revision"], draft.hypothesis_revision)
    alternative = None
    if draft.alternative_id:
        if draft.alternative_id == primary["id"]:
            raise ValueError("备选解释必须区别于主假说")
        alternative = _hypothesis(store, db, draft.alternative_id, draft.alternative_revision)
    content = 0
    if draft.question_id:
        q = store.question(db, draft.question_id)
        require_version(q["revision"], draft.question_revision)
        content = q["content_revision"]
    if exp["decision"] in ("rejected", "merged"):
        raise Conflict("原路线已关闭，请选择新的实验设计")
    snapshot = json.loads(exp["run_snapshot_json"])
    known = db.execute(f"SELECT input_id,digest FROM research_decision_inputs WHERE {SCOPE_WHERE} "
                       "AND experiment_id=? ORDER BY input_id", (*store.scope, draft.experiment_id)).fetchall()
    prospective = not (draft.observations_seen or exp["frozen_at"] or json.loads(exp["goal_records_json"]) or known)
    branches = [dict(when="incompatible", action="CHECK_DATA", cost="核对口径"),
                dict(when="insufficient", action="REQUEST_INPUT", cost="补全缺失项"),
                dict(when="met", action=draft.met, target=primary["id"], cost="独立来源" if draft.met == "VERIFY" else "待核实"),
                dict(when="missed", action=draft.missed, target=(alternative or primary)["id"], cost="另核对对照条件")]
    plan = dict(**draft.model_dump(), hypothesis=primary, alternative=alternative, branches=branches,
                question_content_revision=content, prospective=prospective, rules_version=RULES_VERSION,
                source_run_id=exp["workflow_run_id"], template_key=snapshot.get("template_key", ""),
                template_digest=snapshot.get("template_digest", ""), file_facts=_file_facts(exp),
                prior_materials=[list(r) for r in known], experiment_state=exp["status"],
                stop_condition="独立复核后形成限定结论。冲突、材料改变或预算耗尽时交给研究者复核。")
    plan["digest"] = digest([store.scope, plan, (current or {}).get("revision", 0)])
    return dict(plan=plan, preview_digest=plan["digest"], revision=(current or {}).get("revision", 0),
                plan_revision=(current or {}).get("plan_revision", 0) + 1,
                generation=(current or {}).get("generation", 1), take_over=bool(current and not current["plan_revision"]),
                gaps=[] if exp["workflow_run_id"] else ["本地复核需先完成并冻结选定的实验"] if
                load_research_settings().controlled_available else ["无来源工作流，仅生成建议"])


def _external(store, exp, data):
    """Inspect files and run state outside the write transaction."""
    changes = []
    run_id = exp["workflow_run_id"]
    workflow = {"run_id": run_id}
    execution = {"failed": "failed", "cancelled": "cancelled", "completed": "succeeded"}.get(
        exp["status"], "not_started")
    if run_id:
        run = WorkflowRunManager.get(run_id, workdir=store.workdir)
        if not run or any((run.metadata or {}).get(k) not in (None, "", exp[k])
                          for k in ("tenant_id", "user_id", "workspace_id", "experiment_id", "research_id")):
            return "unknown", workflow, ["source_run_unavailable"]
        workflow["status"] = run.status
        execution = {"completed": "succeeded", "failed": "failed", "error": "failed", "cancelled": "cancelled",
                     "canceled": "cancelled", "terminated": "cancelled"}.get(
            run.status, "running" if run.status in ACTIVE else "unknown")
        snapshot = json.loads(exp["run_snapshot_json"])
        if snapshot.get("template_digest"):
            template = WorkflowTemplateRegistry.get(run.template_key)
            if not template or digest(template.to_dict()).split(":")[-1] != snapshot["template_digest"]:
                changes.append("workflow_template_changed")
    try:
        check_input_versions(json.loads(exp["output_artifacts_json"]), exp["execution_workdir"])
        check_input_versions(json.loads(exp["input_artifacts_json"]), exp.get("input_root", store.workdir))
        for item in data:
            if item.get("batch", {}).get("relative_path"):
                check_input_versions([item["batch"]], store.workdir)
    except (ValueError, OSError):
        changes.append("input_version_changed")
    return execution, workflow, changes


def _select_inputs(db, store, plan, ids):
    all_items = materials(db, store)
    selected = []
    for key in dict.fromkeys(ids):
        item = all_items.get(key)
        if not item or item["source_type"] in ("withdraw", "reference"):
            raise LookupError("所选材料不存在或不提供原始观察")
        if item["experiment_id"] != plan["experiment_id"] and item["role"] not in ("baseline", "independent"):
            raise Conflict("所选批次不属于本实验")
        selected.append(item)
    if not ids:
        eligible = [m for m in all_items.values() if m["experiment_id"] == plan["experiment_id"]
                    and not m["stale"] and m["source_type"] not in ("withdraw", "reference")]
        selected = [m for m in eligible if m["role"] == "observation" and m.get("batch")]
        if len(selected) == 1 and not selected[0].get("baseline_id"):
            baselines = [b for b in eligible if b["role"] == "baseline"]
            if len(baselines) == 1:
                selected.extend(baselines)
    for item in list(selected):
        if item.get("baseline_id"):
            base = all_items.get(item["baseline_id"])
            if not base:
                raise Conflict("所选材料的基线已不可用")
            if base["input_id"] not in {r["input_id"] for r in selected}:
                selected.append(dict(base, role="baseline"))
    if sum(m["role"] == "baseline" for m in selected) > 1 or sum(m["role"] == "independent" for m in selected) > 1:
        raise Conflict("一次请选择一份基线和一份独立复核材料")
    return sorted(selected, key=lambda r: r["input_id"])


def _collect(db, store, cmd):
    policy = store.policy(db)
    require_version(policy["plan_revision"], cmd.plan_revision)
    plan = json.loads(store.one(db, "research_plans", "continuation_id=? AND generation=? AND plan_revision=?",
                                policy["continuation_id"], policy["generation"], cmd.plan_revision)["body"])
    exp = store.one(db, "research_experiments", "experiment_id=?", plan["experiment_id"])
    if exp["parent_experiment_id"] and json.loads(exp["execution_manifest_json"]).get("inputs_from_parent"):
        exp["input_root"] = store.one(db, "research_experiments", "experiment_id=?", exp["parent_experiment_id"],
                                     columns="execution_workdir")["execution_workdir"]
    states = {}
    for h in [plan["hypothesis"], plan["alternative"]]:
        if h:
            states[h["id"]] = store.one(db, "research_hypotheses", "hypothesis_id=?", h["id"],
                                        columns="revision,status", required=False) or {}
    changes = []
    if plan["question_id"] and store.question(db, plan["question_id"])["content_revision"] != plan["question_content_revision"]:
        changes.append("question_changed")
    if plan["source_run_id"] and plan["source_run_id"] != exp["workflow_run_id"]:
        changes.append("run_binding_changed")
    if plan["file_facts"]["input_artifacts_json"] != _file_facts(exp)["input_artifacts_json"]:
        changes.append("input_version_changed")
    if exp["created_by"] == "research_dispatch":
        from .provenance import derived_stale
        if derived_stale(db, store, exp["experiment_id"]):
            changes.append("evidence_invalidated")
    selected = _select_inputs(db, store, plan, cmd.input_ids)
    # Detect changes between file inspection and the short append transaction.
    stamp = digest([plan["digest"], states, changes, exp["workflow_run_id"], exp["status"], exp["decision"],
                    _file_facts(exp), [(m["input_id"], m["digest"], m["stale"], m.get("review_digest")) for m in selected]])
    return policy, plan, exp, states, selected, changes, stamp


def _round(plan, generation):
    return digest([generation, plan["experiment_id"], plan["source_run_id"], plan["step_id"], 1])


class DecisionService:
    def __init__(self, **owner):
        self.store = DecisionStore(**owner)

    def require(self, mode="suggest"):
        current = load_research_settings().mode_for(self.store.tenant_id, self.store.user_id)
        if current == "off" or (current == "shadow" and mode != "shadow"):
            raise PermissionError("当前服务未开放研究建议")

    def preview_plan(self, draft: PlanDraft):
        self.require(draft.mode)
        with self.store.transaction() as db:
            return _plan(self.store, db, draft)

    def confirm(self, cmd: PlanConfirm):
        self.require()
        if cmd.plan.mode != "suggest":
            raise PermissionError("影子对照不保存正式计划")
        s, req = self.store, cmd.model_dump()
        s.prepare_write()
        with s.transaction() as db:
            replay = prior(db, s.scope, cmd.operation_id, "plan", req)
            if replay is not None:
                return replay
        policy = ResearchContinuationStore.get(s.research_id, **s.owner)
        if policy and not policy.plan_revision and (not cmd.take_over or policy.active_runs != 0):
            raise Conflict("请核对在途运行并明确接管旧续跑")
        with s.transaction(write=True) as db:
            replay = prior(db, s.scope, cmd.operation_id, "plan", req)
            if replay is not None:
                return replay
            preview = _plan(s, db, cmd.plan)
            require_version(preview["revision"], cmd.expected_revision)
            if preview["preview_digest"] != cmd.preview_digest:
                raise Conflict("计划、输入或假说已变化，请重新预览")
            plan = preview["plan"]
            previous = s.policy(db, required=False)
            now = utc_now_iso()
            values = dict(status="paused", phase="plan_ready", stop_reason="plan_ready", current_decision_id="",
                          source_run_id=plan["source_run_id"], current_experiment_id=plan["experiment_id"],
                          selected_hypothesis_id=plan["hypothesis"]["id"], plan_revision=preview["plan_revision"],
                          workspace_key=root_key(s.workdir))
            if previous:
                from .execution import pending_op, revoke
                if pending_op(db, s):
                    raise Conflict("请先核对原来在途的执行记录")
                revoke(db, s, "研究计划已变化", reset=True)
                if previous["status"] == "stopped" or previous["phase"] == "user_paused":
                    values.update({k: previous[k] for k in ("status", "phase", "stop_reason")})
                if not previous["plan_revision"] and not previous["started_at"]:
                    values["started_at"] = previous["created_at"]
                update_policy(db, previous, **values)
            else:
                insert(db, "research_continuations", s.scope, continuation_id=uid("continuation"), **values,
                       **plan["limits"], idempotency_key=cmd.operation_id, created_at=now, updated_at=now)
            row = s.policy(db)
            insert(db, "research_plans", s.scope, continuation_id=row["continuation_id"],
                   generation=row["generation"], plan_revision=row["plan_revision"], mode="suggest",
                   question_id=plan["question_id"], question_revision=plan["question_content_revision"],
                   root_experiment_id=plan["experiment_id"], source_run_id=plan["source_run_id"],
                   body=canonical_json(plan), digest=plan["digest"], approved_by=s.user_id, confirmed_at=now)
            result = dict(plan=plan, plan_revision=row["plan_revision"], revision=row["revision"], generation=row["generation"])
            receipt(db, s.scope, cmd.operation_id, "plan", req, result, generation=row["generation"])
            record_change(db, s, subject_id=row["continuation_id"], subject_type="research_plan",
                          kind="plan_confirmed", event_id=cmd.operation_id)
            return result

    def current_plan(self, revision=0):
        s = self.store
        with s.transaction() as db:
            policy = s.policy(db, required=False)
            if not policy or not policy["plan_revision"]:
                return {"plan": None, "revision": (policy or {}).get("revision", 0)}
            row = s.one(db, "research_plans", "continuation_id=? AND generation=? AND plan_revision=?",
                        policy["continuation_id"], policy["generation"], revision or policy["plan_revision"])
            return dict(plan=json.loads(row["body"]), plan_revision=row["plan_revision"], revision=policy["revision"],
                        generation=policy["generation"], confirmed_at=row["confirmed_at"], approved_by=row["approved_by"])

    def save_input(self, cmd, session=None):
        self.require()
        return save_material(self.store, cmd, session=session)

    def inputs(self, *, experiment_id="", question_id="", input_id="", cursor=0, limit=50):
        with self.store.transaction() as db:
            all_items = materials(db, self.store)
            if input_id:
                if input_id not in all_items:
                    raise LookupError("材料不可用")
                return public_input(all_items[input_id], detail=True)
            items = [m for m in reversed(all_items.values())
                     if (not cursor or m["sequence"] < cursor) and (not experiment_id or m["experiment_id"] == experiment_id)
                     and (not question_id or m["question_id"] == question_id)]
            return dict(items=[public_input(r) for r in items[:limit]],
                        next_cursor=items[limit-1]["sequence"] if len(items) > limit else None)

    def _evaluate(self, cmd: DecisionPreview, *, goal=None):
        self.require()
        s = self.store
        with s.transaction() as db:
            policy, plan, exp, states, selected, changes, stamp = _collect(db, s, cmd)
        execution, workflow, external = _external(s, exp, selected)
        body = evaluate(DecisionInput(
            plan=plan, materials=selected, hypotheses=states, execution=execution, disposition=exp["decision"],
            changes=tuple(changes + external), proposal=cmd.proposal.model_dump() if cmd.proposal else None,
            goal=goal or {}, workflow=workflow,
        ))
        body["plan_revision"] = cmd.plan_revision
        from .provenance import snapshot
        body["_snapshot"] = dict(reviews=snapshot(selected), hypotheses=states, changes=changes + external, selection=cmd.input_ids,
                                 stale=[m["input_id"] for m in selected if m["stale"]],
                                 roles={m["input_id"]: m["role"] for m in selected})
        return body, stamp, policy, plan

    def preview(self, cmd):
        body, _, policy, _ = self._evaluate(cmd)
        body.pop("_snapshot", None)
        return dict(decision=body, revision=policy["revision"], preview_digest=body["input_digest"])

    def start(self, payload):
        self.require()
        if not payload.operation_id or payload.expected_revision is None:
            raise Conflict("请刷新并确认当前的计划与版本")
        with self.store.transaction() as db:
            row = self.store.policy(db)
            require_version(row["generation"], payload.generation)
            if payload.source_experiment_id and payload.source_experiment_id != row["current_experiment_id"]:
                raise Conflict("来源实验已变化")
            if any(getattr(payload, k) != row[k] for k in ("max_runs", "max_minutes", "max_tokens",
                                                            "max_cost_micros", "max_tool_calls", "max_failures")):
                raise Conflict("请先确认新的预算，不可重开周期")
        result = self.record(DecisionRecord(operation_id=payload.operation_id, expected_revision=payload.expected_revision,
                                            plan_revision=payload.plan_revision, input_ids=payload.input_ids), start=True)
        return {**result, "continuation": ResearchContinuationStore.get(
            self.store.research_id, **self.store.owner).to_dict()}

    def record(self, cmd: DecisionRecord, *, goal=None, start=False, exit_record=None):
        self.require()
        s, req = self.store, dict(cmd.model_dump(), goal=goal, start=start)
        if exit_record:
            req["model_exit"] = exit_record
        s.prepare_write()
        with s.transaction() as db:
            replay = prior(db, s.scope, cmd.operation_id, "evaluate", req)
            if replay is not None:
                return replay
        body, stamp, policy, plan = self._evaluate(cmd, goal=goal)
        if exit_record and exit_record.get("invalid"):
            body["proposal_status"] = "invalid"
        if cmd.preview_digest and body["input_digest"] != cmd.preview_digest:
            raise Conflict("本次依据已改变，请重新检查")
        with s.transaction(write=True) as db:
            replay = prior(db, s.scope, cmd.operation_id, "evaluate", req)
            if replay is not None:
                return replay
            current, *_, fresh = _collect(db, s, cmd)
            require_version(current["revision"], cmd.expected_revision)
            if fresh != stamp:
                raise Conflict("材料或版本已变化，请刷新后重查")
            if start and current["phase"] in ("user_paused", "user_stopped", "budget_exhausted"):
                raise Conflict("策略已暂停或停止，可单独查看判断")
            old = s.decision(db, current["current_decision_id"]) if current["current_decision_id"] else None
            previous = json.loads(old["body"]) if old else None
            if previous:
                body["previous"] = {k: previous.get(k) for k in ("action", "summary", "required_information")}
            saved, new = s.append_decision(
                db, kind="evaluate", body=body, input_digest=body["input_digest"], rules_version=RULES_VERSION,
                question_id=plan["question_id"], question_revision=plan["question_content_revision"],
                continuation_id=current["continuation_id"], generation=current["generation"],
                round_key=_round(plan, current["generation"]), plan_revision=cmd.plan_revision,
            )
            updates = {}
            if new:
                from .execution import pending_op, revoke
                if pending_op(db, s):
                    raise Conflict("请先核对原执行的结果，再保存新判断")
                revoke(db, s, "研究判断已变化")
                updates["current_decision_id"] = saved["decision_id"]
                if current["phase"] != "user_paused" and current["status"] != "stopped":
                    updates.update(phase=body["phase"], status="paused", stop_reason=body["reason_codes"][0])
                publish_decision(db, s, saved, title=plan["purpose"], previous=previous)
            if start and not current["started_at"]:
                updates["started_at"] = utc_now_iso()
            update_policy(db, current, **updates)
            result = dict(decision=decision_view(saved), revision=s.policy(db)["revision"], duplicate=not new)
            if exit_record:
                receipt(db, s.scope, "@exit:" + cmd.operation_id, "goal_exit", exit_record,
                        dict(**exit_record, proposal_status=body["proposal_status"], proposal=body["proposal"],
                             input_ids=body["input_ids"]), decision_id=saved["decision_id"])
            receipt(db, s.scope, cmd.operation_id, "evaluate", req, result,
                    generation=current["generation"], decision_id=saved["decision_id"])
        if new:
            from .execution import after_decision
            after_decision(s, saved)
        return result

    def decisions(self, *, question_id="", experiment_id="", cursor=0, limit=50, decision_id=""):
        s = self.store
        with s.transaction() as db:
            if decision_id:
                row = s.decision(db, decision_id)
                item = decision_view(row)
                newer = s.one(db, "research_route_decisions", "supersedes_id=?", decision_id,
                              columns="decision_id", required=False)
                item["superseded_by"] = newer["decision_id"] if newer else ""
                exits = db.execute(f"SELECT response_ref FROM research_continuation_ops WHERE {SCOPE_WHERE} "
                                   "AND decision_id=? AND kind='goal_exit' ORDER BY sequence DESC LIMIT 10",
                                   (*s.scope, decision_id))
                item["model_exits"] = [json.loads(r[0]) for r in exits]
                return item
            query = f"SELECT * FROM research_route_decisions WHERE {SCOPE_WHERE} "
            params = [*s.scope]
            if cursor:
                query += "AND sequence<? "
                params.append(cursor)
            if question_id:
                query += "AND question_id=? "
                params.append(question_id)
            if experiment_id:
                query += "AND json_extract(body,'$.experiment_id')=? "
                params.append(experiment_id)
            rows = db.execute(query + "ORDER BY sequence DESC LIMIT ?", (*params, limit+1)).fetchall()
            return dict(items=[decision_view(r, compact=True) for r in rows[:limit]],
                        next_cursor=rows[limit-1]["sequence"] if len(rows) > limit else None)

    def review(self, decision_id, cmd: DecisionReview):
        self.require()
        s, request = self.store, dict(cmd.model_dump(), decision_id=decision_id)
        s.prepare_write()
        with s.transaction() as db:
            replay = prior(db, s.scope, cmd.operation_id, "review", request)
            if replay is not None:
                return replay
            original = s.decision(db, decision_id)
        before = json.loads(original["body"])
        if original["input_digest"] != cmd.input_digest:
            raise Conflict("依据已改变，请刷新后查看")
        if cmd.action == "accept" and before["quality"] == "stale":
            raise Conflict("原材料已失效，请先重新检查")
        check = None
        if original["continuation_id"] and cmd.action == "accept":
            # Empty selection means "current eligible batches". Freezing the auto-picked
            # ids would silently accept an outdated result after another batch was saved.
            selection = before.get("_snapshot", {}).get("selection", before["input_ids"])
            check = DecisionPreview(plan_revision=original["plan_revision"], input_ids=selection)
            now, stamp, *_ = self._evaluate(check, goal=before.get("goal"))
            if now["input_digest"] != cmd.input_digest:
                raise Conflict("假说、运行或材料已改变，请先重查")
        with s.transaction(write=True) as db:
            replay = prior(db, s.scope, cmd.operation_id, "review", request)
            if replay is not None:
                return replay
            row = s.decision(db, decision_id)
            require_version(row["revision"], cmd.expected_revision)
            if row["kind"] == "review":
                raise Conflict("该判断已处理")
            if row["continuation_id"]:
                policy = s.policy(db)
                if policy["current_decision_id"] != decision_id or policy["plan_revision"] != row["plan_revision"]:
                    raise Conflict("当前计划或判断已经改变")
                if check and _collect(db, s, check)[-1] != stamp:
                    raise Conflict("当前材料已改变")
            else:
                question = s.question(db, row["question_id"])
                require_version(question["content_revision"], row["question_revision"])
                if cmd.action == "accept":
                    fresh = questions.evaluate_question(db, s, question)
                    if fresh["input_digest"] != cmd.input_digest:
                        raise Conflict("相关材料已变化，请先重新检查")
            body = {**before, "review": {"action": cmd.action, "reason": cmd.reason, "actor": s.user_id,
                                         "reviewed_at": utc_now_iso()}, "execution_ref": None}
            saved, _ = s.append_decision(
                db, kind="review", body=body, actor=s.user_id, expected_parent=decision_id,
                **{k: row[k] for k in ("input_digest", "rules_version", "question_id", "question_revision",
                                       "continuation_id", "generation", "round_key", "plan_revision")})
            if row["continuation_id"]:
                from .execution import pending_op, revoke
                if pending_op(db, s):
                    raise Conflict("请先核对原来在途的执行记录")
                revoke(db, s, "已复核原判断", reset=cmd.action != "accept")
                updates = dict(current_decision_id=saved["decision_id"])
                if cmd.action == "close_route" and policy["phase"] != "user_paused":
                    updates.update(status="stopped", phase="route_closed", stop_reason="route_closed")
                update_policy(db, policy, **updates)
            record_change(db, s, subject_id=decision_id, subject_type="route_decision",
                          event_id=cmd.operation_id, kind="review_" + cmd.action)
            db.execute(f"UPDATE research_notices SET pending=0,decision_id=? WHERE {SCOPE_WHERE} "
                       "AND decision_id=? AND action_id=''", (saved["decision_id"], *s.scope, decision_id))
            result = dict(decision=decision_view(saved))
            receipt(db, s.scope, cmd.operation_id, "review", request, result, decision_id=saved["decision_id"])
        if cmd.action == "accept" and row["continuation_id"]:
            from .execution import after_decision
            after_decision(s, saved)
        return result

    @classmethod
    def start_with_question(cls, owner, cmd):
        """One explicit action. No session import, legacy policy or automatic analysis grant."""
        from .decision_models import TrackQuestion
        scope = [owner[k] for k in ("tenant_id", "user_id", "workspace_id")]
        pid = "research-" + digest([*scope, cmd.operation_id]).removeprefix("sha256:")[:32]
        service = cls(research_id=pid, **owner)
        service.require()
        question = TrackQuestion(text=cmd.text, purpose="核对可用于回答这个问题的材料",
                                 operation_id="first:" + cmd.operation_id)
        return dict(research_id=pid, **questions.track(service.store, question, initial=True))

    def track(self, cmd):
        self.require()
        return questions.track(self.store, cmd)

    def question_action(self, qid, cmd):
        self.require()
        return questions.act(self.store, qid, cmd)
