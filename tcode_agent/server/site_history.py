"""A named site's P1-B transcript admits personal sources only.

Shared Wiki is a separate, read-only surface. A mixed transcript may still
show independent plain user input. It cannot seed a model turn or a restore.
Filtering is a projection and never rewrites the evidence or event journal.
"""
from __future__ import annotations

import json
import re
import unicodedata
from typing import Any

from .. import desktop_scope
from .server_discovery import configured

# Include old side-chat metadata even when display messages have been compacted.
DERIVED = frozenset(("side_chat_context", "side_chat_imports", "shared_source_id",
                     "share_id", "share_ids", "revocable_sources", "shared_sources",
                     "source_grants", "share_grants", "grant_id", "wiki_source_id"))
ENCODED = frozenset(("message_json", "metadata_json", "display_messages_json", "payload_json"))


def restricted(value: Any, depth=0):
    if depth > 48:
        return True
    if isinstance(value, (list, tuple)):
        return any(restricted(item, depth+1) for item in value)
    if not isinstance(value, dict):
        return False
    for key, item in value.items():
        if not item:
            continue
        if key in DERIVED or key == "wiki_context" and (not isinstance(item, dict)
                or item.get("page") or item.get("source_id") or item.get("sources")):
            return True
        if key in ("access", "source_access", "mode", "permission") and item in ("shared_read_only", "wiki_read"):
            return True
        if key in ENCODED and isinstance(item, str):
            try:
                item = json.loads(item)
            except (ValueError, RecursionError):
                return True
        if restricted(item, depth+1):
            return True
    return False


def _binding(directory):
    try:
        return desktop_scope.scope(directory)
    except (ValueError, OSError, TypeError):
        return None


def _bound_to(session, owner):
    metadata = session.metadata or {}
    return bool(owner and all(getattr(session, k) == owner[k] for k in ("tenant_id", "user_id", "workspace_id"))
                and metadata.get("workspace_generation") == owner["generation"]
                and metadata.get("private_site") == owner["instance"])


def bound(session):
    """Orphaned rows and rows imported without a site workspace are unavailable."""
    return bool(session and _bound_to(session, _binding(session.workdir)))


def mixed_messages(messages):
    from ..session.manager import SessionManager
    return any(restricted(m if isinstance(m, dict) else SessionManager._message_to_dict(m)) for m in messages)


def _personal(session, owner):
    return (_bound_to(session, owner) and not restricted(session.metadata)
            and not mixed_messages(session.messages) and not mixed_messages(session.display_messages))


def private(session):
    return not configured() or bool(session and _personal(session, _binding(session.workdir)))


def read_bindings(directories):
    """One synchronous read only. Do not retain permissions across polls or changes of principal."""
    return {d: _binding(d) for d in set(directories)}


def private_in_batch(session, bindings):
    # Recheck the live row and all messages, even when the directory is shared.
    return _personal(session, bindings.get(session.workdir))


def basic_project_reads():
    """A full lab without a runner may use the personal foreground readers."""
    from ..maintenance.runtime import foreground_allowed
    from .server_discovery import site
    from .site_policy import isolated
    return configured() and foreground_allowed() and site().mode == "lab" and not isolated()


def _interactive_origin():
    from ..runtime.async_resume import active_origin
    from .site_identity import job_owner, principal
    from .state import ServerState

    origin = active_origin.get()
    if not origin or not basic_project_reads() or job_owner.get() or principal.get() is None:
        return None
    sid = origin.get("session_id")
    if (sid and origin.get("request_id") and origin.get("message_id")
            and ServerState.active_chat_request_ids.get(sid) == origin["request_id"]
            and ServerState.get_turn_task(sid) is not None and not ServerState.session_cancelled(sid)):
        return origin
    return None


def foreground_readers(builtins):
    """Never inherit a plugin shadow, a file tool or a background executor."""
    if not _interactive_origin():
        return {}
    from ..skill.tool import SkillTool
    from ..tools.builtin.evidence_search import EvidenceSearchTool
    from ..tools.builtin.knowledge_search import KnowledgeSearchTool
    from ..tools.builtin.memory_read import MemoryReadTool
    from ..tools.builtin.ontology_query import OntologyQueryTool
    from ..tools.builtin.session_activity import SessionListTool, SessionStatusTool
    readers = (SkillTool, EvidenceSearchTool, KnowledgeSearchTool, MemoryReadTool, OntologyQueryTool,
               SessionListTool, SessionStatusTool)
    return {name: tool for name, tool in builtins.items() if type(tool) in readers and name == tool.id}


def _snapshot_root(session, sid, workdir):
    """Verify the member, project generation and the exact registered main snapshot."""
    from pathlib import Path

    from ..maintenance.runtime import background_allowed
    from ..runtime.sandbox.execution_scope import validate_execution
    from ..session.manager import SessionManager

    try:
        if (not configured() or not background_allowed() or not sid or not session
                or session.id != sid or SessionManager.is_archived_session(session) or not private(session)):
            raise ValueError
        root, snapshot = Path(session.workdir), Path(workdir or "")
        if not (snapshot != root and snapshot.is_relative_to(root) and snapshot.is_dir()
                and snapshot.resolve() == snapshot):
            raise ValueError
        validate_execution(root, snapshot, {"session_id": sid, "execution_id": sid})
        return str(root)
    except (ValueError, OSError, TypeError, LookupError, AttributeError):
        raise ValueError("当前会话无法读取项目资料，请重新打开会话。") from None


