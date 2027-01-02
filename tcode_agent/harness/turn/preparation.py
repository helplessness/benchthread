"""Initialize a turn, apply budget notices, then build one iteration's tool catalog."""

from __future__ import annotations

import os
import time

from ...runtime.async_resume import active_resume
from ...tools.builtin.goal_checkpoint import goal_checkpoint_active
from ...types import Message
from ..model.research_sections import active_finding_passage
from . import delegation, image_read, recovery, sources
from .policy import (
    _PREPARATION_TOOLS,
    _evidence_read_names,
    _workflow_stage_min_iterations,
)
from .state import Iteration, TurnState


async def initialize(turn: TurnState) -> None:
    """Read budgets and goal metadata after preload and any recovery guidance."""
    engine = turn.engine
    # Direct callers share the active budget. Ordered commits always use
    # their own turn, even if a later turn has already been initialized.
    engine._direct_tool_retries = (turn.turn_id, turn.retries)
    turn.max_iterations = engine.agent.agent_info.steps or 100
    workflow_min_iterations = _workflow_stage_min_iterations(engine.agent)
    if workflow_min_iterations:
        turn.max_iterations = max(turn.max_iterations, workflow_min_iterations)
    if turn.text_repair:
        turn.max_iterations = 1

    if not getattr(engine, "approved_context", False):
        await sources.initialize(turn)
    turn.max_tools = engine._max_tool_calls_per_turn()
    engine._computer_loop = None
    engine._browser_loop = None
    engine._browser_shortcut = None
    engine._gui_plan = None
    engine._browser_vision_cache = {}
    engine.agent._verified_browser_result = None
    engine.agent._blocked_browser_open = None
    if getattr(engine, "approved_context", False):
        # The user approved an exact context. Never synthesize a browser or
        # computer action from the wording of a message on this path.
        return
    direct_build = getattr(engine.agent.agent_info, "name", "") == "build" and not (
        turn.sources.desktop_read
        or getattr(engine.agent, "_phone_turn", None) is not None
        or active_resume.get()
        or goal_checkpoint_active.get()
        or turn.goal_id
        or turn.goal_preparation
        or turn.sources.followup
        or turn.sources.queued_read
    )
    if direct_build:
        from ..browser_shortcut import BrowserShortcut

        engine._browser_shortcut = BrowserShortcut.create(engine.agent, turn.user)
    turn.progress.browser_only = getattr(engine.agent.agent_info, "name", "") == "browser" and not (
        turn.sources.desktop_read
        or active_resume.get()
        or goal_checkpoint_active.get()
        or getattr(engine.agent, "_subtask_continuation", None)
        or (getattr(engine.agent, "_active_tool_trace_context", {}) or {}).get("workflow_run_id")
    )
    if turn.progress.browser_only:
        from ..browser_loop import BrowserExecutionLoop

        engine._browser_loop = BrowserExecutionLoop.explicit_open(engine.agent, turn.user)
    turn.progress.desktop_only = bool(
        getattr(engine.agent, "_computer_task_intent", None)
        and getattr(engine.agent.agent_info, "name", "") == "build"
        and not goal_checkpoint_active.get()
        and not active_resume.get()
        and not getattr(engine.agent, "_output_format", None)
        and not getattr(engine.agent, "_active_async_completion_receipt", None)
        and not getattr(engine.agent, "_subtask_continuation", None)
        and not (getattr(engine.agent, "_active_tool_trace_context", {}) or {}).get("workflow_run_id")
        and os.getenv("TCODE_COMPUTER_LOOP", "1") != "0"
    )
    if direct_build and not engine._browser_shortcut and not turn.text_repair:
        from ..gui_parallel import ParallelGui

        engine._gui_plan = ParallelGui.create(turn)
    turn.preparing_local = turn.goal_preparation


