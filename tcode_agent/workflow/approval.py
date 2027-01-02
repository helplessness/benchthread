"""Optional additional approval requirements owned by installed presets.

This check can block a route. It cannot grant tool access, override applicability,
or authorize a queued job. A marker is never proof of successful execution.
"""
from __future__ import annotations

from dataclasses import replace
import os
from pathlib import Path

from ..plugins.packaged import LEGACY_WORKFLOWS, contributions


def _policy(key, *, template=False):
    key = str(key or "").strip()
    if not key:
        return None
    required = LEGACY_WORKFLOWS["approval_owners"].get(key)
    matches = []
    for source, rule in contributions("approval"):
        if (key == rule["template"] if template else key in rule["agents"]):
            if required and source != required:
                raise ValueError("Approval owner mismatch")
            matches.append(rule)
    if len(matches) > 1 or (required and not matches):
        raise ValueError("Approval policy unavailable")
    return next(iter(matches), None)


def agent_requires_approval(agent_name):
    try:
        return _policy(agent_name) is not None
    except ValueError:
        return True


def _read(rule, workdir, path=None):
    """Check a single owner-scoped regular file without following links."""
    from fastapi import HTTPException
    from ..server.managed_files import opened

    if not workdir:
        raise ValueError("Approval workspace unavailable")
    base = Path(workdir).expanduser().resolve()
    if path and not isinstance(path, str):
        raise ValueError("Invalid approval path")
    location = base / (path or rule["file"])
    if (not location.is_relative_to(base) or any(p.startswith(".") for p in location.relative_to(base).parts)
            or location.suffix.lower() != Path(rule["file"]).suffix.lower()):
        raise ValueError("Invalid approval path")
    try:
        with opened(base, location) as stream:
            if os.fstat(stream.fileno()).st_nlink != 1:
                raise ValueError
            raw = stream.read(1_048_577)
        if len(raw) > 1_048_576:
            raise ValueError
        lines = raw.decode("utf-8").splitlines()
    except (OSError, ValueError, HTTPException) as exc:
        raise ValueError("Approval file unavailable") from exc
    if not lines or _pair(lines[0]) != _pair(rule["marker"]):
        raise ValueError("Approval marker required")
    modes = [v for line in lines[1:] for k, v in [_pair(line)] if k == rule["mode_field"]]
    return str(location), modes[0] if len(modes) == 1 else ""


def _pair(text):
    key, sep, value = text.partition(":")
    return (key.strip().casefold(), value.strip().casefold()) if sep else ("", "")


def delegation_refusal(context, title):
    from ..types import ToolResult
    policy = None
    try:
        policy = _policy(context.agent)
        if policy:
            _read(policy, (context.extra or {}).get("workdir"))
    except ValueError as exc:
        return ToolResult(title=title, output=str(exc), error="approval_required", metadata={
            "error": "approval_required", "required_file": (policy or {}).get("file", ""),
            "required_marker": (policy or {}).get("marker", "")})
    return None


def require_workflow_approval(template_key, workdir, inputs):
    rule = _policy(template_key, template=True)
    if not rule:
        return inputs
    field = rule["field"]
    path, _ = _read(rule, workdir, (inputs or {}).get(field))
    return {**(inputs or {}), field: path}


def guard_approval_route(decision, requested_agent_name, *, workdir=None, message=""):
    try:
        rule = _policy(requested_agent_name)
    except ValueError:
        return replace(decision, should_start=False, template_key="", intent_family="brainstorm",
                       should_delegate_to_recommended_agent=False, reason="审批规则不可用")
    if not rule:
        return decision
    text = str(message or "").strip().casefold()
    resume = (not text or any(word in text for word in rule["resume"])
              or (decision.signals or {}).get("follow_up_hits"))
    mode = ""
    if resume and not any(word in text for word in rule["restart"]):
        try:
            _, mode = _read(rule, workdir)
        except ValueError:
            pass
    signals = dict(decision.signals or {})
    signals.pop("approved_mode", None)
    base = replace(decision, should_start=False, template_key="", intent="approval_required",
                   intent_family="brainstorm", missing_required=[], recommended_agent=rule["runtime"],
                   recommended_scheduler_mode="supervisor", should_delegate_to_recommended_agent=False,
                   signals=signals)
    if mode not in {"workflow_loop", "agent_loop", "direct"}:
        return base
    signals["approved_mode"] = mode
    if mode == "workflow_loop":
        from .registry import WorkflowTemplateRegistry
        if not WorkflowTemplateRegistry.get(rule["template"]):
            signals["workflow_template_unavailable"] = rule["template"]
            return replace(base, intent="workflow_unavailable", intent_family="domain_task",
                           reason="已批准的工作流目前不可用。")
        return replace(base, should_start=True, template_key=rule["template"], intent=rule["template"],
                       intent_family="workflow", reason="恢复已批准的工作流",
                       input_payload={**base.input_payload, rule["field"]: rule["file"]})
    return replace(base, intent="approved_resume", reason="继续已批准的任务",
                   intent_family="direct_execution" if mode == "direct" else "agent_loop")


def resume_guidance(decision):
    mode = (decision.signals or {}).get("approved_mode")
    if mode not in {"direct", "agent_loop"}:
        return ""
    rule = _policy(decision.recommended_agent)
    return rule.get("guidance", {}).get(mode, "") if rule else ""
