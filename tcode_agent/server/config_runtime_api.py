"""Owner 约束的 Effective Config 查询与显式 Reload API。"""

from __future__ import annotations

import asyncio
import os
import sqlite3
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from ..config.effective import (
    EffectiveConfigResolver,
    effective_config_contract_document,
)
from ..config.task_snapshot import TaskConfigSnapshotStore
from ..runtime.command_policy import replay_command_policy
from ..session.manager import SessionManager
from .auth import require_current_user
from .config_files import _edit_tcode_config
from ..config.manager import ConfigManager


router = APIRouter(prefix="/api/config", tags=["effective-config"])


def _learning_enabled(workdir: str) -> bool:
    ConfigManager.reload(workdir)
    learning = ConfigManager.get_config_copy().get("learning", {})
    configured = bool(learning.get("enabled", True)) if isinstance(learning, dict) else True
    override = os.environ.get("TCODE_LEARNING_ENABLED")
    return configured if override is None else override.strip().lower() in {"1", "true", "yes", "on"}


async def _owned_workdir(
    request: Request,
    *,
    session_id: str,
    workspace_id: str,
) -> str:
    """只允许认证用户解析自己 Session 所绑定的工作目录。"""

    session = await _owned_session(request, session_id=session_id, workspace_id=workspace_id)
    workdir = str(session.workdir or "").strip()
    if not workdir:
        raise HTTPException(409, "会话尚未关联工作区目录")
    return workdir


async def _owned_session(
    request: Request,
    *,
    session_id: str,
    workspace_id: str,
) -> Any:
    user = require_current_user(request)
    session = await SessionManager.get(
        str(session_id or "").strip(),
        tenant_id=str(user.tenant_id or ""),
        user_id=str(user.user_id or ""),
        workspace_id=str(workspace_id or "").strip(),
    )
    if session is None:
        raise HTTPException(404, "session not found")
    return session


@router.get("/contract")
async def get_effective_config_contract() -> dict[str, Any]:
    """返回不包含配置值的 Effective Config v1 合同。"""

    return {"success": True, "contract": effective_config_contract_document()}


@router.get("/effective")
async def get_effective_config(
    request: Request,
    session_id: str = Query(min_length=1),
    workspace_id: str = Query(min_length=1),
) -> dict[str, Any]:
    """返回 Owner 可见工作区的脱敏配置、来源与 Reloadability。"""

    workdir = await _owned_workdir(
        request,
        session_id=session_id,
        workspace_id=workspace_id,
    )
    snapshot = EffectiveConfigResolver.resolve(workdir)
    return {"success": True, "config": snapshot.to_dict()}


@router.post("/reload")
async def reload_effective_config(
    request: Request,
    session_id: str = Query(min_length=1),
    workspace_id: str = Query(min_length=1),
) -> dict[str, Any]:
    """显式重载 Owner 可见工作区的 JSON 配置，并返回脱敏差异。"""

    workdir = await _owned_workdir(
        request,
        session_id=session_id,
        workspace_id=workspace_id,
    )
    return {"success": True, **EffectiveConfigResolver.reload(workdir)}


@router.get("/learning")
async def get_learning_setting(
    request: Request,
    session_id: str = Query(min_length=1),
    workspace_id: str = Query(min_length=1),
) -> dict[str, Any]:
    """返回用户可理解的本地学习总开关，不暴露底层调参。"""

    workdir = await _owned_workdir(request, session_id=session_id, workspace_id=workspace_id)
    return {
        "success": True,
        "enabled": _learning_enabled(workdir),
        "editable": os.environ.get("TCODE_LEARNING_ENABLED") is None,
    }


@router.put("/learning")
async def update_learning_setting(
    request: Request,
    payload: dict[str, Any],
    session_id: str = Query(min_length=1),
    workspace_id: str = Query(min_length=1),
) -> dict[str, Any]:
    """在工作区本地配置中保存学习总开关并热重载。"""

    if os.environ.get("TCODE_LEARNING_ENABLED") is not None:
        raise HTTPException(409, "本地经验学习由环境变量管理，无法在界面中修改")
    if not isinstance(payload.get("enabled"), bool):
        raise HTTPException(400, "enabled must be a boolean")

    workdir = await _owned_workdir(request, session_id=session_id, workspace_id=workspace_id)
    with _edit_tcode_config(workdir, prefer_local=True) as local_config:
        learning = local_config.get("learning", {})
        if not isinstance(learning, dict):
            raise HTTPException(409, "工作区学习配置格式无效，未覆盖原文件")
        local_config["learning"] = {**learning, "enabled": payload["enabled"]}
    return {"success": True, "enabled": _learning_enabled(workdir), "editable": True}


