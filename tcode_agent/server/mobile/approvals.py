"""Resolve the same pending futures as the computer, without granting desktop powers."""
from __future__ import annotations

import json
import re

from ..input_limits import COMPOSER_CREDENTIAL
from ..state import ServerState
from .access import digest, require
from .workspace import visible_text

# These are workspace actions. OS permissions, arbitrary commands, trust
# changes, installation and computer broker approvals remain computer-only.
PROJECT_TOOLS = frozenset({"read", "write", "edit", "glob", "grep", "list", "ls", "multiedit",
                          "skill", "todo", "todo_read", "todo_write", "memory_read", "memory_write",
                          "memory_search", "knowledge_search", "apply_patch"})


def _stamp(device, request):
    return digest(device.focus + json.dumps(request, ensure_ascii=False, sort_keys=True, default=str))


def _describe(session, args):
    text = json.dumps(args, ensure_ascii=False, indent=2, default=str).replace(str(session.workdir) + "/", "")
    if (COMPOSER_CREDENTIAL.search(text) or re.search(
            r"(?:password|authorization|api[_-]?key|access[_-]?token|secret|private[_-]?key)\b", text, re.I)):
        return ""
    return text if len(text) <= 5000 and visible_text(text) == text else ""


def pending(gateway, device, session):
    request = ServerState.pending_permission_request(session.id)
    if not request or request.get("session_id") != session.id:
        return None
    name = request.get("tool_name", "")
    args = request.get("arguments") or {}
    turn = gateway.turns.get(session.id)
    owner = not turn or (turn.first.device.id == device.id and turn.first.device.agent)
    allowed = (device.options.approvals and owner and not args.get("sandbox_escalation")
               and not args.get("cloud_suggestion") and not args.get("source_session_id") and isinstance(name, str)
               and (name in PROJECT_TOOLS or re.fullmatch(r"mcp_[\w.-]{1,140}", name)))
    description = _describe(session, args) if allowed else ""
    if not description:
        return {"desktop": True}
    return dict(key=_stamp(device, request), tool=name, detail=description,
                task=bool(turn and turn.wait and name in PROJECT_TOOLS))


async def decide(gateway, device, data):
    require(device.agent and device.options.approvals)
    require(set(data) == {"key", "answer"} and data["answer"] in ("once", "task", "reject"), 400)
    async with gateway.writes:
        session = await gateway.reader.resolve(device.selection)
        gateway.check_current(device)
        ticket = pending(gateway, device, session)
        require(ticket and not ticket.get("desktop") and data["key"] == ticket["key"]
                and (data["answer"] != "task" or ticket["task"]), 409, "审批已处理或已过期")
        request = ServerState.pending_permission_request(session.id)
        # Resolve once. Only the ephemeral agent of this exact foreground
        # request may cache repeated permissions. Never persist "always".
        require(ServerState.resolve_permission_future(session.id, request["request_id"],
                "reject" if data["answer"] == "reject" else "once"), 409, "审批已过期")
        if data["answer"] == "task":
            turn = gateway.turns[session.id]
            turn.allowed_in_turn.add(ticket["tool"])
    gateway.changed(session.id, committed=True)
    return {"decided": True}
