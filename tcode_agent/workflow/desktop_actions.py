"""Serializable desktop workflow actions. No read endpoint calls a recovery routine."""
from __future__ import annotations

import copy
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from .. import desktop_scope as desktop
from ..atomic_storage import file_transaction
from ..desktop_scope import require
from ..maintenance.paths import digest
from ..maintenance.runtime import background_allowed
from ..workspace_lifecycle import workspace_mutation_lock
from . import private_templates
from .drafts import WorkflowDraftStore as Drafts
from .manager import WorkflowRunManager as Runs
from .registry import WorkflowTemplateRegistry as Registry
from .validation import validate_workflow_inputs

class InvalidInputs(ValueError):
    def __init__(self, report):
        super().__init__(report.summary)
        self.report = report


TERMINAL = {"completed", "terminated", "failed", "cancelled"}


@contextmanager
def writing(workdir):
    """No await while holding these locks. One workspace covers key and draft conflicts."""
    with workspace_mutation_lock, Runs._LOCK:
        owner = desktop.scope(workdir)
        require(not desktop.local() or background_allowed(), "capability_disabled")
        marker = desktop.checked(Path(workdir) / ".tcode/workflow/desktop-actions")
        desktop.checked(marker.with_suffix(".lock"))
        with file_transaction(marker):
            require(desktop.scope(workdir) == owner)
            yield owner


def _save(draft, workdir, **changes):
    require(draft["desktop_scope"] == desktop.scope(workdir))
    draft.setdefault("definition", Drafts.definition(draft))
    if changes.get("status", draft["status"]) != "editing" or changes.get("deleted"):
        draft.pop("_editors", None)
    if changes.get("deleted"):
        draft.pop("_history", None)
    draft.update(changes, revision=draft["revision"] + 1, updated_at=time.time())
    Drafts._write(draft, workdir)


def _draft(workdir, draft_id):
    scope = desktop.scope(workdir)
    draft = Drafts.load_record(draft_id, user_id=scope["user_id"], workdir=workdir)
    require(draft and draft.get("desktop_scope") == scope and not draft.get("deleted"), "draft_unavailable")
    desktop.session_record(draft["session_id"], directory=workdir)
    return draft


def _bound(run, draft, *, provisional=False):
    meta = run.metadata
    op = meta.get("operation_id")
    link = draft.get("reservation") if provisional else draft.get("decisions", {}).get(op)
    return bool(link and link.get("operation_id") == op and link.get("run_id") == run.run_id
                and link.get("action") in ("confirm", "restart")
                and link.get("session_id") == run.session_id
                and link.get("binding") == meta.get("draft_binding")
                and link.get("previous_run_id") == meta.get("previous_run_id")
                and link.get("expected_revision") == meta.get("draft_revision")
                and draft["desktop_scope"] == meta.get("desktop_scope"))


def visible(run, workdir, *, writable=False):
    """Missing reverse links are isolated. Earlier committed terminal runs remain readable."""
    if not desktop.managed():
        return True
    try:
        owner = desktop.scope(workdir)
        meta = run.metadata
        if writable and not desktop.local() and meta.get("authority_epoch") != desktop.decision_epoch():
            return False
        if meta.get("desktop_scope") != owner or meta.get("desktop_removed"):
            return False
        if run.session_id:
            desktop.session_record(run.session_id, directory=workdir)
        draft_id = meta.get("workflow_draft_id")
        if not draft_id:
            return meta.get("created_from") != "temporary_workflow_draft"
        draft = _draft(workdir, draft_id)
        if not _bound(run, draft):
            return False
        if draft["source_run_id"] != run.run_id:
            return not writable and run.status in TERMINAL
        return not writable or not draft.get("reservation")
    except (ValueError, KeyError, OSError):
        return False


def validate_write(run, workdir, creating):
    owner = desktop.scope(workdir)
    require(background_allowed(), "capability_disabled")
    meta = run.metadata
    if not creating:
        require(visible(run, workdir, writable=True), "run_not_current")
        return
    if run.session_id:
        desktop.session_record(run.session_id, directory=workdir)
    for field in ("tenant_id", "user_id", "workspace_id"):
        require(not meta.get(field) or meta[field] == owner[field])
        meta[field] = owner[field]
    meta["desktop_scope"] = owner
    if not desktop.local():
        meta["authority_epoch"] = desktop.decision_epoch()
    if meta.get("workflow_draft_id") or meta.get("created_from") == "temporary_workflow_draft":
        draft = _draft(workdir, meta.get("workflow_draft_id"))
        require(_bound(run, draft, provisional=True), "unverified_reservation")


