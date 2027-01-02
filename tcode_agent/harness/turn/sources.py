"""Public entry discovery and single-page fallback within the current source policy."""

from __future__ import annotations

import os
import re
from typing import TYPE_CHECKING

from ...browser import fallback
from ...runtime.async_resume import active_resume
from ...runtime.goal_source_followup import (
    BROWSER_READ,
    followup_call_allowed,
    followup_key,
    source_origin,
)
from ...runtime.public_web_lookup import candidate_url, needs_public_entry
from ...tools.builtin.goal_checkpoint import goal_checkpoint_active
from ...types import Message
from . import recovery
from .policy import _goal_alternative_tools
from .state import Iteration, Reply, TurnState

if TYPE_CHECKING:
    from ...types import ToolCall, ToolResult


async def initialize(turn: TurnState) -> None:
    engine = turn.engine
    turn.sources.desktop_read = fallback.desktop_public_read.get()
    turn.goal_id = (turn.user.metadata or {}).get("goal_id")
    public_lookup_text = turn.user_message
    turn.sources.intent = turn.user_message
    if turn.goal_id:
        saved_goal = (getattr(await engine._turn_session(), "metadata", None) or {}).get("goal_mode") or {}
        public_lookup_text = (
            str(saved_goal.get("objective") or "") if saved_goal.get("id") == turn.goal_id else ""
        )
        turn.sources.intent = "\n".join(
            [public_lookup_text, str(saved_goal.get("criteria") or ""), *(saved_goal.get("guidance") or [])]
        )
    turn.sources.supplied_pages = (
        set(fallback.public_page_links(turn.sources.intent)) if turn.goal_id else set()
    )
    turn.sources.lookup = needs_public_entry(public_lookup_text)
    if turn.sources.lookup and not turn.goal_id:
        # Public lookup restricts the model to websearch/webfetch. A request
        # for another session's latest status needs the admitted local readers.
        from ...context.tool_router import session_activity_intent
        turn.sources.lookup = not session_activity_intent(public_lookup_text, engine.agent.messages)
    turn.sources.automatic_browser = fallback.permits_automatic_browser(turn.sources.intent)
    turn.sources.followup = (turn.user.metadata or {}).get("goal_source_followup") or []
    turn.sources.fallback_used = bool(
        turn.goal_id
        and any(
            (msg.metadata or {}).get("browser_fallback_goal_id") == turn.goal_id
            for msg in engine.agent.messages[: turn.start]
        )
    )
    turn.sources.search_used = bool(
        turn.goal_id
        and any(
            (msg.metadata or {}).get("browser_search_goal_id") == turn.goal_id
            for msg in engine.agent.messages[: turn.start]
        )
    )


def route(turn: TurnState, step: Iteration) -> None:
    """Preserve the original offer before restricting the catalog to a source route."""
    engine = turn.engine
    step.browser_route = (
        "browser" if turn.sources.desktop_read else "task" if turn.sources.queued_read else ""
    )
    if engine._browser_shortcut and not engine._browser_shortcut.disabled and not step.browser_route:
        admitted = getattr(engine.agent, "_discoverable_tool_definitions", list)()
        if not any(t.name == "task" for t in step.tools):
            step.tools = [
                *step.tools,
                *(t for t in admitted if t.name == "task" and t.provider_id == "tcode.builtin"),
            ]
    gui = getattr(engine, "_gui_plan", None)
    if gui and not gui.disabled and not step.browser_route:
        missing = gui.needed - {t.name for t in step.tools}
        if missing:
            admitted = getattr(engine.agent, "_discoverable_tool_definitions", list)()
            step.tools = [*step.tools, *(t for t in admitted if t.name in missing and t.provider_id == "tcode.builtin")]
    step.initially_offered = step.tools
    if turn.sources.followup and not step.browser_route:
        _offer_followup(turn, step)
    if step.browser_route:
        admitted = getattr(engine.agent, "_discoverable_tool_definitions", list)()
        browser_route_tools = {t.name for t in [*step.tools, *admitted] if t.provider_id == "tcode.builtin"}
        if step.browser_route not in browser_route_tools:
            step.browser_route = "unavailable"


