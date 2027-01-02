"""Role, team and execution-mode prompt sections."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any

from ...prompt.sections import (
    BuiltinPromptSectionRegistry,
    build_active_agent_context_candidate_input,
    build_direct_execution_mode_candidate_input,
)

if TYPE_CHECKING:
    from ..prompt_builder import AgentPromptBuilder


async def ensure_plugin_team_catalog_loaded(builder: AgentPromptBuilder) -> None:
    from ...plugins.manager import PluginManager

    candidates = [
        str(os.environ.get("TCODE_WORKDIR", "") or "").strip(),
        os.getcwd(),
        str(getattr(builder.agent, "workdir", "") or "").strip(),
    ]
    seen: set[str] = set()
    for candidate in candidates:
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        try:
            await PluginManager.get_global(candidate)
        except Exception:
            continue


async def build_manager_team_snapshot_section(builder: AgentPromptBuilder) -> str:
    agent_info = getattr(builder.agent, "agent_info", None)
    mode_obj = getattr(agent_info, "mode", "")
    mode_value = str(getattr(mode_obj, "value", mode_obj) or "").strip().lower()
    if mode_value != "manager":
        return ""

    try:
        await builder._ensure_plugin_team_catalog_loaded()

        from ...agent.agents import BuiltinAgents
        from ...team.catalog import TeamCatalog

        all_entries = TeamCatalog.list(available_only=False)
        if not all_entries:
            return ""

        lines = [
            "当前已注册团队快照（运行时动态）：",
            "- 你可以用 list_teams 查看完整目录，用 list_workers 查看当前会话/委派子会话的 Worker 运行状态。",
        ]
        for entry in all_entries:
            available = BuiltinAgents.get(entry.runtime_agent) is not None
            status = "available" if available else "unavailable"
            reason = str(entry.delegation_reason or "").strip()
            line = f"- {entry.display_name} | key={entry.key} | runtime={entry.runtime_agent} | status={status}"
            if reason:
                line = line + f" | reason={reason}"
            lines.append(line)

            expected_members: list[str] = []
            for worker in entry.workers:
                if worker.enabled and worker.visible:
                    expected_members.append(f"{worker.name}({worker.role})" if worker.role else worker.name)

            if expected_members:
                preview = ", ".join(expected_members[:8])
                if len(expected_members) > 8:
                    preview = preview + f", ...(+{len(expected_members) - 8})"
                lines.append(f"  预置成员模板: {preview}")

        return "\n".join(lines)
    except Exception:
        return ""


def build_active_agent_context_section(builder: AgentPromptBuilder) -> str:
    """按既有运行时语义生成 Active Agent Context Legacy 正文。

    返回:
        Agent 名称存在且动态 Agent/Team 来源读取成功时返回原有英文
        正文；名称缺失或来源异常时返回空字符串。

    本函数继续独立读取 BuiltinAgents 与 TeamCatalog，不与第四 Section
    候选输入构建器或候选 renderer 共享动态结果，确保 Shadow 能发现
    任一单侧来源、过滤或格式漂移。
    """

    agent_info = getattr(builder.agent, "agent_info", None)
    agent_name = str(getattr(agent_info, "name", "") or "").strip()
    if not agent_name:
        return ""

    try:
        from ...agent.agents import BuiltinAgents
        from ...team.catalog import TeamCatalog

        display_name = agent_name
        agent_options = getattr(agent_info, "options", {}) or {}
        if isinstance(agent_options, dict):
            display_name = str(agent_options.get("display_name") or display_name).strip()
        info = BuiltinAgents.get(agent_name)
        if info is not None:
            options = getattr(info, "options", {}) or {}
            display_name = str(options.get("display_name") or display_name or info.name).strip()

        lines = [
            f"Current active agent: `{agent_name}` ({display_name or agent_name}).",
            (
                "Agent/mode changes are UI state, not user tasks. Do not treat "
                "a mode change itself as a request to initialize, inspect memory, "
                "scan files, or check processes."
            ),
            ("Answer subsequent user messages from this active agent identity, not from a previous mode."),
        ]

        entry = TeamCatalog.get_by_agent_name(agent_name, available_only=False)
        if entry is not None:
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
                    qualifiers.append("resident")
                members.append(f"{name}({', '.join(qualifiers)})" if qualifiers else name)

            if not members:
                members = [
                    str(name or "").strip()
                    for name in getattr(entry, "worker_names", ()) or ()
                    if str(name or "").strip()
                ]

            lines.append(
                "Active team: "
                f"key={entry.key}, display_name={entry.display_name}, "
                f"runtime_agent={entry.runtime_agent}."
            )
            if members:
                preview = ", ".join(members[:12])
                if len(members) > 12:
                    preview += f", ...(+{len(members) - 12})"
                lines.append(f"Visible configured members: {len(members)}; {preview}.")
                lines.append("If the user asks about my members/team members, answer for this active team.")

        return "\n".join(lines)
    except Exception:
        return ""


def legacy_active_agent_context_activation(
    builder: AgentPromptBuilder,
    legacy_content: str,
) -> Any:
    """根据旧函数真实结果独立计算第四 Section activation。

    参数:
        legacy_content: 旧函数完成动态来源读取后返回的正文。

    返回:
        区分 active、无 Agent 名和来源异常的无载荷不可变结果。
    """

    from ...prompt.sections import (
        ACTIVE_AGENT_CONTEXT_ACTIVATION_POLICY_ID,
        ActiveAgentContextActivation,
        ActiveAgentContextActivationState,
    )

    agent_info = getattr(builder.agent, "agent_info", None)
    agent_name_present = bool(str(getattr(agent_info, "name", "") or "").strip())
    if not agent_name_present:
        state = ActiveAgentContextActivationState.INACTIVE_NO_AGENT_NAME
    elif legacy_content:
        state = ActiveAgentContextActivationState.ACTIVE
    else:
        state = ActiveAgentContextActivationState.INACTIVE_SOURCE_ERROR
    return ActiveAgentContextActivation(
        policy_id=ACTIVE_AGENT_CONTEXT_ACTIVATION_POLICY_ID,
        state=state,
        active=state is ActiveAgentContextActivationState.ACTIVE,
        agent_name_present=agent_name_present,
        source_ready=state is ActiveAgentContextActivationState.ACTIVE,
    )


def assemble_active_agent_context_section(builder: AgentPromptBuilder, prefix_before: str) -> str:
    """通过唯一动态输入和 Provider 组装活动 Agent 上下文。

    参数:
        prefix_before: Public Action Commentary 组装后的完整 system 前缀。

    返回:
        Agent 来源不可用时保持原前缀，否则追加动态 Section。
    """

    try:
        candidate_input = build_active_agent_context_candidate_input(builder.agent)
        if not candidate_input.activation.active:
            return prefix_before
        section = BuiltinPromptSectionRegistry.provide_active_agent_context(candidate_input)
        return prefix_before + "\n\n# Active Agent Context\n\n" + section.content
    except Exception:
        return prefix_before


def build_direct_execution_mode_section(builder: AgentPromptBuilder) -> str:
    """按既有语义独立生成 Direct Execution Mode Legacy 正文。

    返回:
        直执行模式关闭时返回空字符串；开启时返回包含可选 scope 的原有
        中文正文，且不改变 Agent 状态、权限或工具行为。

    本函数与第五 Candidate Provider 有意分别维护正文和 scope 渲染，
    使任一单侧漂移都能被 Shadow 发现。
    """

    if not bool(getattr(builder.agent, "_direct_execution_mode", False)):
        return ""
    scope = str(getattr(builder.agent, "_direct_execution_scope", "") or "").strip()
    scope_text = f"（scope: {scope}）" if scope else ""
    return (
        f"你当前处于直执行模式{scope_text}。\n"
        "- 你是执行者，不是规划者；优先选择最短、最确定的执行路径。\n"
        "- 如果用户或 manager 已经提供了明确路径、明确脚本或明确资源，不要再为了“探索”去额外试探。\n"
        "- 对本地文件，优先直接使用绝对路径 + `bash` / `read` / `skill`，不要把本地路径改造成 `file://` 再交给 `webfetch`。\n"
        "- 只有当当前输入确实缺少关键信息时，才做少量辅助探查；不要把一次执行型任务变成长时间的工具试探。\n"
        "- 完成后直接返回结果、产物路径、关键证据和下一步建议，不要停留在过程性话术。"
    )


def legacy_direct_execution_mode_activation(builder: AgentPromptBuilder) -> Any:
    """从旧路径运行时字段独立计算第五 Section activation。

    返回:
        不含 scope 正文、只含状态与 scope 元数据的不可变 activation。
    """

    from ...prompt.sections import (
        DIRECT_EXECUTION_MODE_ACTIVATION_POLICY_ID,
        DirectExecutionModeActivation,
        DirectExecutionModeActivationState,
    )

    active = bool(getattr(builder.agent, "_direct_execution_mode", False))
    scope = str(getattr(builder.agent, "_direct_execution_scope", "") or "").strip()
    return DirectExecutionModeActivation(
        policy_id=DIRECT_EXECUTION_MODE_ACTIVATION_POLICY_ID,
        state=(
            DirectExecutionModeActivationState.ACTIVE
            if active
            else DirectExecutionModeActivationState.INACTIVE_MODE_OFF
        ),
        active=active,
        scope_present=bool(scope),
        scope_utf8_bytes=len(scope.encode("utf-8")),
    )


def assemble_direct_execution_mode_section(builder: AgentPromptBuilder, prefix_before: str) -> str:
    """通过唯一 activation 与 Provider 组装直执行模式说明。

    参数:
        prefix_before: Session Resources 组装后的完整 system 前缀。

    返回:
        模式关闭时保持原前缀，否则追加动态 Section。
    """

    candidate_input = build_direct_execution_mode_candidate_input(builder.agent)
    if not candidate_input.activation.active:
        return prefix_before
    section = BuiltinPromptSectionRegistry.provide_direct_execution_mode(candidate_input)
    return prefix_before + "\n\n# Direct Execution Mode\n\n" + section.content
