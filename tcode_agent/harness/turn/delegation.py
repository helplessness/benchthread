"""Plan one bounded, read-only contribution to an ordinary build turn."""

from __future__ import annotations

import re

from ...message_context import applied_turn_guidance, forbids_commands, is_real_user_message
from ...runtime.async_resume import active_resume
from ...task.outcome_planner import OutcomeContractPlanner, _requests_high_risk_action, work_signals
from ...tools.builtin.goal_checkpoint import goal_checkpoint_active
from .state import Iteration, TurnState

# A request about orchestration or tools already describes its own routing.
# Leave it to the existing explicit task path, including continuation and approvals.
_EXPLICIT = re.compile(
    r"委派|子任务|子代理|子助手|子智能体|蜂群|组队|分工|多人协作|团队协作|独自|独立完成|你自己|单独完成|"
    r"单人(?:处理|完成)|不要协作|无需协作|工作流|浏览器|联网|全网|网页|https?://|"
    r"操作电脑|操作桌面|鼠标|键盘|点击|截图|录屏|当前屏幕|computer_|(?:打开|切换到)(?:应用|窗口|软件)|"
    r"(?:只|仅|禁止|不要|不许|不得|别|不允许|不用|不能)(?:能|允许)?\s*(?:使用|用|调用|运行)?\s*(?:任何)?(?:工具|命令|读取|read|glob|grep|task)|"
    r"\b(?:input_contract|sub[-_ ]?agents?|delegat\w*|(?:use|spawn|ask|launch|create) (?:\w+ )?agents?|swarm|task_id|subagent_type|allowed_tools|mcp|workflow|"
    r"browser|on your own|by yourself|work alone|no tools|only use|do not use|don't use)\b", re.I,
)
_OPT_OUT = re.compile(
    r"(?:不要|不用|无需|禁止|不必|不能|别|不许|不得|不允许|不需要)(?:再|去|使用|用|调用|启用|创建|安排|启动|借助|交给|通过|任何|其他|其它|\s)*"
    r"(?:工具|委派|代理|助手|子任务|子代理|子助手|子智能体|蜂群|组队|分工|协作|其他人|团队|task|agents?)|"
    r"(?:你自己|独自|独立|单人|单独)(?:来|直接)?(?:处理|完成|回答|分析|做)|"
    r"\b(?:(?:no|without|never|do not|don't)\s+(?:(?:use|using|call|calling|any|other)\s+)*"
    r"(?:delegat\w*|(?:sub[-_ ]?)?agents?|tools?|teams?|swarm|task)|on your own|by yourself|work alone)\b", re.I,
)
_READ_ONLY = re.compile(
    r"只读(?:审查|检查|分析|评审|核对|核查)|只在聊天(?:里|中)|(?:无需|不必|不要|不能|别|禁止|不允许|不得)(?:再)?(?:改动?|修改|编辑)(?:任何|原)?(?:文件|代码|项目)|"
    r"\b(?:read[- ]only (?:audit|review|inspection)|do not (?:change|edit|modify) (?:any )?(?:files|code))\b", re.I,
)
_ACTION_OR_PRIVATE_DATA = re.compile(
    r"上传|对外|写入|保存|新建|创建|执行|运行(?:脚本|命令|程序)|提交|合并|推送|"
    r"密钥|密码|令牌|凭据|隐私|个人信息|敏感|机密|"
    r"\b(?:upload|write|save|create|execute|commit|merge|push|secrets?|tokens?|credentials?|sensitive|private|passwords?)\b", re.I,
)
_READ_TOOLS = ("read", "glob", "grep", "inspect_file")
_DELEGATION_REQUEST = re.compile(
    r"(?:调用|使用|用|通过)\s*(?:一次\s*)?\btask\b|委派|组建团队|请(?:让|安排).{0,16}(?:分工|并行)|\bsubagent_type\b", re.I,
)
_DESCRIPTIONS = {
    "supervisor": "请一名助手独立核对关键证据，由我复核并汇总",
    "chain": "先整理证据，再接力复核结论",
    "swarm": "安排两名成员分工核查",
    "auto_swarm_builder": "根据需求设计两名成员的分工",
}


def work_scope(text: str, contract, mode: str) -> str:
    """Use the existing intent plan when available, with a conservative offline fallback."""
    if (not text or mode not in _DESCRIPTIONS or _EXPLICIT.search(text)
            or _OPT_OUT.search(text) or forbids_commands(text) or _requests_high_risk_action(text)
            or contract.risk_level == "critical"):
        return ""
    brief, facets, workspace, sequential = work_signals(text)
    if OutcomeContractPlanner._clearly_simple_chat(brief):
        return ""
    planning = contract.metadata.get("planning") or {}
    split = planning.get("work_split")
    workspace = workspace and contract.source_policy.get("scope") != "supplied_only"
    if contract.risk_level == "high":
        # A planner can flag the consequence of a decision even though it
        # requested a split of a purely advisory review. Keep the V3 contract
        # intact and delegate only the read-only investigation, never the action.
        if not (workspace and planning.get("source") == "planner_agent"
                and planning.get("host_risk_floor") == "low" and split in ("parallel", "sequential")
                and _READ_ONLY.search(text) and not _ACTION_OR_PRIVATE_DATA.search(text)
                and all(d.kind == "message" for d in contract.deliverables)
                and not any(c.expected_artifacts for c in contract.success_criteria)):
            return ""
    dependent = sequential or facets >= 3
    # The plan can recognise independent deliverables outside the vocabulary
    # of the offline fallback. A single semantic goal plus a tool receipt is
    # still a single goal.
    planned = (split in ("parallel", "sequential") and planning.get("level") == "V2"
               and len({item.description for item in contract.success_criteria
                        if "semantic" in item.verifier_refs and "tool_success" not in item.verifier_refs}) >= 2
               and (facets or workspace or sequential or re.search(r"[,，;；。\n]\s*\S", brief)))
    if not (planned or facets >= 3 or (facets >= 2 and (workspace or dependent))):
        return ""
    if mode == "chain" and not (dependent or split == "sequential"):
        return ""
    return "workspace" if workspace else "supplied"