def _offer_followup(turn: TurnState, step: Iteration) -> None:
    engine = turn.engine
    candidates = getattr(engine.agent, "_discoverable_tool_definitions", list)()
    planned_names = {name for row in turn.sources.followup for name in row["routes"]}
    admitted_names = _goal_alternative_tools([*step.tools, *candidates], set(), turn.contract.source_policy)
    step.tools = (
        list(
            {
                t.name: t for t in [*step.tools, *candidates] if t.name in planned_names & admitted_names
            }.values()
        )
        if not (turn.terminal_summary or turn.progress.synthesis or turn.text_repair)
        else []
    )
    if (
        turn.sources.followup_stalled
        and len(turn.sources.followup_attempts) < 2
        and turn.iteration < turn.max_iterations
        and turn.tool_count < turn.max_tools
    ):
        offered = {tool.name for tool in step.tools}
        step.followup_action = next(
            (
                (name, row)
                for row in turn.sources.followup
                for name in row["routes"]
                if name in offered and followup_key(name, row) not in turn.sources.followup_attempts
            ),
            None,
        )
        if (
            not step.followup_action
            and turn.sources.automatic_browser
            and not (turn.goal_preparation or active_resume.get() or turn.text_repair)
            and os.environ.get("TCODE_DESKTOP_MANAGED") == "1"
            and (turn.contract.source_policy or {}).get("scope") != "supplied_only"
            and any(
                t.name == "task" and t.provider_id == "tcode.builtin"
                for t in [*step.initially_offered, *candidates]
            )
        ):
            browser_target = next(
                (
                    row
                    for row in turn.sources.followup
                    if BROWSER_READ in row["routes"]
                    and followup_key(BROWSER_READ, row) not in turn.sources.followup_attempts
                ),
                None,
            )
            if browser_target:
                url = browser_target["browser_url"]
                turn.sources.followup_attempts.add(followup_key(BROWSER_READ, browser_target))
                if fallback.can_retry_public_page(url):
                    turn.sources.queued_read = fallback.PublicBrowserRead(url)
                    step.browser_route = "task"


def offer_lookup(turn: TurnState, step: Iteration) -> None:
    engine = turn.engine
    step.lookup_active = turn.sources.lookup and not (
        turn.preparing_local
        or step.browser_route
        or turn.text_repair
        or turn.repair.source_followup
        or step.recovering
        or turn.sources.followup
        or (engine._browser_shortcut and not engine._browser_shortcut.disabled)
        or (getattr(engine, "_gui_plan", None) and not engine._gui_plan.disabled)
        or turn.terminal_summary
        or turn.progress.synthesis
        or turn.repair.attempts
        or active_resume.get()
        or getattr(engine.agent, "_active_async_completion_receipt", None)
        or (turn.contract.source_policy or {}).get("scope") == "supplied_only"
        or dict(getattr(engine.agent, "_active_tool_trace_context", {}) or {}).get("workflow_run_id")
    )
    if step.lookup_active:
        step.lookup_names = ({"websearch"} if turn.sources.search_count < 2 else set()) | (
            {"webfetch"} if turn.sources.candidates else set()
        )
        step.lookup_catalog = getattr(engine.agent, "_discoverable_tool_definitions", list)()
        step.tools = list(
            {
                t.name: t
                for t in [*step.tools, *step.lookup_catalog]
                if t.name in step.lookup_names and getattr(t, "provider_id", None) == "tcode.builtin"
            }.values()
        )
        step.lookup_names = {t.name for t in step.tools}
        stage = (
            "read"
            if "webfetch" in step.lookup_names
            else "search"
            if "websearch" in step.lookup_names
            else "stop"
        )
        if stage != turn.sources.stage:
            turn.sources.stage = stage
            instruction = {
                "search": "当前请求需要公开来源但未提供网址。先用已准入的网页搜索按产品名和问题找入口；"
                "只用任务所需的公开关键词，每批仅搜索一次。结果不足时根据返回内容改写关键词再搜一次；"
                "不猜网址，不把搜索摘要当正文。",
                "read": "先从搜索工具实际返回的链接里选最能回答问题的页面，优先选可辨认的官方来源。"
                "调用网页读取核对正文；已有候选可直接读，不先开浏览器。"
                "如缺可信来源，而且本步仍提供搜索工具，可根据上一批结果再搜索一次。"
                "如果未提供搜索工具，停止搜索；找不到满足要求的链接就说明证据缺口。"
                "当前页面不完整时先核对还缺什么，再尝试另一个相关候选，不反复请求同一失败链接。"
                "如确实需要渲染，由运行时决定是否使用获准的浏览器兜底。引用实际读到的来源。",
                "stop": "没有可用的搜索入口或可读取的候选链接，不能启动浏览器或猜网址。"
                "如实说清缺口；运行时会在权限和预算允许时决定是否补一次浏览器搜索。"
                "不要把尚未核对的搜索摘要当作结论。",
            }[stage]
            engine.agent.messages.append(
                Message(
                    role="user",
                    content=instruction,
                    id=engine.agent._generate_id(),
                    parent_id=turn.user.id,
                    metadata={"internal": True, "purpose": "public_web_lookup"},
                    presentation="async_hidden_prompt",
                )
            )


