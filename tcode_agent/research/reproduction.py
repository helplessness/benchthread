"""Read one imported experiment, then admit exactly the run the user reviewed."""
from __future__ import annotations

from dataclasses import dataclass

from ..workflow.approval import require_workflow_approval
from ..workflow.clarifications import missing_required_fields_from_contract
from ..workflow.manager import WorkflowRunManager
from ..workflow.models import WorkflowTemplate
from ..workflow.registry import WorkflowTemplateRegistry
from .decision_store import Conflict, DecisionStore, digest, prior, receipt, root_key, uid
from .experiment_execution import ExperimentExecutionManager
from .experiment_store import ResearchExperiment, ResearchExperimentStore, ResearchHypothesis
from .models import utc_now_iso
from .pack_asset_store import ResearchPackAssetStore


def _selection(db, store, asset_id, source_experiment_id):
    asset = ResearchPackAssetStore.get_asset(asset_id, connection=db, **store.owner)
    if not asset or asset.asset_id != asset_id or asset.status != "active":
        raise LookupError("研究包已不可用，请刷新后重新检查。")
    if "study_report" in asset.manifest:
        raise PermissionError("只读专题报告仅可查看。")
    if (asset.summary.get("conflict_gate") or {}).get("continuation_blocked"):
        raise PermissionError("研究包有待处理的冲突，解决后再检查复现条件。")
    source = ResearchPackAssetStore.get_object(
        asset_id, source_experiment_id, object_type="experiment", connection=db, **store.owner,
    )
    if source is None or source.source_object_id != source_experiment_id:
        raise LookupError("研究包中找不到这份来源实验。")
    hypothesis = ResearchPackAssetStore.get_object(
        asset_id, str(source.payload.get("hypothesis_id") or ""), object_type="hypothesis",
        connection=db, **store.owner,
    )
    # An intentional new confirmation after a run gets a new token. Two requests
    # from the same preview always share the original receipt.
    latest = store.one(
        db, "research_experiments",
        "source_asset_id=? AND source_experiment_id=? ORDER BY rowid DESC LIMIT 1",
        asset_id, source_experiment_id, columns="experiment_id", required=False,
    )
    original = hypothesis.payload if hypothesis else {}
    version = digest([asset.archive_sha256, source.payload, original, latest])
    return source.payload, original, version


@dataclass(frozen=True)
class ReproductionCheck:
    store: DecisionStore
    asset_id: str
    source_experiment_id: str
    session_id: str
    selection_version: str
    template_key: str
    template: WorkflowTemplate | None
    environment: dict
    workspace_verified: bool
    issues: list[str]

    @property
    def request(self):
        return dict(asset_id=self.asset_id, source_experiment_id=self.source_experiment_id,
                    session_id=self.session_id)

    def preview(self):
        token = ""
        if not self.issues and self.template:
            token = digest([self.store.scope, root_key(self.store.workdir), self.request,
                            self.selection_version, self.template.to_dict(include_prompt_content=True),
                            self.environment])
        return dict(template_key=self.template_key, workspace_verified=self.workspace_verified,
                    reproduction_ready=bool(token), compatibility_issues=self.issues, preview_token=token)