def prepare(turn: TurnState, step: Iteration) -> None:
    engine, agent = turn.engine, turn.engine.agent
    session = getattr(agent, "_existing_session", None)
    native_build = getattr(agent.agent_info, "name", "") == "build" and getattr(agent.agent_info, "native", False)
    if not native_build:
        return
    # An explicit read-only team may operate without a shell. The tool
    # policy propagates the command ban to every child. Do not implicitly
    # delegate a restricted request or override an actual delegation ban.
    if not step.browser_route and (_OPT_OUT.search(turn.user_message)
            or (forbids_commands(turn.user_message) and not _DELEGATION_REQUEST.search(turn.user_message))
            or (OutcomeContractPlanner._clearly_simple_chat(turn.user_message)
                and not _EXPLICIT.search(turn.user_message))):
        step.direct_only = True
        step.tools = [tool for tool in step.tools if tool.name != "task"]
        return
    if (turn.iteration != 1 or turn.tool_count or turn.max_tools < 1 or turn.max_iterations < 2
            or turn.goal_id or turn.goal_preparation or turn.preparing_local or turn.terminal_summary
            or turn.text_repair or turn.repair.attempts or turn.progress.synthesis or step.recovering
            or step.browser_route or step.followup_action or step.lookup_active or step.desktop_fast
            or turn.sources.lookup or turn.sources.desktop_read or turn.sources.followup
            or active_resume.get() or goal_checkpoint_active.get()
            or getattr(engine, "_browser_shortcut", None) or getattr(engine, "_gui_plan", None)
            or getattr(agent, "_plan_mode", False)
            or getattr(session, "parent_id", None) or getattr(agent, "_subtask_continuation", None)
            or getattr(agent, "_active_async_completion_receipt", None) or getattr(agent, "_output_format", None)
            or any((getattr(agent, "_active_tool_trace_context", {}) or {}).get(k)
                   for k in ("workflow_run_id", "subagent_session_id", "parent_session_id"))
            or getattr(getattr(agent, "_active_outcome_plan", None), "source", "") == "explicit"
            or not is_real_user_message(turn.user) or turn.user.content_blocks or turn.user.input_images
            or applied_turn_guidance(agent.messages[turn.start:], turn.turn_id)):
        return
    mode = getattr(agent, "_scheduler_mode", "supervisor")
    scope = work_scope(turn.user_message, turn.contract, mode)
    if not scope or getattr(agent, "_selected_workflow_key", lambda: "")():
        return
    # Router schema budgeting may have deferred task (especially supervisor).
    # Reuse only locally admitted built-ins, never a same-named plugin or MCP tool.
    candidates = getattr(agent, "_discoverable_tool_definitions", list)()
    admitted = {tool.name: tool for tool in [*candidates, *step.tools]}
    denied = (getattr(session, "metadata", None) or {}).get("request_denied_tools") or []

    def available(name):
        return name not in denied and getattr(admitted.get(name), "provider_id", "") == "tcode.builtin"

    if not available("task") or agent._resolve_permission_action("task") == "deny":
        return
    tools = []
    if scope == "workspace":
        tools = [name for name in _READ_TOOLS if available(name) and agent._resolve_permission_action(name) == "allow"]
        if "read" not in tools:
            return
    if admitted["task"] not in step.tools:
        step.tools.append(admitted["task"])
    primary = "explore" if tools else "general"
    second = "general" if tools else "critic"
    first = "追溯原始材料，整理关键事实、计算依据或因果链，标注来源。"
    check = "独立检查约束、边界与反例，核实可行方案和验证方法，说明未证实的部分。"
    if mode == "supervisor":
        roles = primary if tools else "critic"
        assignments = first if tools else check
    else:
        roles = f"{primary},{second}"
        if mode == "chain":
            check = "参考上一步的证据，补漏纠错。" + check
        assignments = f"{primary}: {first}\n{second}: {check}"
        if mode == "auto_swarm_builder":
            assignments = "两名成员按专业分工分别核查原始证据和结论的约束，包括可能遗漏的反例。"
    source = ("按需读取原始文件，未知路径先定位。给出可追溯的原始记录或文件位置。"
              if tools else "只依据下文材料推理，不调用任何工具。")
    source += "如用户要求可追溯，保留各项原始标识与结论的对应关系。区分当前可复现的事实与假设。"
    step.team_request = {
        "description": _DESCRIPTIONS[mode], "subagent_type": roles, "wait": True,
        "allowed_tools": tools,
        "deliverable": "只提交本分工的简明发现、原始依据和不确定项，交由主助手整合。优先保留证据，尽量在 800 字内说明。",
        "prompt": f"{assignments}\n{source}只做只读分析，不修改环境，不执行外部操作。\n\n用户原始需求\n{turn.user_message}",
    }
