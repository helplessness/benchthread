"""HTTP adapters for the desktop-only workflow contract."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager

from fastapi import HTTPException
from fastapi.responses import JSONResponse

from .. import desktop_scope
from ..maintenance.paths import digest
from ..runtime.workspace_registry import registry_workspace
from ..workflow import desktop_actions as actions, private_templates as templates
from ..workflow.manager import WorkflowRunManager as Runs
from ..workflow.registry import WorkflowTemplateRegistry as Registry


@contextmanager
def errors():
    try:
        yield
    except actions.InvalidInputs as exc:
        raise HTTPException(400, {
            "error": "workflow_draft_inputs_invalid", "message": f"请检查运行参数。{exc.report.summary}。",
            **exc.report.to_dict(),
        }) from exc
    except desktop_scope.Unavailable as exc:
        code = str(exc)
        status = {"capability_disabled": 403, "authorization_expired": 403, "invalid_request": 400, "operation_unknown": 404,
                  "session_unavailable": 404, "draft_unavailable": 404, "workspace_unavailable": 404}.get(code, 409)
        raise HTTPException(status, {"code": code}) from exc
    except (ValueError, TypeError, KeyError) as exc:
        raise HTTPException(400, {"code": "invalid_request"}) from exc
    except OSError as exc:
        raise HTTPException(503, {"code": "outcome_unknown"}) from exc


def query_only(sync, auto_continue):
    if desktop_scope.managed() and (sync is True or auto_continue is True):
        raise HTTPException(400, {"code": "invalid_request"})


async def perform(workdir, draft_id, action, payload):
    from .workflow_api import _temporary_workflow_inputs, _schedule_workflow_auto_continue_for_run

    with errors():
        if action in {"continue", "abandon"}:
            response, rid = await asyncio.to_thread(
                actions.resume, workdir, draft_id, payload, _temporary_workflow_inputs, abandon=action == "abandon")
        else:
            response, rid = await asyncio.to_thread(
                actions.perform, workdir, draft_id, action, payload.model_dump(exclude_unset=True),
                _temporary_workflow_inputs)
        if rid:
            run = Runs.get(rid, workdir=workdir)
            if run and actions.visible(run, workdir, writable=True):
                response["auto_continue_scheduled"] = _schedule_workflow_auto_continue_for_run(run, workdir=workdir)
        return response


def decision(workdir, draft_id, operation_id):
    with errors():
        result = actions.decision(workdir, draft_id, operation_id)
        if result["status"] == "outcome_unknown":
            return JSONResponse({**result, "code": "outcome_unknown"}, status_code=202)
        return {"decision": result}


def template_list(workdir, include_disabled):
    with registry_workspace(workdir):
        items = [templates.projection(t) for t in Registry.list_templates(include_disabled=include_disabled)]
        deleted = {r["key"]: r["version"] for r in templates.records(workdir) if r["deleted"]}
    return {"templates": items, "count": len(items), "deleted_versions": deleted,
            "include_disabled": include_disabled}


def change_template(workdir, key, operation, expected, *, value=None, overwrite=False, force=False):
    with errors(), actions.writing(workdir) as owner, registry_workspace(workdir):
        desktop_scope.require(operation and key and expected is not None, "invalid_request")
        if value is None and (not force or not desktop_scope.local()):
            active = [r for r in Runs.list_runs(workdir=workdir, template_key=key) if r.status not in actions.TERMINAL]
            desktop_scope.require(not active, "template_in_use")
        signature = digest([owner, key, value, overwrite, force, expected])
        result = templates.commit(workdir, key=key, operation=operation, signature=signature,
                                  expected=expected, overwrite=overwrite, template=value)
        current = templates.record(workdir, key)
        response = {"decision": result, "count": len(Registry.list_templates()),
                    "template_key": key, "deleted": result["deleted"]}
        if not result["deleted"] and current["version"] == result["version"]:
            response["template"] = templates.projection(Registry.validate_payload(current["template"]))
        return response
