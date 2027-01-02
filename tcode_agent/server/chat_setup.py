"""Model selection and agent-mode transition preparation.
"""

import os
from datetime import datetime
from typing import Any, Optional

from fastapi import HTTPException

from ..agent.agents import BuiltinAgents
from ..config.manager import ConfigManager
from ..config.options import TEMPLATE_MODEL_REFS, TEMPLATE_MODEL_SETUP_HINT
from ..mcp.manager_auto import MCPManager
from ..session.manager import SessionManager
from ..skill.manager import SkillManager
from ..team.catalog import TeamCatalog
from .config_files import (
    _edit_tcode_config,
    _load_tcode_config,
)
from .state import ServerState


def _persist_model_selection_for_workdir(
    model_ref: str,
    *,
    workdir: str,
    prefer_local: bool,
) -> str:
    normalized = str(model_ref or "").strip()
    parsed = ConfigManager.parse_model_ref(normalized)
    if not parsed:
        raise HTTPException(400, "Invalid model format, expected provider/model")

    provider_id, model_id = parsed
    from ..providers import subscriptions
    if subscriptions.active() or provider_id in subscriptions.PROVIDERS:
        if not subscriptions.active() or normalized != subscriptions.current_profile().ref:
            raise HTTPException(409, "请在本机订阅与模型设置中选择已授权的模型。")
        # Subscription choices are never persisted to the user's project defaults.
        return normalized
    if f"{provider_id}/{model_id}" in TEMPLATE_MODEL_REFS:
        raise HTTPException(400, TEMPLATE_MODEL_SETUP_HINT)
    target_workdir = str(workdir or ServerState.get_workdir()).strip() or ServerState.get_workdir()
    config = _load_tcode_config(target_workdir)
    providers = config.get("provider", {})
    if not isinstance(providers, dict):
        raise HTTPException(400, "No providers configured")

    provider_cfg = providers.get(provider_id)
    if not isinstance(provider_cfg, dict):
        raise HTTPException(404, f"Provider not found: {provider_id}")

    model_map = provider_cfg.get("models", {})
    if not isinstance(model_map, dict) or model_id not in model_map:
        raise HTTPException(404, f"Model not found: {normalized}")

    if prefer_local:
        with _edit_tcode_config(target_workdir, prefer_local=True) as local_config:
            local_config["model"] = normalized
    else:
        # The legacy selector edits the same file that owns the active default.
        from ..web_model_settings import PREFIX, read_settings, update_settings
        try:
            web_settings = {} if os.environ.get("TCODE_DESKTOP_MANAGED") == "1" else read_settings()
        except (OSError, ValueError):
            web_settings = {}
        if web_settings and (provider_id.startswith(PREFIX) or web_settings.get("model")):
            update_settings(lambda settings: settings.update(model=normalized))
        else:
            with _edit_tcode_config(target_workdir, prefer_local=False) as raw:
                raw["model"] = normalized

    ConfigManager.reload(target_workdir)
    return normalized


def _mode_switch_display_name(agent_name: str) -> str:
    normalized = str(agent_name or "").strip()
    if not normalized:
        return ""
    if normalized == "manager":
        return "团队编排"
    entry = TeamCatalog.get_by_agent_name(normalized, available_only=False)
    if entry is not None:
        return entry.display_name or entry.visible_agent_name or entry.runtime_agent
    agent_info = BuiltinAgents.get(normalized)
    if agent_info is not None:
        options = getattr(agent_info, "options", {}) or {}
        return str(options.get("display_name") or agent_info.name).strip()
    return normalized