def personal_memory_root(agent):
    """Optional prompt enrichment. No implicit host fallback or worker/team memory."""
    session = getattr(agent, "_existing_session", None)
    try:
        if session and agent.workdir == session.workdir and agent.session_id == session.id:
            # A basic chat runs directly at its own signed project, without an executor.
            from ..session.manager import SessionManager
            if private(session) and not SessionManager.is_archived_session(session):
                return session.workdir
        return _snapshot_root(session, agent.session_id, agent.workdir)
    except (ValueError, AttributeError):
        return None


async def personal_read_root(context, *, session=None):
    """For personal reads and pinned instructions only. Keep files and writes isolated."""
    from ..session.manager import SessionManager

    extra = context.extra or {}
    identity = {k: extra.get(k) for k in ("tenant_id", "user_id", "workspace_id")}
    if all(identity.values()) and context.session_id:
        if session is None:
            session = await SessionManager.get(context.session_id, **identity)
        if session and all(getattr(session, k) == v for k, v in identity.items()):
            origin = _interactive_origin()
            if (origin and session.id == context.session_id == origin["session_id"] and not session.parent_id
                    and extra.get("workdir") == session.workdir and private(session)
                    and not SessionManager.is_archived_session(session)):
                from .site_turns import receipt
                accepted = receipt(session, origin["request_id"])
                if accepted.get("user_message_id") == origin["message_id"]:
                    return session.workdir
            return _snapshot_root(session, context.session_id, extra.get("workdir"))
    raise ValueError("当前会话无法读取项目资料，请重新打开会话。")


def display_title(session):
    """Use a single title for the Web list, chat, archive and desktop tree."""
    title = (session.title or "").strip()
    # A local chat created before its first prompt (including a one-turn
    # station model) has the same bootstrap placeholder as a Web chat.
    # Only project that placeholder. Never rewrite the stored transcript.
    placeholder = title == "New Chat" and not (session.metadata or {}).get("user_named_session")
    if session.parent_id or (not placeholder and not configured()):
        return session.title
    if not title or placeholder:
        from ..session.manager import SessionManager
        title = next((m.content.strip().splitlines()[0][:52] for m in SessionManager.visible_messages(session)
                      if m.role == "user" and isinstance(m.content, str) and m.content.strip()), "")
    return "".join(" " if unicodedata.category(c).startswith("C") else c for c in title[:240]).strip() or "新会话"


def list_outcome(session, outcome=None):
    """Display a submission receipt without marking the result as verified."""
    from ..runtime.task_runtime import TaskRuntimeStore
    from ..types import ToolState

    metadata = session.metadata or {}
    if outcome is None:
        outcome, _ = TaskRuntimeStore._session_outcome_context(metadata)
    if not configured():
        return outcome
    turn = metadata.get("last_turn")
    if isinstance(turn, dict) and turn.get("user_message_id"):
        for event in reversed(metadata.get("async_completion_events") or []):
            if (isinstance(event, dict) and event.get("origin_turn_id") == turn["user_message_id"]
                    and re.fullmatch(r"exec-[0-9a-f]{32}", str(event.get("identifier") or ""))
                    and event.get("status") in {"completed", "failed", "cancelled"}):
                return event["status"]
    if outcome != "blocked":
        return outcome
    extra = turn.get("extra") if isinstance(turn, dict) else None
    validation = extra.get("outcome_validation") if isinstance(extra, dict) else None
    if (not isinstance(validation, dict) or validation.get("validator") != "terminal_fallback"
            or validation.get("needs_user_confirmation")
            or validation.get("findings") or validation.get("advisory") or validation.get("confirmation_state")
            or not turn.get("user_message_id") or not turn.get("assistant_message_id")):
        return outcome
    for message in reversed(session.messages):
        if (message.id != turn["assistant_message_id"] or message.role != "assistant"
                or message.parent_id != turn["user_message_id"]):
            continue
        for call in (message.tool_calls or [])[-1:]:
            info = call.metadata or {}
            if (call.tool_name == "mcp_job-protocol-mcp_submit_job" and not call.error
                    and call.state == ToolState.COMPLETED and info.get("accepted_async") is True
                    and re.fullmatch(r"exec-[0-9a-f]{32}", str(info.get("execution_id", "")))):
                return "submitted"
        break
    return outcome


def projection(session, *runtime):
    """Only for the detail endpoint. Do not pass the result back to SessionManager."""
    if not bound(session):
        return None
    seen = set()
    messages = []
    for m in [*session.display_messages, *session.messages, *runtime]:
        if (getattr(m, "role", "") == "user" and m.id and m.id not in seen and not any((
                m.metadata, m.summary, m.presentation, m.process_notes, m.input_images, m.content_blocks,
                m.research_grounding, m.tool_calls, m.verification))):
            seen.add(m.id)
            messages.append(dict(id=m.id, role="user", content=m.content, created_at=m.created_at))
    return dict(session_id=session.id, title="部分历史内容不可用", workspace_id=session.workspace_id,
                workdir_name=session.workspace_id, tenant_id=session.tenant_id, user_id=session.user_id,
                agent_name="build", status="unavailable", metadata={"restricted_history": True},
                messages=messages)


def archive_allowed(payload, sid, owner):
    if not configured():
        return True
    if not payload or not owner or restricted(payload):
        return False
    fields = payload.get("session") if "revision" in payload else payload.get("owner")
    if not isinstance(fields, dict) or not all(fields.get(k) and fields.get(k) == owner.get(k)
            for k in ("tenant_id", "user_id", "workspace_id")):
        return False
    return fields.get("id", payload.get("session_id")) == sid
