"""Recheck a registered evidence policy at every delivery, including replay."""
from __future__ import annotations

import json

from ..plugins.packaged import LEGACY_WORKFLOWS, package_root, run_record
from .registry import WorkflowTemplateRegistry

_BLOCKED = "报告暂不能交付。私有证据或复核规则不可用，请检查原工作区授权并重新复核。"


def _declaration(run):
    key = getattr(run, "template_key", "")
    saved = (getattr(run, "metadata", None) or {}).get("presentation") or {}
    pinned = saved.get("report_validator")
    owner = LEGACY_WORKFLOWS["protected_reports"].get(key)
    token = WorkflowTemplateRegistry._plugin_registrations.get(key)
    template = WorkflowTemplateRegistry._plugin_templates.get(key)
    if owner:
        # Legacy runs predate the registration snapshot. Load the original
        # installation's declaration only. Missing packages never clear a hold.
        root = package_root(owner)
        files = (root / "workflows").glob("*/workflow.json")
        local = key.removeprefix(owner + ".")
        matched = [spec["metadata"]["presentation"]["report_validator"] for file in files
                   if not file.is_symlink() and file.resolve().is_relative_to(root)
                   and (spec := json.loads(file.read_bytes())).get("template_key") == local]
        if len(matched) != 1 or not matched[0]:
            raise ValueError
        declaration = matched[0]
    elif token and template:
        owner = token.source
        declaration = (template.metadata.get("presentation") or {}).get("report_validator")
    else:
        declaration = None
    if pinned is not None and pinned != declaration:
        raise ValueError
    return owner, declaration


def _references(record, key):
    refs = record.get(key, [])
    if (not isinstance(refs, list) or len(refs) > 2000
            or not all(isinstance(ref, str) and 0 < len(ref) <= 512 for ref in refs)):
        raise ValueError
    return set(refs)


def _assertions(run, source, policy):
    from ..server.state import ServerState
    from ..server.workflow_runtime import extract_json_payload_from_text
    from ..server.workdirs import resolve_user_workdir_path
    from ..workspace_lifecycle import assert_managed_workspace_creation_allowed

    stage = next((item for item in run.stage_states if item.stage_id == policy["stage"]), None)
    if not stage or stage.status != "committed":
        if getattr(run, "status", "") == "completed":
            raise ValueError
        return
    owner = tuple((run.metadata or {}).get(k) for k in ("tenant_id", "user_id", "workspace_id"))
    if not all(isinstance(k, str) and k.strip() for k in owner):
        raise ValueError
    base = ServerState.get_workdir()
    root = resolve_user_workdir_path(base, owner[2], tenant_id=owner[0], user_id=owner[1])
    assert_managed_workspace_creation_allowed(str(root), server_workdir=base)
    content = (stage.committed_result or {}).get("response") or stage.result_summary
    receipt = extract_json_payload_from_text(str(content or ""))
    id_key, refs_key = policy["record_id"], policy["references"]
    document = run_record(root, source, receipt[id_key], policy["record"])
    if document[id_key] != receipt[id_key] or refs_key not in document:
        raise ValueError
    refs = sorted(_references(receipt, refs_key) | _references(document, refs_key))
    if refs:
        from ..ontology_host import OntologyReadCapability
        store = OntologyReadCapability(base, owner, str(root))
        try:
            for i in range(0, len(refs), 20):
                checked = store.validate_report([{"text": "Workflow delivery references", "assertion_ids": refs[i:i+20]}])
                if checked.get("reference_status") != "current":
                    raise ValueError
        finally:
            store.close()


# A declaration selects a host operation, never a Python import or workspace command.
_VALIDATORS = {"workspace-assertions-v1": _assertions}


def delivery_error(run):
    try:
        source, declaration = _declaration(run)
        if declaration is not None:
            _VALIDATORS[declaration["kind"]](run, source, declaration)
    except Exception:
        # Includes revoked permissions, missing artifacts and unavailable stores.
        return _BLOCKED
    return ""
