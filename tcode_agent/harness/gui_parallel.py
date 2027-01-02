"""A main-turn proposal source for independent, background-only navigation.

No delegated computer privileges. The main harness publishes each proposal,
admits each tool and saves each receipt. Only browser work goes to a child.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import dataclass, field
from graphlib import TopologicalSorter
import os
import time
from urllib.parse import urlsplit
import uuid

from ..browser.parallel import BrowserLane, TurnPage, _program, current_lane
from ..prompt.builder import ProjectPromptAssembler
from ..providers.base import ChatResponse
from ..runtime.computer import computer_broker_client, finalize_computer_task
from ..runtime.execution_profile import profile_allows_tool
from .browser_shortcut import _owner
from .computer_loop import _RESTRICTION, _SENSITIVE
from .computer_read_sequence import NavigationRead, _group
from .gui_flow import FIELDS, Ref, safe_label, safe_scalar
from .gui_plan import Route, _LIMIT, inventory, materialize, plan

_NATIVE = {"computer_discover", "computer_observe", "computer_element_action"}


@dataclass
class Lane:
    route: Route
    task_id: str = ""
    view: dict | None = None
    navigation: NavigationRead | None = None
    page: TurnPage | None = None
    confirmed: list = field(default_factory=list)
    answer: str = ""
    failure: str = ""
    binding: BrowserLane | None = None
    outputs: dict[str, str | int] = field(default_factory=dict)
    bound_inputs: bool = False
    refresh_pending: bool = False
    prepared_at: float | None = None

    @property
    def done(self):
        return bool(self.failure or self.answer)

    def request(self, *, prepare=False):
        if prepare:
            if (not self.route.prepare_window or self.prepared_at is not None or self.task_id or self.navigation or self.bound_inputs
                    or self.route.kind == "web" or not self.route.inputs or self.done):
                raise ValueError("Invalid window preparation")
            # Start the age limit before dispatch, including any approval wait.
            self.prepared_at = time.monotonic()
        elif self.prepared_at is not None or (self.route.inputs and not self.bound_inputs):
            raise ValueError("Unresolved GUI inputs")
        if self.route.kind == "web":
            if self.page and self.page.handle:
                return "task_wait", {"task_ids": [self.page.handle], "timeout_seconds": 90}
            return "task", {"description": "核验独立公开页面", "subagent_type": "agent-browser",
                            "prompt": self.route.program, "wait": self.page is None, "allowed_tools": ["browser"]}
        if not self.navigation:
            return "computer_discover", {"query": self.route.query, "observe_if_unique": True}
        if self.refresh_pending:
            return "computer_observe", {"operation": "observe", "target_ref": self.view["target_ref"],
                                        "delivery_mode": "background", "require_image": False}
        return "computer_element_action", self.navigation.bind(self.view)[0]

    def _discover(self, meta):
        view, audit = meta.get("computer") or {}, meta.get("computer_audit") or {}
        if (audit.get("operation") != "observe" or audit.get("status") != "completed_known"
                or audit.get("task_id") != self.task_id
                or (meta.get("computer_discovery") or {}).get("window_target_ref") != view.get("target_ref")
                or self.route.document and view.get("window_title") != self.route.document):
            return False
        group = _group(view, audit)
        if not group:
            return False
        identity, items, selected, page = group
        if page != (self.route.kind == "page"):
            return False
        self.navigation = NavigationRead(identity, items, selected, [], page, False)
        self.view = view
        if not self.navigation.safe_evidence(view):
            return False
        if self.prepared_at is not None:
            if not (audit.get("timing") or {}).get("perception"):
                self.refresh_pending = True
            return True
        return self._bind_targets()

    def _bind_targets(self):
        items = self.navigation.items
        if any(k not in items or _SENSITIVE.search(items[k]["label"]) or _RESTRICTION.search(items[k]["label"])
               for k in self.route.steps):
            return False
        self.navigation.targets = [(k, i, None, None) for i, k in enumerate(self.route.steps)]
        return True

    async def validate_preparation(self):
        """Only a current, exact-window observation can supply a navigation token."""
        if not self.bound_inputs or not self.navigation or not self._bind_targets():
            self.failure = "前置结果与准备好的窗口控件不匹配，未执行。"
            return
        # An already selected target needs new evidence after its dependencies,
        # even if no click would be necessary. Never report a prepared value.
        client = computer_broker_client()
        state = "unavailable"
        if (client and not self.refresh_pending and time.monotonic() - self.prepared_at < 10
                and self.navigation.selected != self.route.steps[0]):
            state = await client.window_signal(self.task_id, self.view, "plan", 0)
        if state == "revoked":
            self.failure = "提前观察的窗口授权已经失效，未执行。"
            return
        # Minor animation does not change the tab/page identity. The broker
        # and native adapter still revalidate the exact token at dispatch.
        self.refresh_pending = state not in ("idle", "motion")
        self.prepared_at = None

    def refused_before_input(self, call, result):
        """Only the native token validator can attest that no input occurred."""
        meta = result.metadata or {}
        audit = meta.get("computer_audit") or {}
        sent = meta.get("computer") or {}
        return bool(self.navigation and not self.done and call.tool_name == "computer_element_action"
                    and result.error == "stale_observation" and audit.get("task_id") == self.task_id
                    and audit.get("operation") == "click_element" and audit.get("status") == "failed_known"
                    and audit.get("error_code") == result.error and meta.get("computer_dispatched") is False
                    and not any(meta.get(key) for key in ("computer_observation", "computer_feedback_error",
                                "outcome_unknown", "permission_denied", "execution_skipped", "should_end_turn"))
                    and sent.get("target_ref") == self.view["target_ref"]
                    and sent.get("driver_error") == {"raw_code": "native_navigation_not_dispatched",
                        "effect": "Refused", "actual_delivery": "", "requested_delivery": "background"})

    def _observe(self, call, meta):
        if self.refresh_pending:
            self.refresh_pending = False
            # Rebind only the exact document, group and prior selection. A
            # different selection must not advance this sequence.
            view = meta.get("computer") or {}
            audit = meta.get("computer_audit") or {}
            group = _group(view, audit)
            if (call.tool_name != "computer_observe" or audit.get("operation") != "observe"
                    or audit.get("status") != "completed_known" or meta.get("model_images")
                    or view.get("observation_ref") == self.view["observation_ref"]
                    or not group or group[0] != self.navigation.identity or group[2] != self.navigation.selected
                    or not self.navigation.safe_evidence(view)
                    or any(item["element_token"] == self.navigation.items[key]["element_token"]
                           for key, item in group[1].items())):
                return False
            self.view = view
            self.navigation.items = group[1]
            return True
        feedback = meta.get("computer_observation") or {}
        view = feedback.get("computer") or {}
        items = self.navigation.verified_navigation(
            self.view, call, meta, view, feedback.get("computer_audit") or {})
        if not items or not self.navigation.safe_evidence(view):
            return False
        self.view = view
        self.navigation.items = items
        self.navigation.selected = self.route.steps[len(self.confirmed)]
        return True

    def record(self, call, result):
        meta = result.metadata or {}
        if self.page and call.tool_name == "task_wait":
            result = self.page.collected(result)
            if result is None:
                self.failure = "网页任务未返回匹配的完成回执。"
                return
            meta = result.metadata or {}
        elif self.page and meta.get("accepted_async") and not result.error:
            if not self.page.handle or meta.get("task_id") != self.page.handle:
                self.failure = "无法确认网页任务的归属。"
            return
        if meta.get("outcome_unknown") or meta.get("computer_feedback_error"):
            self.failure = "动作可能已送达，未确认结果，已停止且未重放。"
        elif result.error or meta.get("execution_skipped") or meta.get("permission_denied"):
            self.failure = ("未通过公网校验，页面未打开。" if meta.get("blocked_browser_open") else
                            "未获授权或操作受阻，已停止。")
        elif self.route.kind == "web":
            answer = meta.get("verified_browser_answer")
            if (meta.get("subagent") == "browser" and meta.get("outcome_status") == "completed"
                    and meta.get("child_outcome_status") == "completed" and isinstance(answer, str) and answer):
                self.answer = answer
                page = self.binding.result if self.binding else None
                if page and page.report == answer and self.binding.instruction == self.route.program:
                    self.outputs = {"title": page.title, "h1": page.h1}
                if self.route.read == "h1":
                    h1 = safe_label(self.outputs.get("h1"))
                    if not h1:
                        self.answer = ""
                        self.outputs.clear()
                        self.failure = "未能核实可用的网页主标题。"
                        return
                    self.answer += f" 主标题为「{h1}」。"
            else:
                self.failure = "网页未能逐步核实。"
        elif not (self._observe(call, meta) if self.navigation else self._discover(meta)):
            self.failure = "未核实唯一窗口、导航控件或目标状态，已停止。"
        elif self.prepared_at is not None:
            # Discovery cannot produce visits, completion or downstream values.
            return
        else:
            # An already-selected requested state needs no synthetic click.
            nav = self.navigation
            while not nav.done and nav.selected == self.route.steps[len(self.confirmed)]:
                self.confirmed.append(nav.items[nav.selected]["label"])
                nav.visits.append({"verified_target": self.confirmed[-1]})
            if nav.done:
                if self.route.kind == "page":
                    self.outputs = {"page": nav.selected, "pages": len(nav.items)}
                else:
                    self.outputs = {"tab": nav.selected, "tabs": len(nav.items)}
                if key := self.route.read:
                    value = safe_scalar(Ref(self.route.index, key, self.route.kind), self.outputs[key])
                    if value is None:
                        self.failure = "读取的值无法安全核实。"
                        self.outputs.clear()
                        return
                    visits = "已核实 " + " → ".join(self.confirmed) + "。" if self.confirmed else ""
                    self.answer = visits + f"已核实{FIELDS[key][0]}为 {value}。"
                else:
                    self.answer = "已核实 " + " → ".join(self.confirmed) + "。"

    def summary(self):
        title = self.route.target
        if self.route.kind == "web":
            url = urlsplit(title)
            title = f"{url.hostname}{url.path}"
        elif self.route.document:
            title += f"《{self.route.document}》"
        partial = "已核实 " + " → ".join(self.confirmed) + "。" if self.confirmed else ""
        return f"{title}　" + (self.answer or (partial + (self.failure or "未执行。")))


class ParallelGui:
    """At most four lanes. A wave issues at most one admitted call per lane."""

    @classmethod
    def create(cls, turn):
        agent, user = turn.engine.agent, turn.user
        if (os.getenv("TCODE_DESKTOP_MANAGED") != "1" or os.getenv("TCODE_GUI_PARALLEL", "1") == "0"
                or not getattr(agent.agent_info, "native", False) or agent.agent_info.name != "build"
                or getattr(agent.provider, "_web_managed", False) or user.input_images
                or (user.metadata or {}).get("internal") or getattr(agent, "_output_format", None)
                or getattr(agent, "_subtask_continuation", None) or getattr(agent, "_active_async_completion_receipt", None)
                or getattr(getattr(agent, "_existing_session", None), "parent_id", None)
                or any((getattr(agent, "_active_tool_trace_context", {}) or {}).get(k)
                       for k in ("workflow_run_id", "subagent_session_id", "parent_session_id"))):
            return None
        atoms = inventory(user.content)
        if not atoms:
            return None
        native = any(a.kind == "app" for a in atoms)
        web = any(a.kind == "web" for a in atoms)
        if native and (not turn.progress.desktop_only or os.getenv("TCODE_COMPUTER_USE_ENABLED") != "1"
                       or os.getenv("TCODE_COMPUTER_AUTO_OBSERVE", "1") == "0"):
            return None
        if web and (getattr(agent, "_scheduler_mode", "supervisor") != "supervisor"
                    or os.getenv("TCODE_BROWSER_LOOP", "1") == "0" or os.getenv("TCODE_BROWSER_SHORTCUTS", "1") == "0"
                    or (turn.contract.source_policy or {}).get("scope") == "supplied_only"):
            return None
        if (ProjectPromptAssembler(agent).build_project_rules_section() or "").strip():
            return None
        if any(m.role == "user" and m.id != user.id and
               ((m.metadata or {}).get("internal") or _RESTRICTION.search(_LIMIT.sub("", str(m.content))))
               for m in agent.messages):
            return None
        lane_plan = cls(turn, atoms, native, web)
        # A mixed DAG needs a model plan. Do not probe for a local title map,
        # a disabled tool, a custom endpoint, an injected client or a Jev call.
        prepare = getattr(agent.provider, "prepare_gui_connection", None)
        if (native and web and os.getenv("TCODE_GUI_MODEL_PREWARM") == "1" and callable(prepare)
                and lane_plan.current()
                and all(agent._is_tool_enabled_for_agent(name)
                        and agent._resolve_permission_action(name) != "deny"
                        and profile_allows_tool(getattr(agent, "_execution_profile", None), name)
                        for name in lane_plan.needed)):
            lane_plan.warming = prepare(lane_plan.transport)
        return lane_plan

    def __init__(self, turn, atoms, native, web):
        self.agent = turn.engine.agent
        self.message = turn.user.content
        self.user_id = turn.user.id
        self.turn_id = turn.turn_id
        self.session_id = self.agent.session_id
        session = getattr(self.agent, "_existing_session", None)
        self.owner = _owner(session) if session else None
        self.atoms = atoms
        self.dataflow = any(a.waits or isinstance(a.value, Ref) for a in atoms)
        self.needed = (_NATIVE if native else set()) | ({"task"} if web else set())
        self.intent = ({"task_id": self.session_id, "turn_id": self.turn_id,
                        "user_message_id": self.user_id, "text": self.message} if native else None)
        self.lanes = {}
        self.pending = {}
        self.deferred_catalog = False
        self.disabled = False
        self.closed = False
        self.incomplete = False
        self.max_tools, self.iterations = turn.max_tools, turn.max_iterations
        self.refresh_available = False
        self.preparable = set()
        self.warming = None
        self.transport = {}

    async def finish_warming(self):
        # Catalog preparation bounds the head start. Never stall inference
        # waiting for a speculative request or share its task with a later turn.
        warm, self.warming = self.warming, None
        if warm:
            if not warm.done():
                warm.cancel()
            await asyncio.gather(warm, return_exceptions=True)

    def current(self):
        session = getattr(self.agent, "_existing_session", None)
        user = next((m for m in reversed(self.agent.messages) if m.role == "user"
                     and not ((m.metadata or {}).get("internal")
                              and (m.metadata or {}).get("purpose") in {"tool_budget_boundary", "turn_budget_boundary"})), None)
        return bool(not self.disabled and not self.agent._abort_event.is_set() and user
                    and user.id == self.user_id and user.content == self.message and not user.input_images
                    and self.session_id == self.agent.session_id
                    and self.owner == (_owner(session) if session else None)
                    and (not self.intent or self.intent == getattr(self.agent, "_computer_task_intent", None)))

    def admitted(self, tools, names=None):
        return all([t.provider_id for t in tools if t.name == name] == ["tcode.builtin"]
                   and self.agent._is_tool_enabled_for_agent(name)
                   and profile_allows_tool(getattr(self.agent, "_execution_profile", None), name)
                   for name in names or self.needed)

    def step_tools(self):
        """After plan admission only, intersect with the current local catalog."""
        if not self.lanes or self.pending or not self.current():
            return None
        available = getattr(self.agent, "_discoverable_tool_definitions", list)()
        tools = [tool for tool in available if tool.name in self.needed]
        return tools if self.admitted(tools) else None

    def matches(self, call):
        item = self.pending.get(call.call_id)
        return bool(item and item[1] == call.tool_name and item[2] == call.arguments and self.current())

    def bind(self, call, context):
        """Host-only binding after catalog admission. No session or policy identity is changed."""
        if call.call_id not in self.pending:
            return
        lane = self.pending[call.call_id][0]
        valid = self.matches(call) and context.session_id == self.session_id and context.agent == "build"
        if call.tool_name == "task":
            context.extra["__browser_program__"] = lane.route.program if valid else False
        elif lane.route.kind != "web":
            context.extra["__computer_lane__"] = (
                {**self.intent, "task_id": lane.task_id} if valid else False)

    async def dispatch(self, call, execute):
        lane = self.pending[call.call_id][0]
        if call.tool_name != "task":
            return await execute()
        program = lane.route.program
        binding = lane.page or BrowserLane(program, _program(program))
        lane.binding = binding
        token = current_lane.set(binding)
        try:
            return await execute()
        finally:
            current_lane.reset(token)
            if lane.page is None:
                try:
                    await binding.close()
                except (OSError, ValueError, RuntimeError, TimeoutError):
                    pass

    def record(self, call, result):
        lane = self.pending[call.call_id][0]
        if not self.matches(call):
            lane.failure = "任务范围变化，未继续。"
            return
        try:
            # At most one extra read and one freshly bound proposal per plan.
            if self.refresh_available and lane.refused_before_input(call, result):
                self.refresh_available = False
                lane.refresh_pending = True
                return
            lane.record(call, result)
        except (KeyError, IndexError, ValueError, TypeError, AttributeError):
            lane.failure = "回执无效，已停止。"

    def ready(self):
        # Different names can be aliases for a single process. Never let
        # two independent task scopes navigate it from different views.
        processes = {}
        for lane in self.lanes.values():
            if not lane.done and lane.view:
                pid = lane.view["pid"]
                if pid in processes:
                    lane.failure = processes[pid].failure = "多个目标绑定到同一进程，已停止。"
                else:
                    processes[pid] = lane
        # Forward references are allowed when the user names the source.
        # Propagate a failure to every descendant even in reverse text order.
        order = TopologicalSorter({i: lane.route.after for i, lane in self.lanes.items()})
        eligible = []
        loading = set()
        for index in order.static_order():
            lane = self.lanes[index]
            if lane.done:
                continue
            parents = [self.lanes[k] for k in lane.route.after]
            if any(p.failure for p in parents):
                lane.failure = "前置任务未核实，未执行。"
            elif all(p.answer for p in parents):
                if lane.page and lane.page.handle and lane.page.job and not lane.page.job.done():
                    loading.add(index)
                if lane.route.inputs and not lane.bound_inputs:
                    route = materialize(lane.route, {p.route.index: p.outputs for p in parents})
                    if not route:
                        lane.failure = "前置结果缺失、类型不符或无法安全使用，未执行。"
                        continue
                    lane.route, lane.bound_inputs = route, True
                eligible.append(lane)
            elif loading.intersection(lane.route.after):
                # Only overlap with an accepted, still running browser task
                # in this lane's own dependency chain, including transitive edges.
                loading.add(index)
                if (lane.route.prepare_window and not lane.task_id and "computer_discover" in self.needed
                        and index in self.preparable):
                    eligible.append(lane)
        eligible.sort(key=lambda lane: lane.route.index)
        # Never put a slow page wait in front of a ready native action. A
        # completed page can immediately unblock its dependent lanes.
        runnable = [lane for lane in eligible if not lane.page or not lane.page.job or lane.page.job.done()]
        if runnable and "task_wait" not in self.needed:
            discover = [lane for lane in runnable if lane.route.kind != "web" and not lane.navigation]
            if discover:
                return discover
        return runnable or eligible

    def finish(self):
        self.disabled = True
        self.incomplete = any(not lane.answer for lane in self.lanes.values())
        lines = []
        for i, lane in enumerate(self.lanes.values(), 1):
            line = f"{i}. {lane.summary()}"
            used = {ref.field for other in self.lanes.values() for ref in other.route.inputs
                    if ref.source == lane.route.index}
            for key in ("tabs", "pages"):
                if (lane.answer and key in lane.outputs and lane.route.read != key
                        and (key in used or any(name in self.message for name in FIELDS[key]))):
                    line += f" {FIELDS[key][0]}为 {lane.outputs[key]}。"
            lines.append(line)
        answer = "\n".join(lines)
        return answer, None, ChatResponse(content=answer)

    def _decline_plan(self, reason):
        self.disabled = True
        if not self.dataflow:
            return None
        # A direct transfer may never fall through to a different planner
        # that would reconstruct missing values from conversation text.
        self.incomplete = True
        text = f"{reason}，未执行跨任务操作。"
        return text, None, ChatResponse(content=text)

    async def propose(self, tools):
        if not self.current():
            await self.close()
            return None
        if not self.lanes:
            if self.agent.messages[-1].id != self.user_id:
                self.disabled = True
                return None
            if not self.admitted(tools):
                return self._decline_plan("所需工具未获准使用")
            await self.finish_warming()
            if not self.current():
                await self.close()
                return None
            routes = await plan(self.agent, self.message, self.atoms)
            if not self.current():
                await self.close()
                return None
            if not routes:
                return self._decline_plan("无法核实分组、数据来源或依赖关系")
            overlap = ("task" in self.needed and ("computer_discover" in self.needed or any(r.after for r in routes))
                       and self.admitted(tools, {"task_wait"})
                       and self.agent._resolve_permission_action("task_wait") == "allow")
            cost = sum(1 + int(overlap) if r.kind == "web" else 1 + len(r.steps) for r in routes)
            if cost > self.max_tools or cost + 1 > self.iterations:
                return self._decline_plan("本轮预算不足")
            self.refresh_available = cost + 2 <= self.max_tools and cost + 3 <= self.iterations
            self.lanes = {r.index: Lane(r) for r in routes}
            if overlap:
                self.needed.add("task_wait")
                # Discovery is moved, never duplicated. Reserve one exact
                # re-observation per prepared window without spending the
                # existing refused-before-input recovery allowance.
                spare = min(self.max_tools, self.iterations - 1) - cost - (2 if self.refresh_available else 0)
                candidates = [r.index for r in routes if r.prepare_window]
                if candidates and spare > 0 and all(
                        self.agent._resolve_permission_action(name) == "allow" for name in _NATIVE):
                    self.preparable = set(candidates[:spare])
        if self.pending or not self.admitted(tools):
            for lane in self.lanes.values():
                if not lane.done:
                    lane.failure = "工具权限或当前回执已变化，未继续。"
            return self.finish()
        ready = self.ready()
        prepared = [lane for lane in ready if lane.bound_inputs and lane.prepared_at is not None]
        if prepared:
            await asyncio.gather(*(lane.validate_preparation() for lane in prepared))
            if not self.current():
                await self.close()
                return None
            if not self.admitted(tools):
                return self._decline_plan("窗口核验期间工具权限已变化")
            ready = self.ready()
        if not ready:
            return self.finish()
        calls = []
        for lane in ready:
            if "task_wait" in self.needed and lane.route.kind == "web" and not lane.page:
                program = lane.route.program
                lane.page = TurnPage(program, _program(program), parent_id=self.session_id, turn_id=self.turn_id)
            prepare = lane.route.index in self.preparable and not lane.bound_inputs
            name, args = lane.request(prepare=prepare)
            if name == "computer_discover":
                lane.task_id = "gui_" + uuid.uuid4().hex
            uid = self.agent._generate_id()
            self.pending[uid] = (lane, name, deepcopy(args))
            calls.append({"id": uid, "function": {"name": name, "arguments": args}})
        return "", calls, ChatResponse(content="")

    async def drain_pages(self, *, failed_only=False):
        await asyncio.gather(*(lane.page.drain() for lane in self.lanes.values()
                               if lane.page and (not failed_only or lane.failure)))

    async def close(self):
        if self.closed:
            return
        self.closed = True
        self.disabled = True
        self.pending.clear()
        await self.finish_warming()
        await asyncio.gather(self.drain_pages(),
                             *(finalize_computer_task(lane.task_id, self.turn_id)
                               for lane in self.lanes.values() if lane.task_id))