async def route_reply(turn: TurnState, step: Iteration, reply: Reply) -> bool:
    """False defers a provisional answer until the queued search has run."""
    engine = turn.engine
    if (
        not (
            step.browser_route
            or turn.terminal_summary
            or turn.repair.attempts
            or step.recovering
            or turn.progress.synthesis
        )
        and recovery.can_replan(turn)
        and os.environ.get("TCODE_DESKTOP_MANAGED") == "1"
        and fallback.permits_automatic_browser(turn.sources.intent, allow_builtin=True)
        and turn.tool_count < turn.max_tools
        and turn.iteration < turn.max_iterations
        and reply.calls
        and len(reply.calls) == 1
        and (reply.calls[0].get("function") or {}).get("name") == "task"
        and any(
            t.name == "task" and t.provider_id == "tcode.builtin"
            for t in recovery.method_definitions(turn, step)
        )
    ):
        supplied_only = (turn.contract.source_policy or {}).get("scope") == "supplied_only"
        known = (
            turn.sources.supplied_pages.copy()
            if supplied_only
            else turn.sources.candidates | turn.sources.supplied_pages
        )
        denied = set()
        for message in engine.agent.messages[turn.start :]:
            if message.role != "tool":
                continue
            for recorded in message.tool_calls or []:
                if recorded.tool_name != "webfetch" or (recorded.metadata or {}).get("execution_skipped"):
                    continue
                if url := candidate_url((recorded.arguments or {}).get("url")):
                    if not supplied_only:
                        known.add(url)
                    if (recorded.metadata or {}).get("source_address_denied") or re.search(
                        r"status code: (?:401|402|403|429)\b", str(recorded.error or "")
                    ):
                        denied.add(source_origin(url))
        targets = fallback.goal_browser_targets(reply.calls[0]["function"].get("arguments"), known)
        if targets:
            page = None
            step.browser_reused = turn.sources.fallback_used
            if step.browser_reused:
                step.browser_block = "本目标已尝试一次单页只读浏览；请以已有读取回执为准，不重复打开。"
            else:
                for url in targets[:3]:
                    if source_origin(url) not in denied and await fallback.public_browser_endpoint(url):
                        page = url
                        break
            if not (page or step.browser_reused):
                step.browser_block = "候选页面未通过公网或网站访问检查；没有打开浏览器，也没有提交任务。"
            turn.sources.queued_read = fallback.PublicBrowserRead(page or targets[0])
            turn.sources.fallback_used, step.browser_route, step.lookup_active = True, "task", False
            reply.content = (
                "本次将复用已尝试的浏览记录。"
                if step.browser_reused
                else "正在核对只读浏览器的访问条件。"
                if step.browser_block
                else "正在用浏览器读取公开网页。"
            )
            reply.calls = [
                {
                    **reply.calls[0],
                    "function": {"name": "task", "arguments": fallback.public_browser_task_args()},
                }
            ]

    if (
        step.lookup_active
        and not reply.calls
        and turn.sources.last_query
        and not turn.sources.page_read
        and turn.sources.automatic_browser
        and not (turn.sources.search_used or turn.sources.fallback and turn.sources.fallback.read_succeeded)
        and not engine.agent._abort_event.is_set()
        and os.environ.get("TCODE_DESKTOP_MANAGED") == "1"
        and turn.iteration + 2 < turn.max_iterations
        and turn.tool_count + 1 < turn.max_tools
        and any(
            t.name == "task" and getattr(t, "provider_id", "") == "tcode.builtin"
            for t in [*step.initially_offered, *step.lookup_catalog]
        )
    ):
        turn.sources.search_used = True
        turn.sources.queued_read = await fallback.public_browser_search(turn.sources.last_query)
        if turn.sources.queued_read:
            # Don't publish a provisional answer as final before the fallback.
            return False
        turn.sources.search_unavailable = True

    return True