class RsiModeChange(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    mode: Literal["off", "auto", "observe"]
    revision: int = Field(ge=0)


def _require_rsi_user(request: Request):
    from ..agui.auth import APIKeyPrincipal

    user = require_current_user(request)
    if isinstance(getattr(request.state, "agui_api_key", None), APIKeyPrincipal):
        raise HTTPException(403, "请登录后访问 RSI")
    return user


async def _account_rsi(request: Request, change: RsiModeChange | None = None):
    from ..learning.library import Conflict, configure, tested_release
    from ..learning.policy import DESCRIPTIONS
    from .auth import rsi_preference

    user = _require_rsi_user(request)
    owner = (user.tenant_id, user.user_id)
    try:
        if change is None:
            value = await asyncio.to_thread(rsi_preference, *owner)
        else:
            value = await asyncio.to_thread(configure, *owner, change.mode, change.revision)
        if value["mode"] != "off":
            try:
                release, report = tested_release()
                if release != value["release"]:
                    raise Conflict("内置策略已更新，请重新启用")
                value.update(report=report, descriptions=DESCRIPTIONS)
            except Conflict as exc:
                value.update(paused=str(exc))
        return value
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    except (OSError, sqlite3.Error) as exc:
        raise HTTPException(503, "暂时无法访问 RSI 设置，请稍后重试") from exc


@router.get("/rsi")
async def get_rsi_setting(request: Request):
    return await _account_rsi(request)


@router.put("/rsi")
async def set_rsi_setting(request: Request, change: RsiModeChange):
    return await _account_rsi(request, change)


def _workspace_rsi(session):
    """Read a single account selection without modifying the workspace or building an index."""
    from ..learning.experience import summary
    from ..learning.library import Library
    from ..learning.manager import LearningManager
    from ..learning.runtime import shadow_report

    library = Library(session)
    preference = library.preference()
    config = LearningManager._config(session.workdir, live=True)
    enabled = config.enabled and config.adaptive_enabled
    result = {
        "revision": preference["revision"], "enabled": enabled, "learning_enabled": config.enabled,
        "adaptive_enabled": config.adaptive_enabled, "editable": os.environ.get("TCODE_LEARNING_ENABLED") is None,
        "effective_active": "",
    }
    if not enabled or not preference["revision"] or preference["mode"] == "off":
        return result
    state = library.effective(library.read(), preference)
    result["effective_active"] = state["active"]
    if preference["mode"] == "observe":
        result["shadow"] = shadow_report(session, state)
    else:
        result["reasoning"] = summary(state, library=library if config.skill_draft_enabled else None)
        result["measured"] = library.measured(state)
    return result


@router.get("/learning/improvements")
async def get_improvements(request: Request, session_id: str = Query(min_length=1),
                           workspace_id: str = Query(min_length=1)):
    from ..learning.library import Conflict

    _require_rsi_user(request)
    session = await _owned_session(request, session_id=session_id, workspace_id=workspace_id)
    if SessionManager.is_archived_session(session):
        raise HTTPException(404, "会话已归档")
    try:
        return await asyncio.to_thread(_workspace_rsi, session)
    except Conflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except (OSError, sqlite3.Error, TypeError, ValueError) as exc:
        raise HTTPException(503, "工作区策略记录暂时不可用") from exc


@router.get("/snapshot")
async def get_task_config_snapshot(
    request: Request,
    session_id: str = Query(min_length=1),
    workspace_id: str = Query(min_length=1),
) -> dict[str, Any]:
    """Return the immutable, redacted configuration bound to one owned task."""

    session = await _owned_session(
        request,
        session_id=session_id,
        workspace_id=workspace_id,
    )
    metadata = dict(getattr(session, "metadata", {}) or {})
    snapshot_id = str(metadata.get("config_snapshot_id") or "").strip()
    if not snapshot_id:
        raise HTTPException(404, "config snapshot not found")
    try:
        snapshot = TaskConfigSnapshotStore.get(
            snapshot_id,
            str(metadata.get("config_snapshot_workdir") or session.workdir or ""),
        )
    except (FileNotFoundError, ValueError):
        raise HTTPException(404, "config snapshot not found")
    return {"success": True, "snapshot": snapshot.to_dict()}


@router.post("/snapshot/replay")
async def replay_task_config_snapshot(
    request: Request,
    payload: dict[str, Any],
    session_id: str = Query(min_length=1),
    workspace_id: str = Query(min_length=1),
) -> dict[str, Any]:
    """Replay command decisions under the task snapshot; commands never execute."""

    session = await _owned_session(
        request,
        session_id=session_id,
        workspace_id=workspace_id,
    )
    metadata = dict(getattr(session, "metadata", {}) or {})
    snapshot_id = str(metadata.get("config_snapshot_id") or "").strip()
    if not snapshot_id:
        raise HTTPException(404, "config snapshot not found")
    cases = payload.get("cases", []) if isinstance(payload, dict) else []
    if not isinstance(cases, list):
        raise HTTPException(400, "cases must be a list")
    try:
        snapshot = TaskConfigSnapshotStore.get(
            snapshot_id,
            str(metadata.get("config_snapshot_workdir") or session.workdir or ""),
        )
    except (FileNotFoundError, ValueError):
        raise HTTPException(404, "config snapshot not found")
    return {
        "success": True,
        "snapshot_id": snapshot.snapshot_id,
        "executed": False,
        "results": replay_command_policy(snapshot, cases),
    }


__all__ = ["router"]
