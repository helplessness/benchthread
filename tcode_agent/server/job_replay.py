"""A consumed approval authorizes observation, never another raw submission."""

from __future__ import annotations

from pathlib import Path


FRESH_REVIEW = "本次授权只覆盖原任务。请在原会话按当前工具契约重新申请，仍可查询原回执。"


def protected_run(manifest):
    contract = manifest.get("contract", {})
    return not isinstance(contract, dict) or bool(
        contract.get("research_experiment_id") or contract.get("research_round_revision")
        or contract.get("requires_new_review")
    )


def replay_denial(job, workspace, issue, submitted) -> str:
    """Used by the action, its diagnostics and its preview, before any snapshots or I/O."""
    from ..workspace.async_protein_run import extract_link

    records = []
    for record in (workspace, issue, job, job.get("submission"), submitted):
        if not isinstance(record, dict):
            continue
        records.append(record)
        if isinstance(record.get("workspace"), dict):
            records.append(record["workspace"])
    # Worker credentials, bindings and consumed reviews cannot be copied into
    # a retry. Also check immutable issue fields when a presentation is sparse.
    for item in records:
        if (item.get("review_lineage") or item.get("protein_run_deleted")
                or item.get("job_protocol_backend") or item.get("custom_mcp_input_transport")
                or item.get("input_file_contract") or item.get("requires_new_review")):
            return FRESH_REVIEW
    links = set()
    for item in records:
        for part in (item, item.get("resume_data"), item.get("metadata")):
            if not isinstance(part, dict):
                continue
            if part.get("protein_run_deleted"):
                return FRESH_REVIEW
            if part.get("protein_run"):
                link = extract_link({"protein_run": part["protein_run"]})
                if not link:
                    return FRESH_REVIEW
                links.add((link["control_workdir"], link["workspace_id"]))
    if not links:
        return ""
    if len(links) != 1:
        return FRESH_REVIEW
    control_path, run_id = links.pop()
    # Older runs did not propagate review metadata to the job. Look up the
    # manifest exclusively under the resolved owner, never a tracker-supplied path.
    from fastapi import HTTPException
    from .job_workspace import _job_workspace_context
    from .protein_runs_api import _runs_root, _safe_run_dir, _workspace_path

    owner = _job_workspace_context(workspace)
    if not owner:
        return FRESH_REVIEW
    try:
        control = _workspace_path(owner)
        if Path(control_path).resolve() != control:
            return FRESH_REVIEW
        _, manifest = _safe_run_dir(run_id, runs_root=_runs_root(control), workspace_path=control)
    except (HTTPException, KeyError, ValueError, OSError, RuntimeError):
        return FRESH_REVIEW
    return FRESH_REVIEW if protected_run(manifest) else ""