def terminal(run, workdir):
    """Only the executor (or explicit recovery), never a status GET, updates a draft."""
    draft_id = run.metadata.get("workflow_draft_id")
    if not draft_id or run.status not in TERMINAL:
        return
    draft = _draft(workdir, draft_id)
    if not _bound(run, draft) or draft["source_run_id"] != run.run_id or draft.get("reservation"):
        return
    if draft["status"] in ("published", "saved"):
        return
    state = run.status
    if state == "completed":
        accepted = run.metadata.get("delivery_record", {}).get("acceptance") == "accepted"
        state = "accepted" if accepted else "awaiting_acceptance"
    if draft["status"] != state or draft.get("source_run_version") != run.version:
        _save(draft, workdir, status=state, source_run_version=run.version)


def claim_dispatch(run, workdir):
    if not desktop.managed():
        return True
    if not desktop.local() and (not background_allowed() or not visible(run, workdir, writable=True)):
        return False
    if not run.metadata.get("workflow_draft_id"):
        return True
    with writing(workdir):
        latest = Runs.get(run.run_id, workdir=workdir)
        if not latest or latest.version != run.version or not visible(latest, workdir, writable=True):
            return False
        draft = _draft(workdir, run.metadata["workflow_draft_id"])
        claim = [run.run_id, run.version]
        if draft.get("claimed") == claim:
            return False
        _save(draft, workdir, claimed=claim)
        return True


def view(draft, workdir, session_id=""):
    result = Drafts.view(draft, session_id)
    result.pop("decisions", None)
    result.pop("reservation", None)
    if draft.get("decisions"):
        result["last_decision"] = max(draft["decisions"].values(), key=lambda row: row["revision"])
    pending = draft.get("reservation")
    if pending:
        result["pending"] = {k: pending.get(k) for k in ("operation_id", "action", "binding")}
    if draft.get("source_run_id"):
        run = Runs.get(draft["source_run_id"], workdir=workdir)
        if not run or not _bound(run, draft):
            result["check_state"] = "unknown"
        else:
            result["source_run_version"] = run.version
    return result


def listing(drafts, workdir, session_id=""):
    rows = []
    for draft in drafts:
        try:
            if draft.get("deleted"):
                continue
            rows.append(view(_draft(workdir, draft["draft_id"]), workdir, session_id))
        except (KeyError, ValueError, OSError):
            continue
    return rows


def decision(workdir, draft_id, operation):
    draft = _draft(workdir, draft_id)
    result = draft.get("decisions", {}).get(operation)
    if result:
        desktop.session_record(result["session_id"], directory=workdir)
        return result
    pending = draft.get("reservation") or {}
    require(pending.get("operation_id") == operation, "operation_unknown")
    return {"status": "outcome_unknown", "operation_id": operation,
            "run_id": pending.get("run_id"), "action": pending["action"]}


def _find_run(workdir, draft):
    source = draft.get("source_run_id")
    run = Runs.get(source, workdir=workdir) if source else None
    require(run and _bound(run, draft) and run.status in TERMINAL, "source_not_terminal")
    return run


def _source(workdir, draft, data):
    require(data.get("source_run_id") and data.get("expected_run_version"), "invalid_request")
    run = _find_run(workdir, draft)
    require(run.run_id == data["source_run_id"] and run.version == data["expected_run_version"]
            and run.status == "completed", "version_conflict")
    return run


def _save_template(draft, data, source):
    require(data.get("template_key") and data.get("display_name") and data.get("description") is not None,
            "invalid_request")
    value = copy.deepcopy(draft["template"])
    value.update({k: data[k].strip() for k in ("template_key", "display_name", "description")})
    if not (value.get("input_contract") or {}).get("properties"):
        value["input_contract"] = {"type": "object", "properties": {
            "target_description": {"type": "string", "description": "本次运行的目标与约束"}},
            "required": ["target_description"]}
    value["metadata"].update(
        private=True, owner_user_id=draft["owner_user_id"], publication_state="draft",
        source_run_id=source.run_id, source_run_version=source.version, source_draft_id=draft["draft_id"],
        source_acceptance=source.metadata.get("delivery_record", {}).get("acceptance") or "pending")
    return Registry.validate_payload(value).to_dict(include_prompt_content=True)