def _team_member_switch_summary(agent_name: str) -> str:
    entry = TeamCatalog.get_by_agent_name(agent_name, available_only=False)
    if entry is None:
        return ""

    members: list[str] = []
    for worker in getattr(entry, "workers", ()) or ():
        if not bool(getattr(worker, "enabled", True)):
            continue
        if not bool(getattr(worker, "visible", True)):
            continue
        name = str(getattr(worker, "name", "") or "").strip()
        if not name:
            continue
        role = str(getattr(worker, "role", "") or "").strip()
        if role.lower() == name.lower():
            role = ""
        qualifiers: list[str] = []
        if role:
            qualifiers.append(role)
        if bool(getattr(worker, "resident", False)):
            qualifiers.append("常驻")
        members.append(f"{name}({', '.join(qualifiers)})" if qualifiers else name)

    if not members:
        for name in getattr(entry, "worker_names", ()) or ():
            value = str(name or "").strip()
            if value:
                members.append(value)

    if not members:
        return f"当前团队 key={entry.key}，未配置可见固定成员。"

    preview = ", ".join(members[:12])
    if len(members) > 12:
        preview += f", ...(+{len(members) - 12})"
    return f"当前团队 key={entry.key}，可见固定成员 {len(members)} 个: {preview}。"


def _is_mode_switch_message(message: Any) -> bool:
    return (
        str(getattr(message, "role", "") or "") == "system"
        and str(getattr(message, "content", "") or "").lstrip().startswith("[MODE SWITCH]")
    )


def _without_mode_switch_messages(messages: list[Any]) -> list[Any]:
    return [message for message in messages if not _is_mode_switch_message(message)]


async def _initialize_chat_turn_runtime(
    session: dict[str, Any],
    *,
    fallback_workdir: str,
) -> str:
    workdir = str(session.get("workdir", "") or fallback_workdir).strip()
    print(f"[WS] Initializing MCP for workdir: {workdir}")
    await MCPManager.initialize(workdir)
    print(f"[WS] MCP initialization complete for workdir: {workdir}")
    await SkillManager.load(workdir=workdir)
    print(f"[WS] Skill loading complete for workdir: {workdir}")
    return workdir


async def _record_agent_mode_switch(
    session_id: str,
    *,
    from_agent: str,
    to_agent: str,
    force: bool = False,
    owner_kwargs: Optional[dict[str, str]] = None,
) -> Optional[dict[str, Any]]:
    previous = str(from_agent or "").strip()
    current = str(to_agent or "").strip()
    if not session_id or not current or (previous == current and not force):
        return None

    runtime = ServerState.sessions.get(session_id)
    runtime_messages = list((runtime or {}).get("messages", []) or [])
    owner = dict(owner_kwargs or {})
    persisted = await SessionManager.get(session_id, **owner)
    persisted_messages = list(getattr(persisted, "messages", []) or [])
    base_messages = _without_mode_switch_messages(persisted_messages or runtime_messages)
    switch_metadata = {
        "from": previous,
        "to": current,
        "at": datetime.now().timestamp(),
        "message_count": len(base_messages),
        "display_name": _mode_switch_display_name(current),
        "team_summary": _team_member_switch_summary(current),
    }

    if persisted is not None:
        def switch(session):
            session.agent_name = current
            session.metadata["plan_mode"] = current == "plan"
            session.metadata.pop("plan_mode_source", None)
            if TeamCatalog.uses_forced_scheduler(current):
                session.metadata["scheduler_mode"] = "supervisor"
            session.metadata["last_mode_switch"] = dict(switch_metadata)
            session.messages = _without_mode_switch_messages(session.messages or base_messages)
            return list(session.messages)

        base_messages = await SessionManager.mutate(session_id, switch, **owner)
        if base_messages is None:
            raise HTTPException(404, "Session not found")
        if previous != current and TeamCatalog.is_team_mode_agent(previous):
            from ._shared import _cleanup_fixed_team_state
            await _cleanup_fixed_team_state(session_id, owner_kwargs=owner)

    if runtime is not None:
        runtime["agent_name"] = current
        if TeamCatalog.uses_forced_scheduler(current):
            runtime["scheduler_mode"] = "supervisor"
        runtime["messages"] = list(base_messages)

    return switch_metadata
