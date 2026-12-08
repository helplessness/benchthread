"""Recover saved supervisor work for an explicit continuation of the last turn."""

import re

from ..session.manager import SessionManager
from ..subtask_handoff import build_subtask_tool_trace, completed_subtask_work


_CONTINUE = re.compile(r"(?:请)?继续(?:执行|完成)?|(?:please\s+)?(?:continue|resume)", re.I)


async def load_subtask_continuation(session, messages, user_text):
    if session is None or not _CONTINUE.fullmatch(user_text.strip().rstrip("。.!！")):
        return {}
    previous = next((message for message in reversed(messages) if message.role == "user"), None)
    if previous is None or not previous.id:
        return {}
    last_turn = (session.metadata or {}).get("last_turn") or {}
    if last_turn.get("user_message_id") != previous.id or last_turn.get("state") not in {
        "interrupted", "cancelled", "failed", "blocked", "partial",
    }:
        return {}

    origin = (previous.metadata or {}).get("subtask_resume_origin") or previous.id
    children = await SessionManager.list(
        parent_id=session.id,
        tenant_id=session.tenant_id,
        user_id=session.user_id,
        workspace_id=session.workspace_id,
        include_archived=False,
    )
    candidates = []
    for child in children:
        metadata = child.metadata or {}
        parent_turn = (metadata.get("research_parent_context") or {}).get("turn_id")
        if metadata.get("task_child_policy") != "persistent" or parent_turn not in {
            f"turn-{previous.id}", f"turn-{origin}",
        }:
            continue
        if not metadata.get("supervisor_task"):
            continue
        turn = metadata.get("active_turn") or metadata.get("last_turn") or {}
        state = turn.get("state", "unknown")
        candidates.append((state, child))
    candidates.sort(key=lambda item: item[0] == "completed")
    tasks = []
    for state, child in candidates[:4]:
        work = completed_subtask_work(build_subtask_tool_trace(child.messages), max_items=6)
        tasks.append({
            "task_id": child.id,
            "agent": child.agent_name,
            "state": state,
            "completed_work": [
                {"tool": item["tool_name"], "result": item["output_preview"]}
                for item in work
            ],
        })
    return {"origin": origin, "tasks": tasks, "omitted": len(candidates) - len(tasks)} if tasks else {}