def _reserve(draft, workdir, action, data, signature, binding, **fields):
    item = {"action": action, "operation_id": data["operation_id"], "signature": signature, "binding": binding,
            "session_id": data["session_id"], "expected_revision": data["expected_revision"], **fields}
    if not desktop.local():
        item["authority_epoch"] = desktop.decision_epoch()
    existing = draft.get("reservation")
    if existing:
        require(all(existing.get(k) == v for k, v in item.items()) and
                existing["expected_revision"] + 1 == draft["revision"], "reservation_mismatch")
        return existing
    if action in ("confirm", "restart"):
        item["run_id"] = "wf-" + uuid.uuid4().hex[:12]
    # Keep the authorized input only until the decision is filled in.
    _save(draft, workdir, reservation={**item, "request": data})
    return draft["reservation"]


def _complete(workdir, draft, item, status, **fields):
    current = _draft(workdir, draft["draft_id"])
    require(current == draft and (not current.get("reservation") or current["reservation"] == item),
            "reservation_mismatch")
    desktop.session_record(item["session_id"], directory=workdir)
    result = {k: v for k, v in item.items() if k != "request"}
    result.update(status=status, revision=draft["revision"] + 1)
    draft.setdefault("decisions", {})[result["operation_id"]] = result
    draft.pop("reservation", None)
    _save(draft, workdir, status=status, **fields)
    return result


def _run(workdir, draft, action, data, signature, inputs):
    previous = draft["source_run_id"]
    if action == "confirm":
        require(draft["status"] == "editing" and not previous and not data.get("previous_run_id"),
                "version_conflict")
        Drafts.check_editor(draft, data["session_id"])
    else:
        require(data.get("previous_run_id"), "invalid_request")
        require(draft["status"] not in ("editing", "published") and data["previous_run_id"] == previous,
                "version_conflict")
        _find_run(workdir, draft)
    template = Drafts.validate_template(copy.deepcopy(draft["template"]))
    require(all(s.owner == "build" and not s.allowed_tools and not s.review_gate for s in template.stages),
            "plan_permission_conflict")
    values = inputs(template, draft["goal"], data.get("input_payload"))
    report = validate_workflow_inputs(template, values)
    if not report.ok:
        raise InvalidInputs(report)
    binding = digest([signature, previous, template.to_dict(), values])
    item = _reserve(draft, workdir, action, data, signature, binding, previous_run_id=previous)
    sid = item["session_id"]
    desktop.session_record(sid, directory=workdir)
    run = Runs._load(item["run_id"], workdir, include_pending=True)
    if run is None:
        require(not Runs._run_path(item["run_id"], workdir).exists(), "unverified_reservation")
        run = Runs.create_run_from_template(template=template, session_id=sid, input_payload=values,
            run_id=item["run_id"], workdir=workdir, metadata={
                "created_from": "temporary_workflow_draft", "workflow_draft_id": draft["draft_id"],
                "operation_id": item["operation_id"], "draft_revision": data["expected_revision"],
                "draft_binding": binding, "previous_run_id": previous, "model": draft.get("model", ""),
                "requires_explicit_confirmation": True, "plan": {"confirmed": True,
                    "revision": Drafts.definition(draft)["revision"], "inputs_validated": True}})
    require(_bound(run, draft, provisional=True) and run.status == "queued" and run.version == 1
            and digest([signature, previous, run.metadata.get("template_snapshot"), run.input_payload]) == binding,
            "unverified_reservation")
    if previous:
        _find_run(workdir, draft)
    result = _complete(workdir, draft, item, "running", source_run_id=run.run_id, source_run_version=run.version,
                       saved_template=None, saved_template_digest=None, claimed=None)
    _project_start(workdir, draft, run)
    return result


