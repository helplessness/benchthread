"""Owner-scoped experiment links and read-only history. No provider or job calls."""
from pathlib import Path

from fastapi import HTTPException

from .experiment_store import ResearchExperimentStore


def owner_for(context):
    from ..workspace.async_protein_run import _context_control_workdir
    extra = context.extra or {}
    owner = {k: str(extra.get(k) or "").strip() for k in ("tenant_id", "user_id", "workspace_id")}
    if not all(owner.values()) or not (extra.get("workdir") or extra.get("control_workdir")
                                     or (extra.get("agent_workspace") or {}).get("control_workdir")):
        raise ValueError("实验计算需要明确的工作区归属。")
    return {**owner, "workdir": str(Path(_context_control_workdir(context)).resolve())}


def experiment_for(context, experiment_id):
    from .topic_store import ResearchTopicStore
    owner = owner_for(context)
    item = ResearchExperimentStore.get_experiment(experiment_id, **owner)
    project = ResearchTopicStore.get_project(item.research_id, **owner)
    if not project or project.status == "archived":
        raise ValueError("课题不可用或已归档。")
    if item.frozen_at:
        raise ValueError("实验已经冻结，请新建后续实验。")
    ResearchExperimentStore.verify_inputs(item, workdir=owner["workdir"])
    return item


def _completed_run(workdir, experiment_id, run_id):
    from ..server.protein_runs_api import _runs_root, _safe_run_dir, _active_attempt, _attempt_records

    control = Path(workdir).resolve()
    try:
        root, manifest = _safe_run_dir(run_id, runs_root=_runs_root(control), workspace_path=control)
        contract = manifest.get("contract")
        attempt = _active_attempt(_attempt_records(manifest, {}))
        if (isinstance(contract, dict) and contract.get("research_experiment_id") == experiment_id
                and manifest.get("workspace_id", run_id) == run_id and attempt.get("status") == "completed"
                and not attempt.get("superseded_by") and attempt.get("target_server") and attempt.get("target_tool")):
            return root, manifest, attempt
    except (HTTPException, OSError, TypeError, ValueError, AttributeError):
        pass
    raise ValueError("请选择当前工作区中属于该实验的已完成运行。")


def source_arguments(context, experiment_id, run_id, target):
    """Read the original attempt and durable bindings, never rediscover historical paths."""
    from ..server.protein_runs_api import _attempt_arguments
    from ..workspace import AgentWorkspaceManager
    from ..workspace.async_protein_run import remap_submission_arguments
    from ..workspace.protein_run import validate_run_inputs

    control = Path(owner_for(context)["workdir"]).resolve()
    root, manifest, attempt = _completed_run(control, experiment_id, run_id)
    if (attempt["target_server"], attempt["target_tool"]) != target:
        raise ValueError("上一轮与当前计算目标不一致。")
    workspace = AgentWorkspaceManager.load(control_workdir=control, workspace_id=run_id)
    if (not workspace or workspace.workspace_id != run_id or Path(workspace.workspace_root).resolve() != root
            or Path(workspace.control_workdir).resolve() != control or validate_run_inputs(workspace)):
        raise ValueError("上一轮输入已经变化或不可用。请重新选择输入。")
    arguments = _attempt_arguments(manifest, attempt)
    if not arguments:
        raise ValueError("上一轮未保存可复用输入。")
    link = {"workspace_id": run_id, "run_id": run_id, "control_workdir": str(control),
            "run_root": workspace.workspace_root}
    saved = manifest["contract"].get("research_target_revision")
    return remap_submission_arguments(link, arguments), attempt["attempt_id"], saved


def checked_chat_round(ref, *, session_project, **owner):
    """References locate records only. They confer no approval or right to submit."""
    invalid = "所选实验运行不可用，请回到当前课题重新选择。"
    if not session_project or not isinstance(ref, dict) or ref.get("research_id") != session_project:
        raise ValueError(invalid)
    eid, rid = ref.get("experiment_id"), ref.get("run_id")
    if not all(isinstance(key, str) and 0 < len(key) <= 160 and key == key.strip() for key in (eid, rid)):
        raise ValueError(invalid)
    try:
        experiment = ResearchExperimentStore.get_experiment(eid, **owner)
        if experiment.research_id != session_project or experiment.frozen_at:
            raise ValueError(invalid)
        _completed_run(owner["workdir"], eid, rid)
    except (LookupError, ValueError) as exc:
        raise ValueError(invalid) from exc
    return {"experiment_id": eid, "source_run_id": rid}


def rounds_for(workdir, experiment_ids):
    from ..server.protein_runs_api import _runs_root, _safe_run_dir, _summary, _output_view

    control = Path(workdir).resolve()
    root = _runs_root(control)
    rows = {key: [] for key in experiment_ids}
    if not rows or not root.is_dir():
        return rows
    for path in root.iterdir():
        try:
            _, manifest = _safe_run_dir(path.name, runs_root=root, workspace_path=control)
            contract = manifest.get("contract")
            key = contract.get("research_experiment_id") if isinstance(contract, dict) else None
            if not isinstance(key, str) or key not in rows:
                continue
            summary = _summary(manifest, run_id=path.name, workspace_path=control)
            rows[key].append({
                **{field: summary[field] for field in ("run_id", "lifecycle_status", "created_at")},
                "source_run_id": contract.get("source_protein_run_id", ""),
                "outputs": [_output_view(item, run_id=path.name) for item in manifest.get("outputs") or []
                            if isinstance(item, dict)],
            })
        except (HTTPException, OSError, TypeError, ValueError, AttributeError, KeyError):
            # A damaged or concurrently deleted manifest cannot hide other history.
            continue
    for items in rows.values():
        items.sort(key=lambda item: (item["created_at"], item["run_id"]), reverse=True)
    return rows