def budget_notices(turn: TurnState) -> None:
    engine = turn.engine
    if not turn.tool_notice_sent and turn.tool_count > 0 and turn.max_tools - turn.tool_count <= 5:
        budget_notice = Message(
            role="user",
            id=engine.agent._generate_id(),
            parent_id=turn.user.id,
            content=(
                f"[TOOL_BUDGET_BOUNDARY] 本回合剩余 {max(0, turn.max_tools - turn.tool_count)} 次工具调用，额度不会自动增加。"
                "停止无关目录探索和重复读取；已有成功写入不要重写，优先完成必要的最终读回并返回证据支持的交付结论。"
                "系统自动验收由现有运行时机制执行，无需为此搜索或启动额外 Workflow；用户明确指定的审查步骤仍须执行。"
                "未完成或未审查的部分如实标明，不能自行宣称通过；此提示不改变权限、审查标准或重试次数。"
            ),
            metadata={"internal": True, "purpose": "tool_budget_boundary"},
        )
        turn.append_hidden(budget_notice)
        turn.tool_notice_sent = True
    if turn.iteration == max(1, turn.max_iterations - 2):
        chat_delivery = engine._goal_has_chat_deliverable(turn.contract)
        delivery_notice = (
            "停止无关浏览和重复扫描，直接在聊天中交付已有证据支持的结论；不要仅为了保存聊天报告而调用命令或写文件。"
            if chat_delivery
            else "停止无关浏览和重复扫描，优先按用户要求用获准工具保存已有证据支持的交付物，然后汇报结果。"
        )
        budget_notice = Message(
            role="user",
            id=engine.agent._generate_id(),
            parent_id=turn.user.id,
            content=(
                f"[TURN_BUDGET_BOUNDARY] 本回合只剩 {turn.max_iterations - turn.iteration + 1} 次模型调用（含本次），不会自动延长。"
                + delivery_notice
                + "证据不足的部分明确写为未知或未完成，不得编造引句、来源或成功。此提示不扩大权限或增加预算。"
            ),
            metadata={"internal": True, "purpose": "turn_budget_boundary"},
        )
        turn.append_hidden(budget_notice)


async def _load_catalog(turn: TurnState, step: Iteration, guidance_messages: list[Message]) -> None:
    """Defer compaction only for an eligible browser or desktop fast step."""
    engine = turn.engine
    desktop_tools = None
    browser_tools = None
    gui_tools = None
    retire_browser = (
        guidance_messages
        or turn.terminal_summary
        or turn.text_repair
        or turn.repair.attempts
        or turn.progress.synthesis
        or turn.tool_notice_sent
        or turn.preparing_local
        or turn.iteration >= turn.max_iterations - 2
    )
    if engine._browser_shortcut and retire_browser:
        engine._browser_shortcut.disabled = True
    gui = getattr(engine, "_gui_plan", None)
    if gui and not gui.disabled and (guidance_messages or turn.terminal_summary or turn.text_repair or turn.repair.attempts
                or turn.progress.synthesis or turn.preparing_local or turn.sources.queued_read):
        await gui.close()
    if engine._browser_loop and retire_browser:
        await engine._browser_loop.close()
    if engine._browser_loop:
        engine._browser_loop.deferred_turn = None
        if (
            turn.progress.browser_only
            and engine._browser_loop.catalog
            and not (
                turn.repair.source_followup
                or turn.sources.followup
                or turn.recovery.names
                or turn.sources.lookup
                or turn.sources.queued_read
                or turn.sources.desktop_read
            )
            and os.getenv("TCODE_BROWSER_FAST_STEPS", "1") != "0"
            and engine._browser_loop.ready(engine._browser_loop.catalog)
        ):
            # Each tool still crosses the policy, guidance, cancellation
            # and persistence boundaries. Only the full prompt setup waits.
            browser_tools = list(engine._browser_loop.catalog)
            engine._browser_loop.deferred_turn = (turn.turn_id, turn.user.id)
    if engine._computer_loop and not engine._computer_loop.disabled:
        loop = engine._computer_loop
        if (
            turn.progress.desktop_only
            and not (
                turn.terminal_summary
                or turn.progress.synthesis
                or turn.text_repair
                or turn.preparing_local
                or turn.repair.source_followup
                or turn.repair.attempts
                or turn.sources.followup
                or turn.recovery.names
                or turn.sources.lookup
                or turn.sources.queued_read
                or turn.sources.desktop_read
            )
            and loop.ready(admitted := loop.admitted_tools())
        ):
            desktop_tools = admitted
            loop.deferred_catalog = True
        else:
            await loop.close()
    if gui and not gui.disabled:
        gui.deferred_catalog = False
        if (desktop_tools is None and browser_tools is None and not retire_browser
                and not turn.repair.source_followup and not turn.sources.followup
                and not turn.recovery.names and not turn.sources.lookup and not turn.sources.desktop_read):
            # A verified GUI wave only uses the local tools from its first
            # admission. No history compaction or remote catalog rebuild is
            # needed until a general model step. Still check policy per call.
            gui_tools = gui.step_tools()
            gui.deferred_catalog = gui_tools is not None
    if desktop_tools is None and browser_tools is None and gui_tools is None:
        previous_messages = engine.agent.messages
        await engine._compact_turn_context(
            turn_id=turn.turn_id,
            user_message_id=turn.user.id,
            iteration=turn.iteration,
        )
        if engine.agent.messages is not previous_messages:
            turn.refresh_start()
        if getattr(turn, "image_call_id", "") and turn.iteration == 2 and not guidance_messages:
            # Recheck the exact receipt after compaction. A plain final answer
            # has no tools, so there is no second discovery pass to wait for.
            image_read.prepare(turn, step)
            if step.image_answer:
                return
    show_tool_init_logs = os.getenv("TCODE_CLI_SHOW_TOOL_INIT_LOGS", "1").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
        "quiet",
    }
    if show_tool_init_logs:
        print(f"[Agent] Preparing tools: session={engine.agent.session_id}, iteration={turn.iteration}")
    tool_setup = time.monotonic()
    if turn.terminal_summary or turn.progress.synthesis or turn.text_repair:
        step.tools = []
    elif desktop_tools is not None:
        step.tools = desktop_tools
    elif browser_tools is not None:
        step.tools = browser_tools
    elif gui_tools is not None:
        step.tools = gui_tools
    else:
        step.tools = await engine._safe_get_tool_definitions()
    step.tool_setup_ms = round((time.monotonic() - tool_setup) * 1000)

    step.desktop_fast = desktop_tools is not None


