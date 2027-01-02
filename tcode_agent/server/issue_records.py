"""Pure Symphony issue identity, scope and timestamp helpers."""

import re
from datetime import datetime
from pathlib import Path
from typing import Any

from ..runtime.job_input import submit_input_from_description
from . import workdirs as workdir_utils
from .job_workspace import _build_issue_workspace_summary


def _normalize_issue_state_text(state: Any) -> str:
    return str(state or "").strip().lower()


def _is_terminal_issue_state(state: Any) -> bool:
    return _normalize_issue_state_text(state) in {
        "done",
        "closed",
        "failed",
        "cancelled",
        "canceled",
        "duplicate",
    }


def _session_links(issue: dict[str, Any], field: str) -> set[str]:
    # SharedTracker persists these columns alongside older workspace/resume snapshots.
    return {
        value.strip()
        for record in (issue, issue.get("workspace"), issue.get("resume_data"))
        if isinstance(record, dict) and isinstance(value := record.get(field), str) and value.strip()
    }


def _issue_has_session_binding(issue: dict[str, Any], session_id: str) -> bool:
    """For mutations only. A conflicting, empty or inferred identity never grants access."""
    sessions = _session_links(issue, "session_id")
    parents = _session_links(issue, "parent_session_id")
    return len(sessions) <= 1 and len(parents) <= 1 and session_id in (sessions | parents)


def _issue_matches_session(
    issue: dict[str, Any], session_id: str, *, worker_prefixes: tuple[str, ...] | None = None,
) -> bool:
    """Read-only filtering. Explicit links always outrank old display conventions."""
    normalized = str(session_id or "").strip()
    if not normalized:
        return True
    sessions = _session_links(issue, "session_id")
    parents = _session_links(issue, "parent_session_id")
    if not sessions or not parents:
        description = str(issue.get("description") or "")
        links = re.findall(r"^(session_id|parent_session_id):[ \t]*([^\r\n]+)", description, re.M)
        if not sessions:
            sessions = {value.strip() for field, value in links if field == "session_id" and value.strip()}
        if not parents:
            parents = {value.strip() for field, value in links if field == "parent_session_id" and value.strip()}
    if normalized in sessions:
        return True
    if parents:
        return parents == {normalized}
    if not sessions or len(normalized) < 8:
        return False

    from ..team.team_config import WORKER_PARENT_LENGTH
    if worker_prefixes is None:
        from ..team.catalog import TeamCatalog
        worker_prefixes = tuple(TeamCatalog.worker_prefixes(historical=True))
    token = normalized[:WORKER_PARENT_LENGTH].lower()
    for candidate in sessions:
        name = candidate.lower()
        for prefix in worker_prefixes:
            if name.startswith(prefix):
                stem = f"{prefix}{token}-"
                if name.startswith(stem) and len(name) > len(stem):
                    return True
                break
    return False


def _path_is_same_or_descendant(path_value: str, root_value: str) -> bool:
    path_text = str(path_value or "").strip()
    root_text = str(root_value or "").strip()
    if not path_text or not root_text:
        return False
    try:
        path = Path(path_text).expanduser().resolve()
        root = Path(root_text).expanduser().resolve()
        return path == root or root in path.parents
    except Exception:
        normalized_path = path_text.rstrip("/")
        normalized_root = root_text.rstrip("/")
        return normalized_path == normalized_root or normalized_path.startswith(f"{normalized_root}/")


def _issue_matches_workspace(issue: dict[str, Any], workspace_roots: list[str]) -> bool:
    roots = [str(item or "").strip() for item in workspace_roots if str(item or "").strip()]
    if not roots:
        return False

    workspace = issue.get("workspace")
    if not isinstance(workspace, dict):
        try:
            workspace = _build_issue_workspace_summary(issue)
        except Exception:
            workspace = {}

    candidate_paths: list[str] = []
    if isinstance(workspace, dict):
        for key in ("workdir", "output_root", "context_file", "log_file", "exitcode_file"):
            value = str(workspace.get(key, "") or "").strip()
            if value:
                candidate_paths.append(value)

        artifact_source = workspace.get("artifact_source")
        if isinstance(artifact_source, dict):
            value = str(artifact_source.get("root", "") or "").strip()
            if value:
                candidate_paths.append(value)

    if not candidate_paths:
        submit_input = submit_input_from_description(str(issue.get("description", "") or ""))
        value = str(submit_input.get("workdir", "") or "").strip()
        if value:
            candidate_paths.append(value)

    for candidate in candidate_paths:
        for root in roots:
            if _path_is_same_or_descendant(candidate, root):
                return True
    return False


def _issue_workspace_id(issue: dict[str, Any]) -> str:
    workspace = issue.get("workspace")
    if not isinstance(workspace, dict):
        try:
            workspace = _build_issue_workspace_summary(issue)
        except Exception:
            workspace = {}

    workspace_id = str(workspace.get("workspace_id", "") or "").strip()
    if workspace_id:
        return workspace_id

    workdir = str(workspace.get("workdir", "") or "").strip()
    if not workdir:
        return ""
    try:
        return Path(workdir).expanduser().resolve().name
    except Exception:
        return Path(workdir).name


def _issue_lookup_key(issue: dict[str, Any]) -> str:
    task_id = str(issue.get("id", "") or "").strip()
    if task_id:
        return f"id:{task_id}"
    identifier = str(issue.get("identifier", "") or "").strip()
    if identifier:
        return f"identifier:{identifier}"
    fingerprint = str(issue.get("fingerprint", "") or "").strip()
    if fingerprint:
        return f"fingerprint:{fingerprint}"
    return ""


def _issue_timestamp_value(issue: dict[str, Any]) -> float:
    for raw in (issue.get("updated_at"), issue.get("created_at")):
        text = str(raw or "").strip()
        if not text:
            continue
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            return datetime.fromisoformat(text).timestamp()
        except Exception:
            continue
    return 0.0


def _same_resolved_workdir(left: str, right: str) -> bool:
    return workdir_utils.same_resolved_path(str(left or "").strip(), str(right or "").strip())
