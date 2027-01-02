"""Durable, fenced execution of one explicitly authorized local research step.

The workflow's stage_started record is the local receiver's acceptance point.
Only the original ID is recovered. Unrecognized files are never overwritten.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import HTTPException

from ..maintenance import paths
from ..workflow.manager import WorkflowRunManager as Runs, research_write
from . import execution as consent
from .continuation_store import update_policy
from .decision_schema import SCOPE_WHERE
from .decision_store import Conflict, DecisionStore, digest, insert, uid
from .execution_contract import COST, REPORT, STAGE, TEMPLATE, calculate, template
from .experiment_execution import ExperimentExecutionManager
from .experiment_store import ResearchExperimentStore as Experiments
from .models import canonical_json, utc_now_iso
from .notifications import publish, record_change
from .schema import schema_version
from .versions import record_file, version_root


class Uncertain(ValueError):
    """Quarantine without resubmitting or changing the suspect file."""


class LostClaim(ValueError):
    pass


def _boundary(label, work):
    """Named durability boundaries for crash and concurrency tests."""


def _until():
    return (datetime.now(timezone.utc) + timedelta(seconds=90)).isoformat()


def _consented(db, s, offer, spec, *, allocated=False):
    policy, pref = consent.verify(db, s, spec, allocated=allocated)
    if (
        policy["status"] != "running"
        or policy["phase"] != "dispatching"
        or offer["state"] in {"withdrawn", "rejected"}
        or offer["binding"] != digest(spec)
    ):
        raise Conflict("执行申请已撤销或变更")
    proof = s.one(
        db,
        consent.OPS,
        "kind='consent' AND operation_id=? AND binding_digest=?",
        "@consent:" + offer["offer_id"],
        offer["binding"],
    )
    decision = json.loads(proof["response_ref"])
    if decision["actor"] != s.user_id or decision["notice_id"] != offer["notice_id"]:
        raise Conflict("执行权限不符")
    if any(goal["waiting"] for goal in spec["goals"]):
        raise Conflict("目标仍有待办")
    if any(goal["handoff"] for goal in spec["goals"]):
        s.one(
            db,
            consent.OPS,
            "kind='goal_handoff' AND operation_id=? AND binding_digest=?",
            "@handoff:" + offer["offer_id"],
            offer["binding"],
        )
    if decision["mode"] == "limited":
        if not consent.can_auto(pref, spec, counted=allocated):
            raise Conflict("授权已到期、超次或不再适用")
    elif decision["mode"] != "once":
        raise Conflict("缺少本次确认")
    return policy, decision["mode"]


def _candidate(db, s, completed_run_id):
    if schema_version(db) < 29:
        return None, None
    op = consent.pending_op(db, s)
    if op:
        if completed_run_id and completed_run_id != op["reserved_run_id"]:
            return None, None
        return op, s.one(db, consent.OFFERS, "dispatch_id=?", op["operation_id"])
    if completed_run_id:  # an ordinary or late callback has no power to start new work
        return None, None
    return None, s.one(db, consent.OFFERS, "generation>0 AND state='approved' ORDER BY sequence LIMIT 1", required=False)


def _reserve(s, completed_run_id):
    with s.transaction(write=True) as db:
        op, offer = _candidate(db, s, completed_run_id)
        if not offer:
            return None
        spec = json.loads(offer["specification"])
        if op:
            # The cooperating process lock has been acquired. A dead owner's
            # expired/stale SQL lease can now be fenced off immediately.
            db.execute(
                f"UPDATE {consent.OPS} SET claim_epoch=claim_epoch+1,lease_until=? WHERE {SCOPE_WHERE} "
                "AND operation_id=? AND claim_epoch=?",
                (_until(), *s.scope, op["operation_id"], op["claim_epoch"]),
            )
            op = consent.pending_op(db, s)
        else:
            try:
                policy, mode = _consented(db, s, offer, spec)
            except (Conflict, LookupError):
                consent.transition(db, s, offer, "withdrawn", "许可或研究状态已变化")
                return None
            key, now = "@dispatch:" + uid("local"), utc_now_iso()
            insert(
                db,
                consent.OPS,
                s.scope,
                operation_id=key,
                kind="dispatch",
                request_digest=digest(spec["payload"]),
                round_key=spec["round_key"],
                generation=policy["generation"],
                decision_id=offer["decision_id"],
                state="reserved",
                claim_epoch=1,
                lease_until=_until(),
                binding_digest=offer["binding"],
                reserved_experiment_id=uid("exp"),
                reserved_run_id=uid("wf-study"),
                response_ref=canonical_json(dict(offer_id=offer["offer_id"], mode=mode, reserved=COST)),
                created_at=now,
                updated_at=now,
            )
            consent.transition(db, s, offer, "reserved", dispatch_id=key)
            op = consent.pending_op(db, s)
        return Work(
            s,
            op["operation_id"],
            op["reserved_run_id"],
            op["reserved_experiment_id"],
            op["claim_epoch"],
            op["binding_digest"],
            spec,
        )


@dataclass(frozen=True)
class Work:
    s: DecisionStore
    key: str
    run_id: str
    experiment_id: str
    epoch: int
    binding: str
    spec: dict

    @property
    def directory(self):
        project = re.sub(r"[^A-Za-z0-9_.-]", "-", self.s.research_id)
        if project in {"", ".", ".."} or not re.fullmatch(r"exp-[0-9a-f]{32}", self.experiment_id):
            raise Uncertain("原实验位置无法核实")
        return Path(self.s.workdir).resolve() / ".tcode" / "research" / "runs" / project / self.experiment_id

    def held(self, db):
        op = consent.pending_op(db, self.s)
        if not op or op["operation_id"] != self.key or op["claim_epoch"] != self.epoch:
            raise LostClaim("当前运行已交给另一进程核对")
        if (
            op["binding_digest"] != self.binding
            or op["reserved_run_id"] != self.run_id
            or op["reserved_experiment_id"] != self.experiment_id
            or self.binding != digest(self.spec)
            or op["request_digest"] != digest(self.spec["payload"])
        ):
            raise Uncertain("预留记录不符")
        offer = self.s.one(db, consent.OFFERS, "dispatch_id=?", self.key)
        if offer["binding"] != self.binding or digest(json.loads(offer["specification"])) != self.binding:
            raise Uncertain("原审批内容不符")
        return op, offer

    def fence(self):
        with self.s.transaction() as db:
            self.held(db)

    def change(self, db, state, reason="", **fields):
        op, offer = self.held(db)
        data = dict(json.loads(op["response_ref"]), **fields)
        db.execute(
            f"UPDATE {consent.OPS} SET state=?,lease_until=?,response_ref=?,updated_at=? "
            f"WHERE {SCOPE_WHERE} AND operation_id=? AND claim_epoch=?",
            (
                state,
                "" if state in ("uncertain", "settled", "void") else _until(),
                canonical_json(data),
                utc_now_iso(),
                *self.s.scope,
                self.key,
                self.epoch,
            ),
        )
        consent.transition(db, self.s, offer, state, reason)

    def preflight(self, *, allocated=False):
        if digest(consent.resolve(self.s, allocated=allocated)) != self.binding:
            raise Conflict("授权范围、模板或材料已变化")
        with self.s.transaction() as db:
            _, offer = self.held(db)
            _consented(db, self.s, offer, self.spec, allocated=allocated)

    def metadata(self):
        return dict(
            tenant_id=self.s.tenant_id,
            user_id=self.s.user_id,
            workspace_id=self.s.workspace_id,
            research_id=self.s.research_id,
            research_dispatch=self.key,
            created_from="research_dispatch",
            binding_digest=self.binding,
            experiment_id=self.experiment_id,
            execution_workdir=str(self.directory),
            plan_revision=self.spec["plan_revision"],
            decision_id=self.spec["decision_id"],
        )

    def read(self):
        path = Path(self.s.workdir).resolve() / ".tcode" / "workflow" / "runs" / (self.run_id + ".json")
        if (
            not re.fullmatch("wf-study-[0-9a-f]{32}", self.run_id)
            or path.resolve() != path
            or path.is_symlink()
            or self.directory.resolve() != self.directory
        ):
            raise Uncertain("原运行路径不能核对")
        if not path.exists():
            return None
        if not path.is_file() or path.stat().st_nlink != 1 or path.stat().st_size > 8_000_000:
            raise Uncertain("原运行文件无法验证")
        run = Runs.get(self.run_id, workdir=self.s.workdir)
        if (
            not run
            or run.run_id != self.run_id
            or run.template_key != TEMPLATE
            or run.session_id
            or any(run.metadata.get(k) != v for k, v in self.metadata().items())
            or digest(run.metadata.get("template_snapshot")) != self.spec["template"]
            or digest(run.input_payload) != digest(self.spec["payload"])
            or len(run.stage_states) != 1
            or run.stage_states[0].stage_id != STAGE
        ):
            raise Uncertain("已有同名记录与原申请不符，已保留现场")
        stage = run.stage_states[0]
        started = sum(e.kind == "stage_started" for e in run.events)
        if (
            (run.status, stage.status)
            not in {
                ("queued", "pending"),
                ("running", "running"),
                ("validating", "validating"),
                ("completed", "committed"),
            }
            or started != int(stage.status != "pending")
            or stage.attempt != started
            or (
                started
                and (
                    not run.metadata.get("research_ready")
                    or stage.metadata.get("research_acceptance") != self.binding
                )
            )
        ):
            raise Uncertain("原阶段缺少可核实的受理记录")
        return run

    def directory_for_run(self):
        base = self.directory
        if base.resolve() != base or base.is_symlink():
            raise Uncertain("实验目录发生变化")
        self.fence()
        if not base.exists():
            ExperimentExecutionManager.prepare(
                research_id=self.s.research_id,
                experiment_id=self.experiment_id,
                workspace=self.s.workdir,
                mode="isolated_directory",
            )
        if not base.is_dir() or not (base.stat().st_mode & 0o222):
            raise Uncertain("实验目录不可写")
        marker = base / ".binding"
        if marker.exists():
            if paths.read_json(marker) != dict(key=self.key, binding=self.binding):
                raise Uncertain("实验目录与原申请不匹配")
        else:
            if any(base.iterdir()):
                raise Uncertain("已有同名实验目录，未覆盖")
            paths.write_json(marker, dict(key=self.key, binding=self.binding))
        _boundary("directory", self)

    def prepare(self, run):
        self.preflight()
        self.directory_for_run()
        if not run:
            if self.spec["template"] != digest(template().to_dict(include_prompt_content=True)):
                raise Conflict("本地模板版本已变化")
            run = Runs.create_run_from_template(
                template=template(),
                run_id=self.run_id,
                session_id="",
                input_payload=self.spec["payload"],
                metadata=dict(self.metadata(), research_ready=False),
                workdir=self.s.workdir,
            )
        _boundary("file", self)
        if run.status != "queued" or run.metadata.get("research_ready") is not False:
            raise Uncertain("运行状态早于关联记录")
        with self.s.transaction(write=True) as db:
            self.change(db, "prepared", file_digest=digest(run.to_dict()))
        _boundary("prepared", self)

    def link(self):
        s, spec = self.s, self.spec
        self.preflight()
        run = self.read()
        if not run:
            raise Uncertain("已准备的运行文件缺失")
        target = spec["target"]
        manifest = dict(
            mode="isolated_directory",
            workdir=str(self.directory),
            base_commit="",
            state="active",
            operation_id=self.key,
            binding_digest=self.binding,
            decision_id=spec["decision_id"],
        )
        _boundary("before_link", self)
        with s.transaction(write=True) as db:
            op, offer = self.held(db)
            policy, mode = _consented(db, s, offer, spec)
            if json.loads(op["response_ref"])["file_digest"] != digest(run.to_dict()):
                raise Uncertain("运行文件在关联前已变化")
            parent = s.one(
                db,
                "research_experiments",
                "experiment_id=? AND frozen_at=? AND status='completed'",
                spec["source_experiment_id"],
                spec["source_frozen_at"],
            )
            Experiments.insert_prepared(
                db,
                scope=s.scope,
                experiment_id=self.experiment_id,
                hypothesis_id=target["id"],
                hypothesis_revision=target["revision"],
                title=spec["title"],
                reason=spec["purpose"],
                workflow_run_id=self.run_id,
                source_experiment_id=parent["experiment_id"],
                created_by="research_dispatch",
                parent_experiment_id=parent["experiment_id"]
                if target["id"] == parent["hypothesis_id"]
                else None,
                execution=manifest,
                snapshot=dict(
                    workflow_run_id=self.run_id,
                    template_key=TEMPLATE,
                    template_digest=spec["template"],
                    status="queued",
                ),
                inputs=[],
                now=utc_now_iso(),
                managed=True,
            )
            from .provenance import edge

            source = s.decision(db, spec["decision_id"])
            edge(
                db,
                s,
                ("decision", source["decision_id"], source["revision"]),
                ("experiment", self.experiment_id, target["revision"]),
                "derived",
                "受控后继",
            )
            if mode == "limited":
                db.execute(f"UPDATE {consent.PREFERENCES} SET used=used+1 WHERE {SCOPE_WHERE}", s.scope)
            update_policy(db, policy, runs_started=policy["runs_started"] + 1)
            self.change(db, "linked", allocated=True)
        _boundary("linked", self)

    def linked(self, db):
        row = self.s.one(
            db,
            "research_experiments",
            "experiment_id=? AND workflow_run_id=? AND created_by='research_dispatch'",
            self.experiment_id,
            self.run_id,
            required=False,
        )
        if (
            not row
            or json.loads(row["execution_manifest_json"]).get("binding_digest") != self.binding
            or row["execution_workdir"] != str(self.directory)
            or row["hypothesis_id"] != self.spec["target"]["id"]
            or row["hypothesis_revision"] != self.spec["target"]["revision"]
        ):
            raise Uncertain("原实验关联缺失或已变化")
        return row

    def ready(self):
        self.preflight(allocated=True)
        with self.s.transaction() as db:
            op, _ = self.held(db)
            self.linked(db)
        run = self.read()
        if not run or run.status != "queued":
            raise Uncertain("请先核对原运行文件")
        _boundary("before_ready", self)
        if not run.metadata.get("research_ready"):
            if digest(run.to_dict()) != json.loads(op["response_ref"])["file_digest"]:
                raise Uncertain("原运行文件已变化")
            run.metadata["research_ready"] = True
            run = Runs._save(run, self.s.workdir, expected_version=run.version)
        _boundary("ready_file", self)
        with self.s.transaction(write=True) as db:
            self.change(db, "ready", ready_digest=digest(run.to_dict()))
        _boundary("ready", self)

    def accept(self, run):
        """Hold the final SQL compare-and-set through the durable local stage claim only."""
        from ..server.research_authority import binding

        s = self.s
        _boundary("before_send", self)
        self.preflight(allocated=True)
        with Runs._LOCK, s.transaction(write=True) as db:
            op, offer = self.held(db)
            self.linked(db)
            policy, _ = _consented(db, s, offer, self.spec, allocated=True)
            if op["state"] != "ready" or binding(s) != self.spec["authority"]:
                raise Conflict("运行尚未就绪，或执行许可已变化")
            fresh = self.read()
            if (
                not fresh
                or not fresh.metadata.get("research_ready")
                or fresh.version != run.version
                or digest(fresh.to_dict()) != json.loads(op["response_ref"])["ready_digest"]
            ):
                raise Uncertain("工作流在确认后发生变化")
            run = Runs.mark_stage_running(
                self.run_id,
                STAGE,
                workdir=s.workdir,
                expected_version=fresh.version,
                metadata=dict(research_acceptance=self.binding, claim_epoch=self.epoch),
            )
            _boundary("receiver_accepted", self)
            self.accepted(db, policy, run)
        _boundary("accepted", self)
        return True

    def accepted(self, db, policy, run):
        op, _ = self.held(db)
        if json.loads(op["response_ref"]).get("accepted_at"):
            return
        if run.stage_states[0].metadata.get("research_acceptance") != self.binding:
            raise Uncertain("本地回执缺少原受理号")
        self.linked(db)
        db.execute(
            f"UPDATE research_experiments SET status='running',updated_at=? WHERE {SCOPE_WHERE} "
            "AND experiment_id=? AND status='planned'",
            (utc_now_iso(), *self.s.scope, self.experiment_id),
        )
        db.execute(
            f"UPDATE research_hypotheses SET status='testing',updated_at=? WHERE {SCOPE_WHERE} "
            "AND hypothesis_id=? AND status='approved'",
            (utc_now_iso(), *self.s.scope, self.spec["target"]["id"]),
        )
        if policy["status"] == "running":
            update_policy(db, policy, phase="executing")
        self.change(db, "dispatched", accepted_at=utc_now_iso(), acceptance=run.stage_states[0].idempotency_key)

    def finish(self):
        # Once accepted, a pause can only stop later allocations. No external
        # call can be repeated by this recovery path. Re-read a saved draft first.
        run = self.read()
        if not run or run.status == "queued":
            raise Uncertain("原号受理状态待核对")
        with self.s.transaction(write=True, allow_archived=True) as db:
            self.accepted(db, self.s.policy(db), run)
        if run.status == "running":
            result = calculate(run.input_payload)
            run = Runs.mark_stage_validating(
                self.run_id,
                STAGE,
                workdir=self.s.workdir,
                expected_version=run.version,
                draft_result=result,
                metadata=dict(result_digest=digest(result)),
            )
            _boundary("validating", self)
        stage = run.stage_states[0]
        result = stage.draft_result if run.status == "validating" else stage.committed_result
        if (
            not result
            or result.get("input_digest") != digest(self.spec["payload"])
            or digest(result) != stage.metadata.get("result_digest")
            or result != calculate(self.spec["payload"])
        ):
            raise Uncertain("本地复核产物与原输入不符")
        target = self.directory / REPORT
        if target.is_symlink() or paths.read_json(self.directory / ".binding") != dict(
            key=self.key, binding=self.binding
        ):
            raise Uncertain("复核产物目录已改变")
        if not target.exists() and run.status == "validating":
            self.fence()
            paths.write_json(target, result)
        if paths.read_json(target) != result:
            raise Uncertain("复核产物不可核对，原文件保持不变")
        artifact = record_file(
            self.directory, REPORT, archive=version_root(self.s.workdir, self.s.scope[:3], self.s.research_id)
        )
        if run.status == "validating":
            run = Runs.mark_stage_committed(
                self.run_id,
                STAGE,
                result_summary=result["summary"],
                artifact_refs={"review": REPORT},
                validation_report=dict(ok=True, sha256=artifact["sha256"]),
                workdir=self.s.workdir,
                expected_version=run.version,
            )
        if run.stage_states[0].validation_report.get("sha256") != artifact["sha256"]:
            raise Uncertain("原始产物摘要不匹配")
        _boundary("before_receipt", self)
        self.settle(run, result, artifact)

    def settle(self, run, result, artifact):
        s, now = self.s, utc_now_iso()
        output = dict(result, artifact=artifact, actual=COST)
        with s.transaction(write=True, allow_archived=True) as db:
            op, offer = self.held(db)
            exp = self.linked(db)
            if exp["frozen_at"]:
                raise Uncertain("原实验已冻结，请核实回执")
            manifest = json.loads(exp["execution_manifest_json"])
            manifest.update(ExperimentExecutionManager.freeze(manifest))
            snapshot = dict(
                workflow_run_id=self.run_id,
                template_key=TEMPLATE,
                template_digest=self.spec["template"],
                input_digest=op["request_digest"],
                status="completed",
                version=run.version,
                stages=[
                    dict(
                        stage_id=STAGE,
                        status="committed",
                        artifacts={"review": REPORT},
                        validation=run.stage_states[0].validation_report,
                    )
                ],
            )
            db.execute(
                "UPDATE research_experiments SET status='completed',decision='inconclusive',result_summary=?,"
                "run_snapshot_json=?,execution_manifest_json=?,output_artifacts_json=?,metrics_json=?,"
                f"updated_at=?,frozen_at=? WHERE {SCOPE_WHERE} AND experiment_id=? AND frozen_at=''",
                (
                    result["summary"],
                    canonical_json(snapshot),
                    canonical_json(manifest),
                    canonical_json([artifact]),
                    canonical_json(result["results"]),
                    now,
                    now,
                    *s.scope,
                    self.experiment_id,
                ),
            )
            policy = s.policy(db)
            if (
                policy["generation"] == op["generation"]
                and policy["phase"] not in {"user_paused", "user_stopped"}
                and policy["current_decision_id"] == op["decision_id"]
            ):
                end = consent.limit(policy)
                update_policy(
                    db,
                    policy,
                    status="stopped" if end else "paused",
                    phase="budget_exhausted" if end else "review_required",
                    stop_reason=end or "review_result",
                    final_summary=result["summary"],
                    best_experiment_id="",
                )
            self.change(db, "settled", settled_at=now, result=output)
            record_change(
                db,
                s,
                subject_id=self.experiment_id,
                subject_type="experiment",
                event_id=self.key,
                kind="execution_settled",
                refs=[i["input_id"] for i in self.spec["inputs"]],
            )
            publish(
                db,
                s,
                dict(
                    kind="status",
                    event_id=self.key,
                    action_id=offer["offer_id"],
                    pending=False,
                    verified=True,
                    committed=True,
                    important=True,
                    decision_id=offer["decision_id"],
                    original_channel="research_execution",
                    title=self.spec["title"] + "已完成",
                    summary=result["summary"],
                    reason="research_result",
                    facts=[self.key, artifact["sha256"]],
                ),
            )
        _boundary("settled", self)

    def quarantine(self, reason, *, void=False):
        s = self.s
        with s.transaction(write=True, allow_archived=True) as db:
            op, offer = self.held(db)
            history = json.loads(op["response_ref"])
            policy = s.policy(db)
            changes = {}
            if history.get("accepted_at") or op["state"] in {"uncertain", "dispatched"}:
                void = False
            if void and history.get("allocated"):
                # Only a provably unclaimed local receiver releases its reservation.
                exp = self.linked(db)
                if exp["status"] != "planned":
                    raise Uncertain("已有关联实验，受理状态待核对")
                db.execute(
                    "UPDATE research_experiments SET status='cancelled',frozen_at=?,result_summary=? "
                    f"WHERE {SCOPE_WHERE} AND experiment_id=?",
                    (utc_now_iso(), reason, *s.scope, self.experiment_id),
                )
                if op["generation"] == policy["generation"]:
                    changes["runs_started"] = max(0, policy["runs_started"] - 1)
                if history["mode"] == "limited":
                    db.execute(
                        f"UPDATE {consent.PREFERENCES} SET used=max(0,used-1) WHERE {SCOPE_WHERE} AND revision=?",
                        (*s.scope, self.spec["permission_revision"]),
                    )
            if policy["phase"] not in {"user_paused", "user_stopped"} and policy["status"] != "stopped":
                end = consent.limit(policy, allocated=bool(history.get("allocated")))
                changes.update(
                    status="stopped" if end else "paused",
                    phase="budget_exhausted" if end else ("review_required" if void else "reconciling"),
                    stop_reason=end or ("execution_revoked" if void else "receipt_uncertain"),
                )
            update_policy(db, policy, **changes)
            self.change(db, "void" if void else "uncertain", reason, last_error=reason)

    def run(self):
        from ..server.workflow_api import _schedule_workflow_auto_continue_for_run

        with self.s.transaction() as db:
            op, _ = self.held(db)
        state = op["state"]
        _boundary(state if state == "reserved" else "recover", self)
        run = self.read()
        if run and run.status != "queued":
            self.finish()
            return
        if state in ("uncertain", "dispatched"):
            raise Uncertain("未能证明上次任务未受理，保留原号待核对")
        if state == "reserved":
            self.prepare(run)
            state = "prepared"
        if state == "prepared":
            self.link()
            state = "linked"
        if state == "linked":
            self.ready()
        run = self.read()
        if not run or not _schedule_workflow_auto_continue_for_run(
            run, workdir=self.s.workdir, research_claim=self.accept
        ):
            raise Conflict("当前服务暂停派发")
        self.finish()


def advance(s, completed_run_id=""):
    from ..server.managed_files import parent

    with s.transaction() as db:
        _, candidate = _candidate(db, s, completed_run_id)
        if not candidate:
            return
    root = Path(s.workdir).resolve()
    lock = root / ".tcode" / "research" / ("dispatch-" + digest(s.scope).split(":")[-1] + ".lock")
    with parent(root, lock, create=True):
        try:
            with paths.exclusive(lock):
                work = _reserve(s, completed_run_id)
                if not work:
                    return
                with research_write(work.run_id, work.key, work.binding, s.workdir, work.fence):
                    try:
                        work.run()
                    except LostClaim:
                        return
                    except (Conflict, PermissionError) as exc:
                        # Only a matching, never claimed local file is proof of non-acceptance.
                        try:
                            run = work.read()
                            with s.transaction() as db:
                                op, _ = work.held(db)
                            negative = bool(run and run.status == "queued") or (
                                not run and op["state"] == "reserved"
                            )
                            work.quarantine(
                                str(exc) if isinstance(exc, Conflict) else "执行权限或目录已变化", void=negative
                            )
                        except (Uncertain, OSError, LookupError):
                            work.quarantine("无法核实原号，已停止新任务")
                    except (
                        Uncertain,
                        ValueError,
                        OSError,
                        paths.Blocked,
                        HTTPException,
                        sqlite3.Error,
                        LookupError,
                    ) as exc:
                        work.quarantine(
                            str(exc) if isinstance(exc, Uncertain) else "原号待核对，请检查目录或回执"
                        )
        except paths.Blocked as exc:
            if str(exc) != "owner_busy":
                raise Conflict("工作区执行锁不可用") from exc
