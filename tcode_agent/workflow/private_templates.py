"""Desktop-only private templates. The installation is a read-only source."""
from __future__ import annotations

import copy
from pathlib import Path

from .. import desktop_scope as desktop
from ..maintenance.paths import Blocked, digest, read_json, write_json
from ..runtime.workspace_registry import plugin_workspace
from .registry import WorkflowTemplateRegistry as Registry


def _path(workdir, key):
    # A lower-case canonical filename avoids APFS case aliases.
    safe = Registry._normalize_template_key(key).casefold()
    return desktop.checked(Path(workdir) / ".tcode/workflow/templates" / (safe + ".json"))


def record(workdir, key):
    owner = desktop.scope(workdir)
    path = _path(workdir, key)
    if not path.exists():
        return {"version": 0, "deleted": True, "operations": {}}
    try:
        row = read_json(path)
        desktop.require(row["owner"] == owner and row["key"].casefold() == key.casefold()
                        and row["version"] > 0 and isinstance(row["operations"], dict)
                        and row["operations"][digest([row["source_draft_id"], row["operation_id"]])]["version"] == row["version"]
                        and row["digest"] == digest(row["template"]), "template_unverified")
        return row
    except (Blocked, TypeError, KeyError, AttributeError) as exc:
        raise desktop.Unavailable("template_unverified") from exc


def records(workdir):
    desktop.scope(workdir)
    directory = desktop.checked(Path(workdir) / ".tcode/workflow/templates")
    for path in directory.glob("*.json"):
        try:
            yield record(workdir, path.stem)
        except (OSError, ValueError):
            continue


def visible():
    """Never cache a private template in the process-wide built-in registry."""
    directory = plugin_workspace.get()
    if not directory or not desktop.managed():
        return {}
    try:
        result = {}
        for row in records(directory):
            if not row["deleted"]:
                template = Registry.validate_payload(row["template"])
                if template.template_key == row["key"]:
                    result[template.template_key] = template
        return result
    except (OSError, ValueError):
        return {}


def projection(template):
    data = template.to_dict(include_prompt_content=False)
    meta = data.get("metadata", {})
    data["source"] = "private" if meta.get("desktop_private") else (
        "plugin" if template.template_key in Registry._plugin_templates else "builtin")
    data["version"] = meta.get("version", 1)
    return data


def writable_key(workdir, key, draft_id=""):
    from .drafts import WorkflowDraftStore
    from ..runtime.workspace_registry import registry_workspace

    with registry_workspace(workdir):
        reserved = {*Registry._builtin_templates(), *Registry._plugin_templates}
    desktop.require(key.casefold() not in {name.casefold() for name in reserved}, "installation_read_only")
    # Scan original reservations even after the publishing process has exited.
    for path in WorkflowDraftStore._root(workdir).glob("*.json"):
        try:
            draft = read_json(desktop.checked(path))
        except Blocked as exc:
            raise desktop.Unavailable("reservation_unverified") from exc
        reservation = draft.get("reservation") or {}
        if (reservation.get("action") == "publish"
                and reservation["template_key"].casefold() == key.casefold()
                and draft.get("draft_id") != draft_id):
            raise desktop.Unavailable("operation_pending")


def commit(workdir, *, key, operation, signature, expected, overwrite, template=None,
           draft_id="", verified=False, source_run_id="", run_version=None):
    """Called under the shared workspace action lock. Retain decisions across deletion."""
    owner = desktop.scope(workdir)
    old = record(workdir, key)
    ref = digest([draft_id, operation])
    prior = old["operations"].get(ref)
    if prior:
        desktop.require(prior["signature"] == signature, "idempotency_conflict")
        return prior
    writable_key(workdir, key, draft_id)
    desktop.require(old["version"] == expected and (template is None and not old["deleted"]
                    or template is not None and bool(overwrite) == (not old["deleted"])), "version_conflict")
    version = expected + 1
    value = None
    if template is not None:
        value = copy.deepcopy(template)
        value["template_key"] = key
        meta = value.setdefault("metadata", {})
        for field in ("source_run_id", "source_draft_id", "source_run_version", "temporary",
                      "source_acceptance", "plugin", "plugin_id", "routing_hints"):
            meta.pop(field, None)
        if not desktop.local():
            for field in ("tenant_id", "owner", "owner_tenant_id", "source", "workspace_id",
                          "source_type", "permissions", "share", "approved", "global"):
                meta.pop(field, None)
        meta.update(private=True, desktop_private=True, owner_user_id=owner["user_id"],
                    publication_state="published", version=version,
                    workflow_maturity="verified" if verified else "experimental",
                    validation_status="accepted" if verified else "unverified")
        if draft_id:
            meta.update(source_draft_id=draft_id, source_run_id=source_run_id, source_run_version=run_version)
        if not verified:
            meta["routing"] = {**(meta.get("routing") or {}), "enabled": False, "auto_start": False}
        value = Registry.validate_payload(value).to_dict(include_prompt_content=True)
    decision = {"version": version, "digest": digest(value), "signature": signature,
                "operation_id": operation, "key": key, "deleted": value is None,
                "source_draft_id": draft_id, "source_run_id": source_run_id}
    row = {**decision, "owner": owner, "template": value,
           "operations": {**old["operations"], ref: decision}}
    path = _path(workdir, key)
    path.parent.mkdir(parents=True, exist_ok=True)
    desktop.require(desktop.scope(workdir) == owner and record(workdir, key) == old, "version_conflict")
    write_json(path, row)
    return decision