def _project_start(workdir, draft, run):
    # Interruption after the link and before the journal is recoverable. The
    # existing ResearchEventSink deduplicates by source ID and stable state.
    marker = [run.run_id, 1]
    if draft.get("projected_start") == marker:
        return
    from .manager import _append_research_workflow_snapshot
    if _append_research_workflow_snapshot(run, workdir) is not False:
        _save(draft, workdir, projected_start=marker)


def _publish(workdir, draft, data, signature, source):
    require(data.get("saved_template_digest") and data.get("template_key") and data.get("display_name")
            and data.get("expected_template_version") is not None and type(data.get("overwrite")) is bool,
            "invalid_request")
    require(draft["status"] == "saved" and draft["saved_template_digest"] == data["saved_template_digest"]
            == digest(draft["saved_template"]) and draft["source_run_version"] == source.version, "version_conflict")
    template = copy.deepcopy(draft["saved_template"])
    key = data["template_key"].strip()
    template.update(template_key=key, display_name=data["display_name"].strip())
    Registry.validate_payload(template)
    private_templates.writable_key(workdir, key, draft["draft_id"])
    expected = data["expected_template_version"]
    old = private_templates.record(workdir, key)
    if not draft.get("reservation"):
        require(old["version"] == expected and data["overwrite"] != old["deleted"], "version_conflict")
    verified = source.metadata.get("delivery_record", {}).get("acceptance") == "accepted"
    binding = digest([signature, template, verified])
    item = _reserve(draft, workdir, "publish", data, signature, binding,
                    template_key=key, template_version=expected + 1, expected_template_version=expected)
    _source(workdir, draft, data)
    desktop.session_record(item["session_id"], directory=workdir)
    publication = private_templates.commit(workdir, key=key, operation=item["operation_id"],
        signature=binding, expected=expected, overwrite=data["overwrite"], template=template,
        draft_id=draft["draft_id"], verified=verified, source_run_id=source.run_id, run_version=source.version)
    require(publication["version"] == item["template_version"], "version_conflict")
    # The original template has already committed, even if this final replacement fails.
    return _complete(workdir, draft, item, "published", published_template={
        **publication, "workflow_maturity": "verified" if verified else "experimental"})


def perform(workdir, draft_id, action, data, inputs):
    with writing(workdir) as owner:
        draft = _draft(workdir, draft_id)
        op = data.get("operation_id")
        require(op and data.get("session_id") and data.get("expected_revision"), "invalid_request")
        desktop.session_record(data["session_id"], directory=workdir)
        signature = digest([owner, draft_id, action, {k: v for k, v in data.items()
                            if k not in ("workdir_name", "workdir_path")}])
        existing = draft.get("decisions", {}).get(op)
        pending = draft.get("reservation")
        if existing:
            require(existing["signature"] == signature, "idempotency_conflict")
            resume_id = None
            if (not desktop.local() and background_allowed() and existing.get("run_id")
                    and existing["run_id"] == draft.get("source_run_id")
                    and existing.get("authority_epoch") == desktop.decision_epoch()
                    and not draft.get("claimed") and not pending):
                # Named sites never sweep every user's work at startup. An
                # explicit retry may repair an unclaimed, committed first step.
                run = Runs.get(existing["run_id"], workdir=workdir)
                if run and run.version == 1 and run.status == "queued" and visible(run, workdir, writable=True):
                    _project_start(workdir, draft, run)
                    resume_id = run.run_id
            return _response(workdir, draft, existing), resume_id
        if pending:
            require(pending["operation_id"] == op, "operation_pending")
            require(pending["signature"] == signature, "idempotency_conflict")
        else:
            require(data["expected_revision"] == draft["revision"], "version_conflict")
        if action in ("confirm", "restart"):
            require(background_allowed(), "capability_disabled")
            result = _run(workdir, draft, action, data, signature, inputs)
        else:
            source = _source(workdir, draft, data)
            if action == "save":
                require(draft["status"] not in ("published", "saved"), "version_conflict")
                template = _save_template(draft, data, source)
                result = _complete(workdir, draft, {"action": action, "operation_id": op, "signature": signature,
                    "session_id": data["session_id"], "saved_template_digest": digest(template),
                    "source_run_id": source.run_id, "source_run_version": source.version}, "saved",
                    saved_template=template, saved_template_digest=digest(template), source_run_version=source.version)
            else:
                require(action == "publish", "invalid_request")
                result = _publish(workdir, draft, data, signature, source)
        return _response(workdir, draft, result), result.get("run_id")


