"""A named site's P1-B transcript admits personal sources only.

Shared Wiki is a separate, read-only surface. A mixed transcript may still
show independent plain user input. It cannot seed a model turn or a restore.
Filtering is a projection and never rewrites the evidence or event journal.
"""
from __future__ import annotations

import json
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


def bound(session):
    """Orphaned rows and rows imported without a site workspace are unavailable."""
    if not session:
        return False
    try:
        owner = desktop_scope.scope(session.workdir)
        metadata = session.metadata or {}
        return (all(getattr(session, k) == owner[k] for k in ("tenant_id", "user_id", "workspace_id"))
                and metadata.get("workspace_generation") == owner["generation"]
                and metadata.get("private_site") == owner["instance"])
    except (ValueError, OSError, TypeError):
        return False


def mixed_messages(messages):
    from ..session.manager import SessionManager
    return any(restricted(m if isinstance(m, dict) else SessionManager._message_to_dict(m)) for m in messages)


def private(session):
    if not configured():
        return True
    return bool(bound(session) and not restricted(session.metadata)
                and not mixed_messages(session.messages) and not mixed_messages(session.display_messages))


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
            return _snapshot_root(session, context.session_id, extra.get("workdir"))
    raise ValueError("当前会话无法读取项目资料，请重新打开会话。")


def display_title(session):
    """Use a single title for the Web list, chat, archive and desktop tree."""
    title = (session.title or "").strip()
    if not configured() or session.parent_id:
        return session.title
    if not title or (title == "New Chat" and not (session.metadata or {}).get("user_named_session")):
        from ..session.manager import SessionManager
        title = next((m.content.strip().splitlines()[0][:52] for m in SessionManager.visible_messages(session)
                      if m.role == "user" and isinstance(m.content, str) and m.content.strip()), "")
    return "".join(" " if unicodedata.category(c).startswith("C") else c for c in title[:240]).strip() or "新会话"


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