async def prepare_tools(turn: TurnState, step: Iteration, guidance_messages: list[Message]) -> None:
    engine = turn.engine
    if active_finding_passage(engine.agent, turn.user):
        step.tools = []
        return
    if getattr(engine, "approved_context", False):
        step.tools = await engine.agent._get_tool_definitions()
        return
    await _load_catalog(turn, step, guidance_messages)
    if step.image_answer:
        return
    if turn.repair.source_followup:
        step.allowed_reads = (
            _evidence_read_names(step.tools, turn.contract.source_policy)
            if turn.tool_count < turn.max_tools
            else set()
        )
        step.tools = [tool for tool in step.tools if tool.name in step.allowed_reads]
    elif turn.repair.attempts > 0:
        step.tools = [
            tool for tool in step.tools if turn.repair.calls < 4 and turn.repair.paths.get(tool.name)
        ]
    if turn.preparing_local and not (
        turn.terminal_summary or turn.progress.synthesis or turn.repair.attempts
    ):
        # Routing may have hidden file tools for a compute request. Reuse only
        # already admitted local definitions, never activate tools session-wide.
        candidates = getattr(engine.agent, "_discoverable_tool_definitions", list)()
        step.tools = list({t.name: t for t in [*candidates, *step.tools]}.values())
    step.preparation_names = {
        t.name
        for t in step.tools
        if t.name in _PREPARATION_TOOLS and getattr(t, "provider_id", None) == "tcode.builtin"
    }
    if turn.preparing_local:
        step.tools = [
            t for t in step.tools if t.name in step.preparation_names and t.provider_id == "tcode.builtin"
        ]

    sources.route(turn, step)
    recovery.restrict_catalog(turn, step)
    sources.offer_lookup(turn, step)
    if goal_checkpoint_active.get() and not step.browser_route:
        # The host may still issue a tightly scoped public browser read using
        # step.initially_offered. Ordinary delegation is denied in goal rounds.
        step.tools = [
            tool for tool in step.tools
            if tool.name not in {"task", "assign_task", "create_worker", "subagent_guide", "terminate_worker"}
        ]
    if not guidance_messages and not goal_checkpoint_active.get():
        delegation.prepare(turn, step)
        if turn.iteration == 1:
            image_read.prepare(turn, step)
    turn.progress.synthesis = False