def check(store: DecisionStore, *, asset_id: str, source_experiment_id: str,
          session_id: str, session_issue: str = "") -> ReproductionCheck:
    issues = []
    with store.transaction() as db:
        if store.one(db, "research_projects", "1", columns="status")["status"] == "archived":
            raise PermissionError("已归档课题仅可查看。")
        source, hypothesis, version = _selection(db, store, asset_id, source_experiment_id)
    if not hypothesis or (source.get("research_id") and hypothesis.get("research_id")
                          and source["research_id"] != hypothesis["research_id"]):
        issues.append("source_hypothesis_missing")
    snapshot = source.get("run_snapshot")
    if not isinstance(snapshot, dict) or not snapshot:
        issues.append("source_run_snapshot_missing")
        snapshot = {}
    key = str(snapshot.get("template_key") or "").strip()
    template = WorkflowTemplateRegistry.get(key) if key else None
    if snapshot and not key:
        issues.append("workflow_template_missing")
    elif key and not template:
        issues.append("workflow_template_unavailable")
    elif template and not snapshot.get("template_digest"):
        issues.append("workflow_template_unverified")
    elif template and snapshot["template_digest"] != ResearchExperimentStore.template_digest(template):
        issues.append("workflow_template_changed")

    inputs = snapshot.get("input", {})
    recorded = snapshot.get("environment", {})
    if not isinstance(inputs, dict) or not isinstance(recorded, dict):
        issues.append("source_run_snapshot_invalid")
        recorded = {}
    elif template and not issues and missing_required_fields_from_contract(inputs, template.input_contract):
        issues.append("source_inputs_incomplete")
    elif template and not issues:
        try:
            require_workflow_approval(key, store.workdir, inputs)
        except ValueError:
            issues.append("workflow_approval_required")
    if session_issue:
        issues.append(session_issue)

    # Only read Git for this experiment, outside the database write lock.
    environment = ResearchExperimentStore.workspace_git_state(store.workdir)
    commit, changes = recorded.get("git_commit"), recorded.get("workspace_digest")
    if commit and not environment.get("git_commit"):
        issues.append("git_commit_unavailable")
    elif commit and commit != environment["git_commit"]:
        issues.append("git_commit_mismatch")
    elif changes and changes != environment.get("workspace_digest"):
        issues.append("workspace_content_mismatch")
    return ReproductionCheck(store, asset_id, source_experiment_id, session_id, version, key,
                             template, environment, bool(commit and changes), issues)


def submit(checked: ReproductionCheck, token: str):
    store = checked.store
    operation = f"reproduce:{token}"
    run = None
    with WorkflowRunManager.linked_creation(store.workdir) as save, store.transaction(write=True) as db:
        source, original, version = _selection(db, store, checked.asset_id, checked.source_experiment_id)
        replay = prior(db, store.scope, operation, "reproduction", checked.request)
        if replay:
            experiment_id = replay["experiment_id"]
        else:
            if not token or token != checked.preview()["preview_token"] or version != checked.selection_version:
                raise Conflict("复现条件已变化，请重新检查后再确认。")
            hypothesis = ResearchExperimentStore.insert_hypothesis(
                db, scope=store.scope, statement=str(original.get("statement") or "复现来源假设"),
                rationale=f"复现 ResearchPack {checked.asset_id}", test_plan=str(original.get("test_plan") or ""),
                falsification_condition=str(original.get("falsification_condition") or ""),
                created_by=store.user_id, status="approved",
            )
            experiment_id = uid("exp")
            execution = ExperimentExecutionManager.prepare(
                research_id=store.research_id, experiment_id=experiment_id,
                mode="shared_workspace", workspace=store.workdir,
            )
            run = WorkflowRunManager.prepare_run_from_template(
                template=checked.template, session_id=checked.session_id,
                input_payload=source["run_snapshot"].get("input", {}),
                metadata=dict(tenant_id=store.tenant_id, user_id=store.user_id, workspace_id=store.workspace_id,
                              research_id=store.research_id, experiment_id=experiment_id,
                              created_from="research_pack_reproduction", execution_workdir=execution["workdir"],
                              source_asset_id=checked.asset_id, source_experiment_id=checked.source_experiment_id),
                workdir=store.workdir,
            )
            ResearchExperimentStore.insert_prepared(
                db, scope=store.scope, experiment_id=experiment_id, hypothesis_id=hypothesis.hypothesis_id,
                hypothesis_revision=hypothesis.revision, title=f"复现：{source.get('title') or checked.source_experiment_id}",
                reason="从导入的 ResearchPack 创建独立复现实验", parent_experiment_id=None,
                source_asset_id=checked.asset_id, source_experiment_id=checked.source_experiment_id,
                created_by=store.user_id, workflow_run_id=run.run_id, execution=execution,
                snapshot=ResearchExperimentStore.snapshot_for_run(run, checked.template, checked.environment,
                                                                  execution["workdir"]),
                inputs=[], now=utc_now_iso(),
            )
            receipt(db, store.scope, operation, "reproduction", checked.request, {"experiment_id": experiment_id})
        experiment = ResearchExperiment.from_row(store.one(
            db, "research_experiments", "experiment_id=?", experiment_id,
        ))
        hypothesis = ResearchHypothesis.from_row(store.one(
            db, "research_hypotheses", "hypothesis_id=?", experiment.hypothesis_id,
        ))
        if run is not None:
            save(run)
    return dict(hypothesis=hypothesis.to_dict(), experiment=experiment.to_dict(), source=source,
                reproduction_ready=True, compatibility_issues=[], replayed=bool(replay)), run
