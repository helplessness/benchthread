"""Minimal Hypothesis and Experiment relationship store."""

from __future__ import annotations

import json
import hashlib
import mimetypes
import sqlite3
import subprocess
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from . import wake
from .config import ResearchSettings, load_research_settings
from .models import canonical_json, utc_now_iso
from .store import ResearchEventStore
from .versions import check_input_versions, record_file, version_root

COMPARISON_FIELDS = ("hypothesis_id", "hypothesis_revision", "reason", "status", "decision", "result_summary",
                     "metrics", "input_artifacts", "output_artifacts", "run_snapshot", "goal_records")

HYPOTHESIS_STATUSES = {"proposed", "approved", "testing", "supported", "refuted", "inconclusive", "withdrawn"}
EXPERIMENT_STATUSES = {"planned", "running", "completed", "failed", "cancelled"}
EXPERIMENT_DECISIONS = {"", "recommended", "retained", "rejected", "merged", "inconclusive"}


def _list(value: str) -> list[str]:
    try:
        parsed = json.loads(value or "[]")
    except Exception:
        return []
    return [str(item) for item in parsed] if isinstance(parsed, list) else []


@dataclass(frozen=True)
class ResearchHypothesis:
    hypothesis_id: str
    tenant_id: str
    user_id: str
    workspace_id: str
    research_id: str
    statement: str
    rationale: str
    evidence_refs: list[str]
    counter_evidence_refs: list[str]
    test_plan: str
    falsification_condition: str
    status: str
    revision: int
    created_by: str
    created_at: str
    updated_at: str

    @classmethod
    def from_row(cls, row: Any) -> "ResearchHypothesis":
        values = dict(row)
        values["evidence_refs"] = _list(values.pop("evidence_refs_json", "[]"))
        values["counter_evidence_refs"] = _list(values.pop("counter_evidence_refs_json", "[]"))
        values["revision"] = int(values["revision"])
        return cls(**values)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ResearchExperiment:
    experiment_id: str
    tenant_id: str
    user_id: str
    workspace_id: str
    research_id: str
    hypothesis_id: str
    hypothesis_revision: int
    workflow_run_id: str
    parent_experiment_id: str | None
    source_asset_id: str
    source_experiment_id: str
    title: str
    reason: str
    status: str
    decision: str
    result_summary: str
    run_snapshot: dict[str, Any]
    execution_mode: str
    execution_workdir: str
    execution_manifest: dict[str, Any]
    input_artifacts: list[dict[str, Any]]
    output_artifacts: list[dict[str, Any]]
    metrics: dict[str, Any]
    goal_records: list[dict[str, Any]]
    base_commit: str
    result_commit: str
    created_by: str
    created_at: str
    updated_at: str
    frozen_at: str

    @classmethod
    def from_row(cls, row: Any) -> "ResearchExperiment":
        values = dict(row)
        for field, default in (("run_snapshot", {}), ("execution_manifest", {}), ("input_artifacts", []),
                               ("output_artifacts", []), ("metrics", {}), ("goal_records", [])):
            try:
                parsed = json.loads(values.pop(f"{field}_json", "") or canonical_json(default))
                values[field] = parsed if isinstance(parsed, type(default)) else default
            except (TypeError, ValueError):
                values[field] = default
        return cls(**values)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ResearchExperimentStore:
    @staticmethod
    def _artifact_record(name: str, value: Any, *, stage_id: str, execution_workdir: str,
                         visible=None, archive=None) -> dict[str, Any]:
        record = {"name": name, "producer_stage_id": stage_id}
        if isinstance(value, dict):
            record.update({k: v for k, v in value.items() if k not in {"archived", "prediction_format"}})
            value = value.get("relative_path") or value.get("path")
            if not value:
                return record
        text = str(value or "").strip()
        root = Path(execution_workdir).resolve()
        candidate = root / text
        if execution_workdir and text and candidate.is_relative_to(root) and ".." not in candidate.parts and candidate.is_file():
            info = record_file(execution_workdir, text, archive=archive if candidate in (visible or ()) else None)
            if record.get("sha256") and record["sha256"] != info["sha256"]:
                raise ValueError(f"产物 {name} 已变化，无法冻结旧版本")
            return {**record, **info, "media_type": mimetypes.guess_type(candidate.name)[0] or "application/octet-stream"}
        return {**record, "reference": value}

    @staticmethod
    def workspace_git_state(workdir: str | None) -> dict[str, Any]:
        commit = ""
        dirty: bool | None = None
        workspace_digest = ""
        if workdir:
            try:
                commit = subprocess.run(
                    ["git", "rev-parse", "HEAD"], cwd=workdir, check=True,
                    capture_output=True, text=True, timeout=3,
                ).stdout.strip()
                status = subprocess.run(
                    ["git", "status", "--porcelain"], cwd=workdir, check=True,
                    capture_output=True, text=True, timeout=3,
                ).stdout
                dirty = bool(status.strip())
                diff = subprocess.run(
                    ["git", "diff", "--binary", "HEAD"], cwd=workdir, check=True,
                    capture_output=True, timeout=5,
                ).stdout
                workspace_digest = hashlib.sha256(status.encode("utf-8") + diff).hexdigest()
            except (OSError, subprocess.SubprocessError):
                pass
        return {"git_commit": commit, "git_dirty": dirty, "workspace_digest": workspace_digest}

    @staticmethod
    def workflow_run_snapshot(workflow_run_id: str, workdir: str | None = None) -> dict[str, Any]:
        """Freeze the execution facts needed for comparison and reproduction."""
        if not workflow_run_id.strip():
            return {}
        from ..workflow.manager import WorkflowRunManager
        from ..workflow.registry import WorkflowTemplateRegistry

        run = WorkflowRunManager.get(workflow_run_id.strip(), workdir=workdir)
        if run is None:
            return {}
        metadata = dict(run.metadata or {})
        execution_workdir = str(metadata.get("execution_workdir") or workdir or "")
        git_state = ResearchExperimentStore.workspace_git_state(execution_workdir)
        # A reproduction must retain the template the user checked, even if a
        # plugin is upgraded mid-run. Ad hoc experiments keep registry semantics.
        template = metadata.get("template_snapshot") if metadata.get("created_from") == "research_pack_reproduction" else None
        if not isinstance(template, dict) or not template:
            template = WorkflowTemplateRegistry.get(run.template_key, include_disabled=True)
        return ResearchExperimentStore.snapshot_for_run(run, template, git_state, execution_workdir)

    @staticmethod
    def template_digest(template) -> str:
        value = template if isinstance(template, dict) else template.to_dict()
        return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()

    @staticmethod
    def snapshot_for_run(run, template, git_state, execution_workdir):
        metadata = dict(run.metadata or {})
        template_digest = ResearchExperimentStore.template_digest(template) if template else ""
        return {
            "workflow_run_id": run.run_id,
            "template_key": run.template_key,
            "template_digest": template_digest,
            "session_id": run.session_id,
            "execution_workdir": execution_workdir,
            "status": run.status,
            "input": dict(run.input_payload or {}),
            "environment": {
                "model": str(metadata.get("model") or ""),
                "backend": str(metadata.get("backend") or metadata.get("execution_backend") or ""),
                **git_state,
            },
            "stages": [
                {
                    "stage_id": stage.stage_id,
                    "status": stage.status,
                    "result_summary": stage.result_summary,
                    "artifacts": dict(stage.artifact_refs or {}),
                    "validation": dict(stage.validation_report or {}),
                }
                for stage in list(run.stage_states or [])
            ],
        }

    @staticmethod
    def _connect(workdir: str | None, settings: ResearchSettings | None = None) -> sqlite3.Connection:
        resolved = settings or load_research_settings()
        ResearchEventStore.ensure_initialized(workdir, settings=resolved)
        return ResearchEventStore._connect(workdir, settings=resolved)

    @staticmethod
    def _ensure_active_project(conn: sqlite3.Connection, research_id: str, owner: tuple[str, str, str]) -> None:
        row = conn.execute(
            "SELECT status FROM research_projects WHERE research_id=? AND tenant_id=? AND user_id=? AND workspace_id=?",
            (research_id, *owner),
        ).fetchone()
        if row is None:
            raise LookupError("research project not found")
        if row["status"] == "archived":
            raise ValueError("archived research project is read-only")

    @classmethod
    def list_hypotheses(cls, research_id: str, *, tenant_id: str, user_id: str, workspace_id: str, workdir: str | None = None) -> list[ResearchHypothesis]:
        conn = cls._connect(workdir)
        try:
            rows = conn.execute("SELECT * FROM research_hypotheses WHERE tenant_id=? AND user_id=? AND workspace_id=? AND research_id=? ORDER BY updated_at DESC", (tenant_id, user_id, workspace_id, research_id)).fetchall()
        finally:
            conn.close()
        return [ResearchHypothesis.from_row(row) for row in rows]

    @classmethod
    def create_hypothesis(cls, *, tenant_id: str, user_id: str, workspace_id: str, research_id: str, statement: str, rationale: str = "", test_plan: str = "", falsification_condition: str = "", evidence_refs: list[str] | None = None, counter_evidence_refs: list[str] | None = None, created_by: str = "", workdir: str | None = None) -> ResearchHypothesis:
        conn = cls._connect(workdir)
        try:
            conn.execute("BEGIN IMMEDIATE")
            scope = (tenant_id, user_id, workspace_id, research_id)
            cls._ensure_active_project(conn, research_id, scope[:3])
            hypothesis = cls.insert_hypothesis(
                conn, scope=scope, statement=statement, rationale=rationale, test_plan=test_plan,
                falsification_condition=falsification_condition, evidence_refs=evidence_refs,
                counter_evidence_refs=counter_evidence_refs, created_by=created_by,
            )
            conn.commit()
            return hypothesis
        finally:
            conn.close()

    @staticmethod
    def insert_hypothesis(conn, *, scope, statement, rationale, test_plan, falsification_condition,
                          created_by, evidence_refs=None, counter_evidence_refs=None, status="proposed"):
        """Insert the first revision in the caller's active project transaction."""
        now = utc_now_iso()
        hypothesis_id = f"hyp-{uuid.uuid4().hex}"
        values = (hypothesis_id, *scope, statement.strip(), rationale.strip(), canonical_json(evidence_refs or []), canonical_json(counter_evidence_refs or []), test_plan.strip(), falsification_condition.strip(), status, 1, created_by, now, now)
        conn.execute("INSERT INTO research_hypotheses(hypothesis_id,tenant_id,user_id,workspace_id,research_id,"
                     "statement,rationale,evidence_refs_json,counter_evidence_refs_json,test_plan,"
                     "falsification_condition,status,revision,created_by,created_at,updated_at) "
                     "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", values)
        conn.execute("INSERT INTO research_hypothesis_versions(hypothesis_id,revision,statement,rationale,test_plan,falsification_condition,created_at) VALUES(?,?,?,?,?,?,?)", (hypothesis_id, 1, statement.strip(), rationale.strip(), test_plan.strip(), falsification_condition.strip(), now))
        row = conn.execute("SELECT * FROM research_hypotheses WHERE hypothesis_id=?", (hypothesis_id,)).fetchone()
        return ResearchHypothesis.from_row(row)

    @classmethod
    def hypothesis_version(cls, hypothesis_id, revision, *, tenant_id, user_id, workspace_id, workdir=None):
        db = ResearchEventStore.read_connection(workdir)
        if db is None:
            raise LookupError("未找到该版本")
        try:
            row = db.execute("SELECT v.*,h.research_id FROM research_hypothesis_versions v "
                             "JOIN research_hypotheses h USING(hypothesis_id) WHERE v.hypothesis_id=? "
                             "AND v.revision=? AND h.tenant_id=? AND h.user_id=? AND h.workspace_id=?",
                             (hypothesis_id, revision, tenant_id, user_id, workspace_id)).fetchone()
            if not row:
                raise LookupError("未找到该版本")
            return dict(row)
        finally:
            db.close()

    @classmethod
    def revise_hypothesis(cls, hypothesis_id: str, *, tenant_id: str, user_id: str, workspace_id: str, statement: str, rationale: str, test_plan: str, falsification_condition: str, workdir: str | None = None) -> ResearchHypothesis:
        now = utc_now_iso()
        conn = cls._connect(workdir)
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM research_hypotheses WHERE hypothesis_id=? AND tenant_id=? AND user_id=? AND workspace_id=?", (hypothesis_id, tenant_id, user_id, workspace_id)).fetchone()
            if row is None:
                raise LookupError("hypothesis not found")
            cls._ensure_active_project(conn, row["research_id"], (tenant_id, user_id, workspace_id))
            revision = int(row["revision"]) + 1
            conn.execute("UPDATE research_hypotheses SET statement=?,rationale=?,test_plan=?,falsification_condition=?,revision=?,status='proposed',updated_at=? WHERE hypothesis_id=?", (statement.strip(), rationale.strip(), test_plan.strip(), falsification_condition.strip(), revision, now, hypothesis_id))
            conn.execute("INSERT INTO research_hypothesis_versions(hypothesis_id,revision,statement,rationale,test_plan,falsification_condition,created_at) VALUES(?,?,?,?,?,?,?)", (hypothesis_id, revision, statement.strip(), rationale.strip(), test_plan.strip(), falsification_condition.strip(), now))
            conn.commit()
            updated = conn.execute("SELECT * FROM research_hypotheses WHERE hypothesis_id=?", (hypothesis_id,)).fetchone()
        finally:
            conn.close()
        return ResearchHypothesis.from_row(updated)

    @classmethod
    def set_hypothesis_status(cls, hypothesis_id: str, status: str, *, expected_revision: int | None = None, tenant_id: str, user_id: str, workspace_id: str, workdir: str | None = None) -> ResearchHypothesis:
        if status not in HYPOTHESIS_STATUSES:
            raise ValueError("invalid hypothesis status")
        conn = cls._connect(workdir)
        try:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute("SELECT research_id,revision,status FROM research_hypotheses WHERE hypothesis_id=? AND tenant_id=? AND user_id=? AND workspace_id=?", (hypothesis_id, tenant_id, user_id, workspace_id)).fetchone()
            if current is None:
                raise LookupError("hypothesis not found")
            cls._ensure_active_project(conn, current["research_id"], (tenant_id, user_id, workspace_id))
            if (expected_revision is not None and expected_revision != current["revision"]) or (
                    current["revision"] > 1 and status in {"approved", "testing"} and expected_revision is None):
                raise ValueError("假说已修订，请核对具体版本后重新批准")
            conn.execute("UPDATE research_hypotheses SET status=?,updated_at=? WHERE hypothesis_id=?", (status, utc_now_iso(), hypothesis_id))
            conn.commit()
            row = conn.execute("SELECT * FROM research_hypotheses WHERE hypothesis_id=?", (hypothesis_id,)).fetchone()
        finally:
            conn.close()
        return ResearchHypothesis.from_row(row)

    @classmethod
    def list_experiments(cls, research_id: str, *, tenant_id: str, user_id: str, workspace_id: str, workdir: str | None = None) -> list[ResearchExperiment]:
        conn = cls._connect(workdir)
        try:
            rows = conn.execute("SELECT * FROM research_experiments WHERE tenant_id=? AND user_id=? AND workspace_id=? AND research_id=? ORDER BY created_at ASC", (tenant_id, user_id, workspace_id, research_id)).fetchall()
        finally:
            conn.close()
        return [ResearchExperiment.from_row(row) for row in rows]

    @classmethod
    def get_experiment(cls, experiment_id: str, *, tenant_id: str, user_id: str, workspace_id: str, workdir: str | None = None) -> ResearchExperiment:
        conn = cls._connect(workdir)
        try:
            row = conn.execute("SELECT * FROM research_experiments WHERE experiment_id=? AND tenant_id=? AND user_id=? AND workspace_id=?", (experiment_id, tenant_id, user_id, workspace_id)).fetchone()
        finally:
            conn.close()
        if row is None:
            raise LookupError("experiment not found")
        return ResearchExperiment.from_row(row)

    @classmethod
    def verify_inputs(cls, experiment: ResearchExperiment, *, workdir: str | None):
        root = workdir
        if experiment.parent_experiment_id and experiment.execution_manifest.get("inputs_from_parent"):
            parent = cls.get_experiment(experiment.parent_experiment_id, tenant_id=experiment.tenant_id,
                                        user_id=experiment.user_id, workspace_id=experiment.workspace_id, workdir=workdir)
            if parent.research_id != experiment.research_id or not parent.frozen_at:
                raise ValueError("父实验记录已变化，请重新核对输入")
            root = parent.execution_workdir
        return check_input_versions(experiment.input_artifacts, root)

    @classmethod
    def verify_run_inputs(cls, run, *, workdir: str | None):
        """Verify the experiment associated with this exact run before taking a stage lease."""
        metadata = run.metadata or {}
        conn = cls._connect(workdir)
        try:
            row = conn.execute("SELECT * FROM research_experiments WHERE experiment_id=? AND workflow_run_id=?",
                               (metadata["experiment_id"], run.run_id)).fetchone()
        finally:
            conn.close()
        if not row or any(metadata.get(k) and row[k] != metadata[k] for k in ("tenant_id", "user_id", "workspace_id")):
            raise ValueError("实验与当前运行或工作区不匹配，请重新核对关联")
        cls.verify_inputs(ResearchExperiment.from_row(row), workdir=workdir)

    @classmethod
    def create_experiment(cls, *, tenant_id: str, user_id: str, workspace_id: str, research_id: str, hypothesis_id: str, title: str, reason: str = "", workflow_run_id: str = "", parent_experiment_id: str | None = None, source_asset_id: str = "", source_experiment_id: str = "", created_by: str = "", execution_mode: str = "shared_workspace", input_artifacts: list[dict[str, Any]] | None = None, workdir: str | None = None) -> ResearchExperiment:
        now = utc_now_iso()
        experiment_id = f"exp-{uuid.uuid4().hex}"
        conn = cls._connect(workdir)
        try:
            cls._ensure_active_project(conn, research_id, (tenant_id, user_id, workspace_id))
            hypothesis = conn.execute("SELECT hypothesis_id,revision,status FROM research_hypotheses WHERE hypothesis_id=? AND research_id=? AND tenant_id=? AND user_id=? AND workspace_id=?", (hypothesis_id, research_id, tenant_id, user_id, workspace_id)).fetchone()
            if hypothesis is None:
                raise ValueError("hypothesis does not belong to project")
            if hypothesis["status"] not in {"approved", "testing"}:
                raise ValueError("hypothesis must be approved before creating an experiment")
            inherited_artifacts: list[dict[str, Any]] = []
            parent = None
            if parent_experiment_id:
                parent = conn.execute("SELECT * FROM research_experiments WHERE experiment_id=? AND research_id=?", (parent_experiment_id, research_id)).fetchone()
                if parent is None:
                    raise ValueError("parent experiment does not belong to project")
                if not parent["frozen_at"]:
                    raise ValueError("parent experiment must be completed and frozen before branching")
                if parent["hypothesis_id"] != hypothesis_id or parent["hypothesis_revision"] != hypothesis["revision"]:
                    raise ValueError("跨假说或版本请先确认新设计，另建实验并明确选择输入")
                if parent["decision"] in {"rejected", "merged"}:
                    raise ValueError("原路线已关闭，请确认新设计并另建实验")
                inherited_artifacts = json.loads(str(parent["output_artifacts_json"] or "[]"))
            if execution_mode not in {"shared_workspace", "isolated_directory", "git_worktree"}:
                raise ValueError("invalid experiment execution mode")
            inputs = check_input_versions(
                inherited_artifacts if input_artifacts is None else input_artifacts,
                (parent["execution_workdir"] if parent and input_artifacts is None else workdir),
                selected=input_artifacts is not None,
            )
            from .experiment_execution import ExperimentExecutionManager
            execution = ExperimentExecutionManager.prepare(
                research_id=research_id, experiment_id=experiment_id,
                mode=execution_mode, workspace=workdir,
                base_commit=str(parent["result_commit"] or parent["base_commit"] or "") if parent else "",
            )
            if parent and input_artifacts is None:
                execution["inputs_from_parent"] = True
            if workflow_run_id.strip():
                from ..workflow.manager import WorkflowRunManager
                linked_run = WorkflowRunManager.get(workflow_run_id.strip(), workdir=workdir)
                if linked_run is not None:
                    WorkflowRunManager.merge_input_payload(
                        linked_run.run_id,
                        metadata={"execution_workdir": execution["workdir"], "experiment_id": experiment_id},
                        workdir=workdir, expected_version=linked_run.version,
                    )
            snapshot = cls.workflow_run_snapshot(workflow_run_id, workdir)
            cls.insert_prepared(
                conn, scope=(tenant_id, user_id, workspace_id, research_id), experiment_id=experiment_id,
                hypothesis_id=hypothesis_id, hypothesis_revision=hypothesis["revision"], title=title, reason=reason,
                parent_experiment_id=parent_experiment_id, source_asset_id=source_asset_id, created_by=created_by,
                source_experiment_id=source_experiment_id, workflow_run_id=workflow_run_id, execution=execution,
                snapshot=snapshot, inputs=inputs, now=now)
            conn.commit()
            row = conn.execute("SELECT * FROM research_experiments WHERE experiment_id=?", (experiment_id,)).fetchone()
        finally:
            conn.close()
        return ResearchExperiment.from_row(row)

    @staticmethod
    def insert_prepared(conn, *, scope, experiment_id, hypothesis_id, hypothesis_revision,
                        title, reason, parent_experiment_id, source_experiment_id, created_by,
                        workflow_run_id, execution, snapshot, inputs, now, source_asset_id="", managed=False):
        """Insert an already validated experiment without committing or changing workflow files."""
        from .decision_store import insert
        insert(conn, "research_experiments", scope, experiment_id=experiment_id,
               hypothesis_id=hypothesis_id, hypothesis_revision=int(hypothesis_revision),
               workflow_run_id=workflow_run_id.strip(), parent_experiment_id=parent_experiment_id,
               source_asset_id=source_asset_id.strip(), source_experiment_id=source_experiment_id.strip(),
               title=title.strip(), reason=reason.strip(), status="planned", decision="", result_summary="",
               run_snapshot_json=canonical_json(snapshot), execution_mode=execution["mode"],
               execution_workdir=execution["workdir"], execution_manifest_json=canonical_json(execution),
               input_artifacts_json=canonical_json(inputs), output_artifacts_json="[]", metrics_json="{}",
               base_commit=execution.get("base_commit", ""), result_commit="", created_by=created_by,
               created_at=now, updated_at=now, frozen_at="")
        # A managed reservation is still revocable. It is not an experiment in progress.
        if not managed:
            conn.execute("UPDATE research_hypotheses SET status='testing',updated_at=? "
                         "WHERE hypothesis_id=? AND status='approved'", (now, hypothesis_id))

    @classmethod
    def save_goal_record(cls, experiment_id, *, tenant_id, user_id, workspace_id, research_id, record, workdir):
        """Append an explicit immutable export, serialized with experiment freezes."""
        conn = cls._connect(workdir)
        try:
            conn.execute("BEGIN IMMEDIATE")
            scope = (tenant_id, user_id, workspace_id)
            cls._ensure_active_project(conn, research_id, scope)
            row = conn.execute(
                "SELECT frozen_at,goal_records_json FROM research_experiments "
                "WHERE experiment_id=? AND research_id=? AND tenant_id=? AND user_id=? AND workspace_id=?",
                (experiment_id, research_id, *scope),
            ).fetchone()
            if not row:
                raise LookupError("找不到当前课题中的实验")
            records = json.loads(row["goal_records_json"] or "[]")
            if any(saved["id"] == record["id"] for saved in records):
                return
            if row["frozen_at"]:
                raise ValueError("实验已冻结，请在后续实验中保留新记录")
            now = utc_now_iso()
            records.append({**record, "saved_at": now})
            conn.execute("UPDATE research_experiments SET goal_records_json=?, updated_at=? WHERE experiment_id=?",
                         (canonical_json(records), now, experiment_id))
            conn.commit()
            wake.emit("experiment", (*scope, research_id), record["id"], workdir=workdir)
        finally:
            conn.close()

    @classmethod
    def update_experiment(cls, experiment_id: str, *, tenant_id: str, user_id: str, workspace_id: str, status: str, decision: str = "", result_summary: str = "", workflow_run_id: str = "", workdir: str | None = None) -> ResearchExperiment:
        if status not in EXPERIMENT_STATUSES or decision not in EXPERIMENT_DECISIONS:
            raise ValueError("invalid experiment state")
        now = utc_now_iso()
        frozen_at = now if status in {"completed", "failed", "cancelled"} else ""
        conn = cls._connect(workdir)
        try:
            row = conn.execute("SELECT * FROM research_experiments WHERE experiment_id=? AND tenant_id=? AND user_id=? AND workspace_id=?", (experiment_id, tenant_id, user_id, workspace_id)).fetchone()
            if row is None:
                raise LookupError("experiment not found")
            if row["created_by"] == "research_dispatch":
                raise ValueError("由研究计划管理的运行只能按原号收取结果")
            if row["frozen_at"]:
                raise ValueError("completed experiment is frozen; create a child experiment")
            resolved_run_id = workflow_run_id.strip() or str(row["workflow_run_id"] or "")
            if resolved_run_id:
                from ..workflow.manager import WorkflowRunManager
                run = WorkflowRunManager.get(resolved_run_id, workdir=workdir)
                binding = {"execution_workdir": row["execution_workdir"], "experiment_id": experiment_id}
                if (run is not None and row["execution_workdir"]
                        and (not row["source_asset_id"] or any((run.metadata or {}).get(k) != v for k, v in binding.items()))):
                    WorkflowRunManager.merge_input_payload(
                        resolved_run_id, metadata=binding, workdir=workdir, expected_version=run.version,
                    )
            outputs = []
            metrics = {}
            result_commit = ""
            manifest = json.loads(str(row["execution_manifest_json"] or "{}"))
            if frozen_at:
                from .experiment_execution import ExperimentExecutionManager
                frozen = ExperimentExecutionManager.freeze(manifest)
                manifest = {**manifest, **frozen}
                result_commit = str(frozen.get("result_commit") or row["base_commit"] or "")
            snapshot = cls.workflow_run_snapshot(resolved_run_id, workdir) if frozen_at else {}
            if frozen_at:
                from ..server.workspace_files import collect_user_visible_workspace_files
                directory = str(row["execution_workdir"] or "")
                archive = version_root(workdir, (tenant_id, user_id, workspace_id), row["research_id"])
                visible = set()
                if directory and any(stage.get("artifacts") for stage in snapshot.get("stages") or []):
                    files, _, _ = collect_user_visible_workspace_files(Path(directory))
                    visible = {item.path for item in files}
                for stage in snapshot.get("stages") or []:
                    outputs.extend(cls._artifact_record(
                        name, value, stage_id=str(stage.get("stage_id") or ""), execution_workdir=directory,
                        visible=visible, archive=archive,
                    ) for name, value in dict(stage.get("artifacts") or {}).items())
                    validation = dict(stage.get("validation") or {})
                    if validation: metrics[str(stage.get("stage_id") or "stage")] = validation
            conn.execute("UPDATE research_experiments SET status=?,decision=?,result_summary=?,workflow_run_id=?,run_snapshot_json=CASE WHEN ?='' THEN run_snapshot_json ELSE ? END,execution_manifest_json=?,output_artifacts_json=?,metrics_json=?,result_commit=?,updated_at=?,frozen_at=? WHERE experiment_id=?", (status, decision, result_summary.strip(), resolved_run_id, canonical_json(snapshot), canonical_json(snapshot), canonical_json(manifest), canonical_json(outputs), canonical_json(metrics), result_commit, now, frozen_at, experiment_id))
            conn.commit()
            updated = conn.execute("SELECT * FROM research_experiments WHERE experiment_id=?", (experiment_id,)).fetchone()
        finally:
            conn.close()
        if frozen_at:
            wake.emit("experiment", (tenant_id, user_id, workspace_id, row["research_id"]),
                      experiment_id + ":" + now, workdir=workdir)
        return ResearchExperiment.from_row(updated)
