"""Session ownership checks shared by read-only draft previews."""
from fastapi import HTTPException

from ..session.manager import SessionManager
from .state import ServerState
from .workspace_scope import _session_owner_kwargs


async def excerpt_sessions(context, source_id: str, target_id: str = ""):
    if source_id == target_id:
        raise HTTPException(422, "请选择另一条会话")
    owner = _session_owner_kwargs(context, include_workspace=True)

    async def active(session_id):
        session = await SessionManager.get(session_id, **owner)
        if not session or session.parent_id or session.workspace_id != context.workspace_id:
            raise HTTPException(404, "来源或目标会话不可用")
        if SessionManager.is_archived_session(session) or (session.metadata or {}).get("archive_locked"):
            raise HTTPException(409, "来源或目标会话已归档")
        return session

    source = await active(source_id)
    target = await active(target_id) if target_id else None
    if target and ServerState.is_running(target_id):
        raise HTTPException(409, "目标会话正在运行，请稍后再试")
    return source, target