Origin = tuple[str, str, int]


def check_request(
    turn: TurnState, step: Iteration, tool_call: ToolCall, *, search_started: bool
) -> tuple[Origin | None, tuple[str, str] | None]:
    """Return the skip reason before any network or tool dispatch."""
    if turn.sources.followup and not step.browser_route:
        supplied_only = (turn.contract.source_policy or {}).get("scope") == "supplied_only"
        row = next(
            (
                row
                for row in turn.sources.followup
                if followup_call_allowed(tool_call, [row], user_supplied_only=supplied_only)
            ),
            None,
        )
        key = followup_key(tool_call.tool_name, row) if row else None
        if (
            not key
            or key in turn.sources.followup_attempts
            or tool_call.tool_name not in {t.name for t in step.tools}
        ):
            return None, ("goal_source_followup", "本轮只补查已选定、尚未尝试的公开来源；未执行这一调用。")
        turn.sources.followup_attempts.add(key)
    origin = request_origin(turn, tool_call)
    if (
        origin
        and origin in turn.sources.failed_origins
        and not (tool_call.arguments or {}).get("document_id")
    ):
        return origin, (
            "source_origin_unavailable",
            "该来源本轮的连接或网络准入失败，换关键词不会改变结果；未重复请求。",
        )
    refusal = _check_lookup(turn, step, tool_call, search_started) if step.lookup_active else None
    return origin, refusal


def request_origin(turn: TurnState, tool_call: ToolCall) -> Origin | None:
    engine = turn.engine
    return (
        source_origin((tool_call.arguments or {}).get("url"))
        if (
            turn.goal_id
            and tool_call.tool_name == "webfetch"
            and not active_resume.get()
            and not getattr(engine.agent, "_active_async_completion_receipt", None)
        )
        else None
    )


def _check_lookup(
    turn: TurnState, step: Iteration, tool_call: ToolCall, search_started: bool
) -> tuple[str, str] | None:
    if (
        tool_call.tool_name not in step.lookup_names
        or (tool_call.tool_name == "websearch" and (search_started or turn.sources.search_count >= 2))
        or (
            tool_call.tool_name == "webfetch"
            and candidate_url((tool_call.arguments or {}).get("url")) not in turn.sources.candidates
        )
    ):
        if tool_call.tool_name == "websearch" and search_started:
            reason = "本批仅执行一次搜索；先看上一条结果，再决定是否使用剩余的一次搜索。"
        elif tool_call.tool_name == "websearch":
            reason = "本步没有可用搜索额度或权限；不要再次请求搜索。"
        elif tool_call.tool_name == "webfetch":
            reason = "该网址不在本轮实际返回的候选里，未访问。请从搜索结果选链接。"
        else:
            reason = "当前阶段只允许搜索或读取已有候选；未执行其他动作。"

        return "public_web_lookup", reason
    return None