def _response(workdir, draft, result):
    response = {"decision": result, "draft": view(draft, workdir), "auto_continue_scheduled": False}
    if result.get("run_id"):
        run = Runs.get(result["run_id"], workdir=workdir)
        if run:
            response["run"] = run.to_dict()
    if result["action"] == "save" and result.get("saved_template_digest") == draft.get("saved_template_digest"):
        response["template"] = draft["saved_template"]
    if result["action"] == "publish":
        row = private_templates.record(workdir, result["template_key"])
        if row["version"] == result["template_version"] and not row["deleted"]:
            response["template"] = row["template"]
            response["workflow_maturity"] = row["template"]["metadata"]["workflow_maturity"]
    return response


def resume(workdir, draft_id, op, inputs, *, abandon=False):
    with writing(workdir):
        draft = _draft(workdir, draft_id)
        item = draft.get("reservation") or {}
        require(item.get("operation_id") == op, "operation_unknown")
        if not desktop.local():
            require(item.get("authority_epoch") == desktop.decision_epoch(), "authorization_expired")
        if abandon:
            if item.get("run_id"):
                require(not Runs._run_path(item["run_id"], workdir).exists(), "already_committed")
            else:
                row = private_templates.record(workdir, item["template_key"])
                require(digest([draft_id, op]) not in row["operations"] and row["version"] == item["expected_template_version"],
                        "already_committed")
            draft.setdefault("decisions", {})[op] = {k: v for k, v in item.items() if k != "request"}
            draft["decisions"][op].update(status="abandoned", revision=draft["revision"] + 1)
            draft.pop("reservation")
            _save(draft, workdir)
            return {"decision": draft["decisions"][op]}, None
        data = item["request"]
        require(data["operation_id"] == op, "reservation_mismatch")
    # Re-enter with all original preconditions, including the digest, under lock.
    return perform(workdir, draft_id, item["action"], data, inputs)


def read_draft(workdir, draft_id):
    return _draft(workdir, draft_id)


def edit(workdir, draft_id, revision, update=None, *, action="update"):
    with writing(workdir) as owner:
        draft = _draft(workdir, draft_id)
        require(revision, "invalid_request")
        require(draft["revision"] == revision and not draft.get("reservation"), "version_conflict")
        if update:
            sid = update.session_id or ""
            if sid:
                desktop.session_record(sid, directory=workdir)
            Drafts.edit_locked(draft, update, workdir=workdir, action=action)
            return view(draft, workdir, sid)
        if draft.get("source_run_id") and not draft.get("removed_source"):
            _find_run(workdir, draft)
        # Preserve the reverse link and decisions, including a published source.
        _save(draft, workdir, deleted=True)


def remove_run(run, workdir):
    from ..maintenance.paths import write_json
    draft = _draft(workdir, run.metadata["workflow_draft_id"])
    require(_bound(run, draft) and not draft.get("reservation") and run.status in TERMINAL, "version_conflict")
    run.metadata["desktop_removed"] = True
    write_json(Runs._run_path(run.run_id, workdir), run.to_dict())
    if run.run_id == draft["source_run_id"]:
        _save(draft, workdir, removed_source=True)


def recover(workdir, inputs):
    """Finish only provable local decisions. Never infer a job from status alone."""
    owner = desktop.scope(workdir)
    for draft in Drafts.list(user_id=owner["user_id"], workdir=workdir):
        try:
            pending = draft.get("reservation")
            if pending:
                resume(workdir, draft["draft_id"], pending["operation_id"], inputs)
            elif draft.get("source_run_id"):
                run = Runs.get(draft["source_run_id"], workdir=workdir)
                if run:
                    with writing(workdir):
                        latest = _draft(workdir, draft["draft_id"])
                        if latest["source_run_id"] != run.run_id or latest.get("reservation"):
                            continue
                        _project_start(workdir, latest, run)
                        terminal(run, workdir)
        except (ValueError, OSError, KeyError, TypeError):
            continue