def record_result(
    turn: TurnState,
    step: Iteration,
    tool_call: ToolCall,
    result: ToolResult,
    *,
    intercepted: ToolResult | None,
    origin: Origin | None,
) -> None:
    if (
        (turn.sources.followup or goal_checkpoint_active.get())
        and step.browser_route == "task"
        and not step.browser_reused
        and turn.sources.fallback
        and turn.sources.fallback.evidence
        and not result.error
    ):
        result.metadata["public_browser_evidence"] = turn.sources.fallback.evidence
    if turn.sources.followup:
        route_meta = result.metadata or {}
        if (
            intercepted is None
            and not any(
                route_meta.get(key)
                for key in (
                    "execution_skipped",
                    "synthetic",
                    "human_review_required",
                    "permission_denied",
                    "goal_action_confirmation_required",
                )
            )
            and (route_meta.get("execution_environment") or {}).get("location") != "not_executed"
        ):
            result.metadata = {**(result.metadata or {}), "goal_source_route_attempted": True}
        receipt = (result.metadata or {}).get("structuredContent")
        failed_read = result.error or (isinstance(receipt, dict) and receipt.get("ok") is False)
        turn.sources.followup_stalled = (
            (
                bool(failed_read)
                and not any(
                    (result.metadata or {}).get(key)
                    for key in (
                        "human_review_required",
                        "goal_action_confirmation_required",
                        "execution_skipped",
                        "accepted_async",
                    )
                )
            )
            if not step.browser_route
            else not (turn.sources.fallback and turn.sources.fallback.read_succeeded)
        )
    if (
        origin
        and result.error
        and (result.metadata or {}).get("source_route_unavailable")
        and intercepted is None
    ):
        turn.sources.failed_origins.add(origin)
    if step.lookup_active and tool_call.tool_name == "websearch" and not result.error:
        turn.sources.candidates.update(
            url
            for item in result.metadata.get("public_candidate_urls", [])[:20]
            if (url := candidate_url(item))
        )
    if (
        step.lookup_active
        and tool_call.tool_name == "websearch"
        and intercepted is None
        and not any(
            result.metadata.get(key)
            for key in (
                "execution_skipped",
                "synthetic",
                "human_review_required",
            )
        )
    ):
        turn.sources.last_query = str((tool_call.arguments or {}).get("query") or "")
    if step.browser_route == "task" and turn.sources.fallback and turn.sources.fallback.search_engine:
        turn.sources.candidates.update(turn.sources.fallback.candidate_urls)
        turn.sources.stage = ""
    if (
        step.lookup_active
        and tool_call.tool_name == "webfetch"
        and not result.error
        and result.output.strip()
    ):
        turn.sources.page_read = True


def queue_fallback(turn: TurnState, step: Iteration, tool_call: ToolCall, result: ToolResult) -> bool:
    engine = turn.engine
    candidate = candidate_url((tool_call.arguments or {}).get("url"))
    browser_transport_fallback = (
        result.metadata.get("desktop_browser_transport_unavailable")
        and candidate
        and (
            candidate in turn.sources.candidates
            or any(candidate == row.get("url") for row in turn.sources.followup)
        )
        and fallback.can_retry_public_page(candidate)
    )
    if (
        tool_call.tool_name == "webfetch"
        and (result.metadata.get("desktop_browser_render_required") or browser_transport_fallback)
        and turn.sources.automatic_browser
        and os.environ.get("TCODE_DESKTOP_MANAGED") == "1"
        and not (
            turn.sources.fallback_used
            or turn.sources.desktop_read
            or turn.preparing_local
            or turn.text_repair
            or turn.repair.source_followup
            or turn.repair.attempts
            or turn.recovery.names is not None
            or active_resume.get()
            or getattr(engine.agent, "_active_async_completion_receipt", None)
        )
        and (turn.contract.source_policy or {}).get("scope") != "supplied_only"
        and turn.iteration + 1 < turn.max_iterations
        and turn.tool_count < turn.max_tools
        and any(
            t.name == "task" and t.provider_id == "tcode.builtin"
            for t in [
                *step.initially_offered,
                *getattr(engine.agent, "_discoverable_tool_definitions", list)(),
            ]
        )
        and (url := str(tool_call.arguments.get("url") or ""))
    ):
        turn.sources.queued_read = fallback.PublicBrowserRead(url)
        turn.sources.fallback_used = True
        return True
    return False
