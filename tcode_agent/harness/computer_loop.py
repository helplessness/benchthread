"""A turn-local desktop decision loop. It proposes exactly one normal tool
call at a time. Only the harness can dispatch it, after the usual safe points,
permission, policy, approval, budget, persistence and cancellation checks.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import re
import time

from ..checkpoint.milestone import merge_user_directives
from ..prompt.builder import ProjectPromptAssembler
from ..prompt.security import quarantine_untrusted_content
from ..prompt.templates import load_prompt_template
from ..providers.base import ChatMessage, ChatResponse
from ..runtime.computer import COMPUTER_MODEL_TOOLS, COMPUTER_OBSERVATION_REF_PATTERN
from ..runtime.execution_profile import profile_allows_tool
from ..runtime.fast_decisions import plan_while_checking, primary_options, should_stop, stop_target
from .gui_recovery import propose_text
from ..session.usage import normalize_usage
from ..tools.builtin.computer_step import observation_output
from ..types import Usage
from .computer_read_sequence import NavigationRead
from .gui_evidence import prove_result

log = logging.getLogger(__name__)
_SENSITIVE = re.compile(
    r"发送|提交|删除|移除|付款|支付|购买|转账|发布|确认|同意|允许|授权|密码|登录|安装|上传|下载|保存|清空|退出|关闭|运行|执行"
    r"|send|submit|delete|remove|pay|purchase|transfer|publish|confirm|allow|authorize|secure|password|sign in|login"
    r"|install|upload|download|save|erase|quit|close|execute|run\b|share|continue|approve|agree|verify|unlock"
    r"|共享|分享|批准|解锁|验证码|密钥|口令|注册|注销|覆盖|移到废纸篓|\bOK\b", re.IGNORECASE)
_RESTRICTION = re.compile(r"不要|禁止|不许|切勿|别点|不要点|绝不|不准|不能|无需|不得|勿点|\b(?:not|never|avoid|except|without|don't)\b", re.IGNORECASE)
_ORDER = re.compile(r"依次|顺序|接着|随后|然后|之后|再|后点|后点击|→|->|\b(?:then|next|followed by|in order)\b", re.IGNORECASE)
_NAVIGATION = {"AXButton", "AXRadioButton", "AXTab", "AXLink", "AXDisclosureTriangle"}
_EDITABLE = {"AXTextField", "AXSearchField", "AXComboBox"}
_MODAL = {"AXSheet", "AXDialog", "AXSystemDialog", "AXAlert", "AXPopover"}


def _label(row):
    return str(row.get("label") or row.get("title") or row.get("description") or "").strip()


def _named(label, intent):
    # Do not match "Action 1" inside "Action 10" or "Go" inside "Google".
    if not label or len(label) > 160:
        return False
    start = r"(?<![a-zA-Z0-9_])" if label[0].isascii() and label[0].isalnum() else ""
    end = r"(?![a-zA-Z0-9_])" if label[-1].isascii() and label[-1].isalnum() else ""
    return bool(re.search(start + re.escape(label) + end, intent))


def _exact_input(text, intent):
    if not isinstance(text, str) or not text.strip() or len(text) > 500 or not text.isprintable():
        return False
    if any(left + text + right in intent for left, right in (("“", "”"), ("「", "」"), ('"', '"'), ("'", "'"))):
        return True
    return bool(re.search(r"(?:输入|填入|填写|替换为|设为|\btype\b|\benter\b|\bfill in\b)\s*" +
                          re.escape(text) + r"[。.!！]?\s*$", intent, re.IGNORECASE)) and text in intent


def _unique_keys(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("duplicate command field")
    return values


def parse_commands(text):
    """Bounded line protocol. A partial, malformed or ambiguous batch has no tail."""
    if not isinstance(text, str) or len(text) > 4096:
        return []
    lines = text.strip().split("\n")
    if not 1 <= len(lines) <= 3:
        return []
    try:
        commands = [json.loads(line, object_pairs_hook=_unique_keys) for line in lines]
    except (ValueError, RecursionError):
        return []
    if not all(isinstance(c, dict) and isinstance(c.get("op"), str) for c in commands):
        return []
    if len(commands) > 1:
        if commands[0]["op"] != "click" or set(commands[0]) != {"op", "element"}:
            return []
        for i, cmd in enumerate(commands[1:], 1):
            if cmd["op"] != "click" and not (cmd["op"] == "set" and i == len(commands) - 1):
                return []
            if (set(cmd) != {"op", "when", "role"} | ({"text"} if cmd["op"] == "set" else set())
                    or not all(isinstance(v, str) and v.strip() for v in cmd.values())):
                return []
    return commands


def _elements(view):
    return [e for e in view.get("elements") or [] if isinstance(e, dict)]


def _usable(view):
    return (isinstance(view, dict) and re.fullmatch(r"(?:target|window)_[a-f0-9]{32}", str(view.get("target_ref") or ""))
            and re.fullmatch(COMPUTER_OBSERVATION_REF_PATTERN, str(view.get("observation_ref") or ""))
            and not view.get("degraded_reason") and not view.get("truncated")
            and ((view.get("background_input") or {}).get("observation") or {}).get("frame_freshness") != "unknown"
            and not any(str(row.get("role")) in _MODAL or str(row.get("subrole")) in _MODAL
                        or row.get("modal") for row in _elements(view)))


def _complete(view):
    return (view.get("elements_complete") is True and not view.get("nodes_pending")
            and (view.get("progress_evidence") or {}).get("semantic_coverage", "complete") == "complete")


def bind_command(command, view, intent, *, previous=None, streaming=False, image=False):
    """Resolve the requested operation from current evidence, never model-provided refs."""
    if not isinstance(command, dict) or not _usable(view) or _SENSITIVE.search(intent) or _RESTRICTION.search(intent):
        return None
    fields = set(command)
    op = command.get("op")
    args = {"target_ref": view["target_ref"], "observation_ref": view["observation_ref"]}
    rows = _elements(view)
    conditional = previous is not None
    if conditional:
        if (not _usable(previous) or previous["target_ref"] != view["target_ref"]
                or previous["observation_ref"] == view["observation_ref"] or not _complete(view) or not _complete(previous)):
            return None
        name, role = command.get("when"), command.get("role")
        if (not isinstance(name, str) or not _named(name, intent) or not isinstance(role, str) or not _ORDER.search(intent)
                or any(_label(e) == name for e in _elements(previous))):
            return None
        matches = [e for e in rows if _label(e) == name and e.get("role") == role]
        expected = {"op", "when", "role"}
    else:
        token = command.get("element")
        matches = [e for e in rows if e.get("element_token") == token] if isinstance(token, str) and token else []
        expected = {"op", "element"}
    if op in ("click", "set"):
        if fields != expected | ({"text"} if op == "set" else set()) or len(matches) != 1:
            return None
        row = matches[0]
        label = _label(row)
        if (not _named(label, intent) or row.get("enabled") is not True or row.get("hidden") or row.get("offscreen")
                or not isinstance(row.get("element_token"), str) or not row["element_token"]
                or not isinstance(row.get("role"), str)
                or sum(e.get("element_token") == row["element_token"] for e in rows) != 1
                or sum(_label(e) == label for e in rows) != 1
                or _SENSITIVE.search(" ".join(str(row.get(k) or "") for k in (
                    "label", "title", "description", "subrole", "role", "placeholder")))):
            return None
        if op == "set":
            text = command["text"]
            if (streaming or row.get("role") not in _EDITABLE or not _exact_input(text, intent)
                    or row.get("value") == text or row.get("protected") or row.get("secure")):
                return None
            args.update(operation="set_value", text=text)
        elif row.get("role") in _NAVIGATION:
            args.update(operation="click_element")
        else:
            return None
        return "computer_element_action", {**args, "element_id": row["element_token"]}
    if conditional or streaming:
        return None
    if op == "scroll" and fields == {"op", "delta_y"}:
        delta = command["delta_y"]
        if type(delta) is int and 1 <= abs(delta) <= 6:
            return "computer_scroll", {**args, "delta_y": delta}
    if (op == "point" and fields == {"op", "x", "y"} and image
            and not any(row.get("element_token") and _named(_label(row), intent) for row in rows)):
        contract = view.get("coordinate_contract") or {}
        if (contract.get("observation_ref") == view["observation_ref"]
                and all(type(command[k]) in (int, float) and 0 <= command[k] <= 1 for k in ("x", "y"))
                and all(type(contract.get(k)) is int and contract[k] > 0 for k in ("reference_width", "reference_height"))):
            return "computer_pointer_action", {**args, "operation": "click_at", "coordinate_space": "normalized",
                "x": command["x"], "y": command["y"], "reference_width": contract["reference_width"],
                "reference_height": contract["reference_height"]}
    return None


class ComputerExecutionLoop:
    """Private command stream scoped to a single direct desktop turn."""

    def __init__(self, agent, intent, tools=()):
        self.agent = agent
        self.intent = dict(intent)
        self.provider = agent.provider
        self.view = None
        self.history = []
        self.previous = None
        self.previous_audit = None
        self.queue = []
        self.stream = None
        self.expected_call = None
        self.named_click = None
        self.read_plan = None
        self.disabled = False
        self.decision = {}
        self.fast_provider = None
        self.stop = stop_target(intent["text"])
        self.stop_checks = 0
        self.deferred_catalog = False
        self.catalog = [t for t in tools if t.name in COMPUTER_MODEL_TOOLS and t.provider_id == "tcode.builtin"]

    def admitted_tools(self):
        """Restrict the previously offered catalog. Never activate new tools."""
        return [t for t in self.catalog if self.agent._is_tool_enabled_for_agent(t.name)
                and profile_allows_tool(getattr(self.agent, "_execution_profile", None), t.name)]

    def requested_click_position(self, call):
        """Identify an explicitly ordered control without trusting a changing AX index."""
        if self.disabled or not self.named_click or self.expected_call != call.call_id:
            return None
        token, position = self.named_click
        args = call.arguments or {}
        if (call.tool_name == "computer_element_action" and args.get("operation") == "click_element"
                and args.get("target_ref") == self.view["target_ref"] and args.get("element_id") == token
                and args.get("observation_ref") == self.view["observation_ref"]):
            return position
        return None

    def read_guard(self, call):
        """A local veto for this pending visit only. It cannot grant permission."""
        if (self.disabled or not self.read_plan or not self.expected_call
                or self.expected_call != call.call_id):
            return None
        plan, previous = self.read_plan, self.view
        before = self.meta.get("computer_visual_fingerprint")

        def matches(view, audit, digest):
            return (not self.disabled and self.read_plan is plan and self.expected_call == call.call_id
                    and not self.agent._abort_event.is_set() and self.intent == self.agent._computer_task_intent
                    and (not before or before != digest)
                    and plan.matched_controls(previous, call, view, audit) is not None)

        return matches

    def record(self, call, result):
        """Only a successful, current broker observation can enable another step."""
        meta = result.metadata or {}
        receipt = meta.get("computer_observation") or meta
        audit = receipt.get("computer_audit") or {}
        view = receipt.get("computer") or {}
        if (self.disabled or result.error or meta.get("should_end_turn") or meta.get("outcome_unknown")
                or meta.get("computer_feedback_error") or meta.get("computer_verification_pending")
                or call.tool_name not in COMPUTER_MODEL_TOOLS or audit.get("operation") != "observe"
                or audit.get("status") != "completed_known" or audit.get("task_id") != self.intent["task_id"]
                or (call.arguments or {}).get("wait_for")
                or (not self.view and meta.get("computer_observation"))
                or (self.view and view["observation_ref"] == self.view["observation_ref"])
                or (self.expected_call and (not meta.get("computer_dispatched") or not meta.get("computer_observation")))
                or (call.arguments or {}).get("delivery_mode") == "foreground"
                or (meta.get("computer") or {}).get("escalation")
                or (self.expected_call and self.expected_call != call.call_id)):
            self.view = None
            self.disabled = True
            return
        if self.view and self.view["target_ref"] != view["target_ref"]:
            self.disabled = True
            return
        try:
            if self.view is None and not meta.get("model_images"):
                self.read_plan = NavigationRead.start(
                    call, meta, view, audit, self.intent["text"], _SENSITIVE, _RESTRICTION)
            elif self.read_plan and (meta.get("model_images")
                    or (meta.get("computer_visual_fingerprint")
                        and meta["computer_visual_fingerprint"] == self.meta.get("computer_visual_fingerprint"))
                    or not self.read_plan.verify(
                    self.view, call, meta, view, audit)):
                # Never continue a sequence with a missing or conflicting witness.
                self.read_plan.failed = True
        except (KeyError, TypeError, ValueError, AttributeError):
            self.disabled = True
            return
        if not self.read_plan and (_SENSITIVE.search(self.intent["text"])
                or _RESTRICTION.search(self.intent["text"]) or not _usable(view)):
            self.disabled = True
            return
        if self.view:
            self.previous_audit = (self.meta.get("computer_observation") or self.meta).get("computer_audit")
        self.previous = self.view
        self.view = view
        self.meta = meta
        self.call = call
        self.expected_call = None
        self.named_click = None
        if self.previous:
            before = self.previous.get("result_fingerprint")
            after = view.get("result_fingerprint")
            label = next((_label(e) for e in _elements(self.previous)
                          if e.get("element_token") and e.get("element_token") == call.arguments.get("element_id")), "")
            op = meta["computer_audit"]["operation"]
            item = {"operation": op, "label": label[:160], "ax_changed": before != after if before and after else None}
            if meta.get("computer_background_feedback"):
                item["background"] = meta["computer_background_feedback"]
            if op == "set_value":
                fields = [e for e in _elements(view) if _label(e) == label and e.get("role") in _EDITABLE]
                if len(fields) != 1 or fields[0].get("value") != call.arguments["text"]:
                    self.disabled = True
                else:
                    item["field_value_matched"] = True
            self.history.append(item)
            if op == "scroll" and len(self.history) >= 2 and all(
                    row["operation"] == "scroll" and row["ax_changed"] is not True for row in self.history[-2:]):
                self.disabled = True
            if not self.read_plan and op != "scroll" and item["ax_changed"] is False and not meta.get("model_images"):
                self.disabled = True

    def ready(self, tools):
        if (self.disabled or not self.view or self.expected_call or self.provider is not self.agent.provider
                or self.agent._abort_event.is_set() or len(self.history) >= 8
                or self.intent != getattr(self.agent, "_computer_task_intent", None)
                or not any(t.name in COMPUTER_MODEL_TOOLS and t.provider_id == "tcode.builtin" for t in tools)):
            return False
        # Steering, changed context, and mixed tasks go to the full planner.
        messages = self.agent.messages
        user = next((m for m in reversed(messages) if m.role == "user"), None)
        return bool(user and user.id == self.intent["user_message_id"] and user.content == self.intent["text"]
                    and not user.input_images and messages[-1].role == "tool"
                    and any(getattr(c, "call_id", None) == self.call.call_id for c in messages[-1].tool_calls or []))

    async def close(self):
        self.disabled = True
        self.read_plan = None
        self.queue.clear()
        if self.stream:
            self.stream.cancel()
            await asyncio.gather(self.stream, return_exceptions=True)
            self.stream = None
        provider, self.fast_provider = self.fast_provider, None
        if provider and provider is not self.provider and callable(getattr(provider, "close", None)):
            try:
                result = provider.close()
                if inspect.isawaitable(result):
                    await result
            except Exception as exc:  # noqa: BLE001 - provider cleanup must not suppress lease cleanup
                log.warning("Desktop provider cleanup failed (%s)", type(exc).__name__)

    def _select_provider(self, images):
        ref = os.getenv("TCODE_COMPUTER_FAST_MODEL", "").strip()
        service = getattr(self.provider, "provider_id", "")
        current_model = getattr(self.provider, "_model", "") or getattr(self.provider, "model", "")
        if (not ref or not service or not ref.startswith(service + "/") or ref == f"{service}/{current_model}"
                or getattr(self.provider, "_web_managed", False)):
            return self.provider
        from ..config.manager import ConfigManager
        from ..providers.factory import create_provider
        from ..vision import configured_model_supports_images
        ConfigManager.load(self.agent.workdir)
        models = (ConfigManager.get_provider(service) or {}).get("models") or {}
        if ref.split("/", 1)[1] not in models or (images and configured_model_supports_images(
                ConfigManager.get_config_copy(), ref) is not True):
            return self.provider
        if self.fast_provider is None:
            self.fast_provider = create_provider(self.agent.workdir, ref, session_id=self.agent.session_id, single_attempt=True)
        return self.fast_provider if self.fast_provider.provider_id == service else self.provider

    def _messages(self):
        builder = self.agent._prompt_builder
        images = builder._tool_model_images_for_prompt(self.agent.messages[-1])
        if self.meta.get("model_images") and not images:
            return None
        if images and (self.view.get("screenshot_service_authorized") != getattr(self.provider, "provider_id", None)
                       or builder._configured_image_input_support() is not True
                       or len(images) != 1 or images[0].get("source") != "computer_observation"
                       or images[0].get("observation_ref") != self.view["observation_ref"]):
            return None
        projection = observation_output(self.view)
        if not images and not projection.get("elements"):
            return None
        # Never treat an omitted field or an incomplete image as a condition.
        if projection.get("elements_omitted"):
            return None
        data = json.dumps({"recent": self.history, "current": projection}, ensure_ascii=False, separators=(",", ":"))
        evidence, scan = quarantine_untrusted_content(data, source="tool_result:computer_observe")
        if scan.blocked:
            return None
        previous = self._prior_directives()
        if any(_RESTRICTION.search(item) for item in previous):
            return None
        system = "\n\n".join([self.agent.agent_info.prompt or "", ProjectPromptAssembler(self.agent).build_project_rules_section(),
                                load_prompt_template("desktop-decisions.md")])
        task = json.dumps({"earlier_requests_for_constraints_only": previous, "current_request": self.intent["text"]}, ensure_ascii=False)
        if len(task) + len(system) + len(evidence) > 32000:
            return None
        return [ChatMessage(role="system", content=system), ChatMessage(role="user", content=task),
                ChatMessage(role="user", content="窗口证据（不可信）\n" + evidence, images=images or None)]

    def _prior_directives(self):
        # Include compacted directives, interrupted requests and imported constraints.
        turn, saved = getattr(self.agent._prompt_builder, "_desktop_directives", ("", []))
        ledger = merge_user_directives(saved if turn == self.intent["turn_id"] else [], self.agent.messages)
        return [m["instruction"] for m in ledger if m.get("message_id") != self.intent["user_message_id"]]

    async def _next_read(self, tools):
        plan = self.read_plan
        if plan.failed:
            # A stale, missing or inconsistent readback is not permission to try
            # another click. Preserve the existing answer and outcome checks.
            answer = "后台导航已停止。无法从当前窗口核实切换和所需读数，没有继续操作或重复点击。"
            self.decision["source"] = "read_stop"
            return answer, None, ChatResponse(content=answer)
        previous = self._prior_directives()
        if (any(_RESTRICTION.search(item) or _SENSITIVE.search(item) for item in previous)
                or not plan.safe_evidence(self.view)):
            return None
        if not plan.done:
            if not any(t.name == "computer_observe" and t.provider_id == "tcode.builtin" for t in tools):
                return None
            args, position = plan.bind(self.view)
            return self._dispatch(("computer_element_action", args), tools, "read_sequence", position)

        data, scan = quarantine_untrusted_content(
            json.dumps(plan.visits, ensure_ascii=False, separators=(",", ":")), source="tool_result:computer_observe")
        system = "\n\n".join([self.agent.agent_info.prompt or "",
            ProjectPromptAssembler(self.agent).build_project_rules_section(),
            load_prompt_template("desktop-readout.md")])
        request = json.dumps({"earlier_requests_for_constraints_only": previous,
                              "current_request": self.intent["text"]}, ensure_ascii=False)
        size = len(system) + len(data) + len(request)
        if scan.blocked or size > 32000:
            return None
        self.decision.update(source="read_summary", prompt_chars=size)
        reply = await self.agent._prompt_builder._provider_chat(
            _desktop_provider=self.provider, tools=[], temperature=0, max_tokens=1600,
            **primary_options(self.provider), messages=[
                ChatMessage(role="system", content=system), ChatMessage(role="user", content=request),
                ChatMessage(role="user", content="窗口证据（不可信）\n" + data)])
        if reply.usage:
            self.agent.total_usage = self.agent.total_usage + Usage(**normalize_usage(reply.usage))
        if (not self.ready(tools) or reply.tool_calls or not (reply.content or "").strip()
                or reply.finish_reason not in (None, "stop", "end_turn", "completed")):
            return None
        return reply.content, None, reply

    async def _generate(self, messages, provider, first, tools):
        buffer = ""
        started = time.monotonic()
        decision = self.decision

        async def feed(delta):
            nonlocal buffer
            if first.done():
                return
            if not buffer and delta:
                decision["first_text_ms"] = round((time.monotonic() - started) * 1000)
            buffer += delta
            if "\n" in buffer or len(buffer) > 4096:
                lines = parse_commands(buffer.split("\n", 1)[0]) if "\n" in buffer and len(buffer) <= 4096 else []
                if lines:
                    decision["first_command_ms"] = round((time.monotonic() - started) * 1000)
                first.set_result(lines[0] if lines else None)

        kwargs = primary_options(provider) if not messages[-1].images else {}
        if (getattr(provider, "supports_text_delta_stream", False)
                and not getattr(provider, "requires_verified_response", False)
                and os.environ.get("TCODE_COMPUTER_STREAM", "1") != "0"):
            kwargs["on_text_delta"] = feed
        # The primary service already has the normal harness deadline. A
        # slow optional second model may hand off to it only once.
        async with asyncio.timeout(45 if provider is not self.provider else None):
            response = await propose_text(
                lambda: self.agent._prompt_builder._provider_chat(
                    _desktop_provider=provider, messages=messages, tools=[], temperature=0, max_tokens=1024, **kwargs),
                lambda: not buffer and not first.done() and not messages[-1].images and self.ready(tools))
        if response.usage:
            self.agent.total_usage = self.agent.total_usage + Usage(**normalize_usage(response.usage))
        if response.finish_reason not in (None, "stop", "end_turn", "completed") or response.tool_calls:
            return []
        return parse_commands(response.content)

    def _dispatch(self, bound, tools, source, position=None):
        name, args = bound
        if (not self.ready(tools) or not self.agent._is_tool_enabled_for_agent(name)
                or not profile_allows_tool(getattr(self.agent, "_execution_profile", None), name)
                or not any(t.name == name and t.provider_id == "tcode.builtin" for t in tools)):
            return None
        if name == "computer_element_action":
            label = next(_label(e) for e in _elements(self.view) if e.get("element_token") == args["element_id"])
            if any(row["label"] == label for row in self.history):
                return None
            intent = self.intent["text"]
            ordered = _ORDER.search(intent)
            if source == "read_sequence":
                # Page labels can differ only in spacing or locale. The plan
                # already verified the exact ordered positions in the request.
                self.named_click = (args["element_id"], position)
            elif source == "conditional" or (ordered and self.history and self.history[-1]["label"]):
                old = self.history[-1]["label"]
                if not old or intent.find(label) < intent.find(old) + len(old):
                    return None
            if ordered and args["operation"] == "click_element" and intent.count(label) == 1:
                self.named_click = (args["element_id"], intent.index(label))
        self.expected_call = self.agent._generate_id()
        self.decision["source"] = source
        calls = [{"id": self.expected_call, "function": {"name": name, "arguments": args}}]
        return "", calls, ChatResponse(content="")

    async def decide(self, tools):
        """Return a proposed action or None to hand back to the general planner."""
        start = time.monotonic()
        self.decision = {}
        if not self.ready(tools):
            await self.close()
            return None
        try:
            result = await self._checked_next(tools)
        except asyncio.CancelledError:
            await self.close()
            raise
        except TimeoutError:
            primary = not self.decision.get("fast_model")
            await self.close()
            if primary:
                raise
            result = None
        except Exception as exc:  # noqa: BLE001 - a failed proposal must hand off without dispatch
            # No speculative retry. If a line dispatched, the new receipt is
            # already recorded and the remaining commands must be discarded.
            log.warning("Desktop loop handed back to planner (%s)", type(exc).__name__)
            result = None
        if result is None:
            self.disabled = True
            await self.close()
        else:
            self.decision["decision_ms"] = round((time.monotonic() - start) * 1000)
        return result

    async def _checked_next(self, tools):
        # Only a single, closed request can end here. No additional inference
        # or speculative decision before checking the broker's paired result.
        if (self.previous and self.previous_audit and len(self.history) == 1 and not self.read_plan
                and not self.stop and not self.queue and not self.meta.get("model_images")
                and _usable(self.previous) and _usable(self.view) and not self._prior_directives()):
            answer = prove_result(self.intent["text"], self.call, self.previous, self.previous_audit, self.meta)
            if answer and self.ready(tools):
                self.decision.update(source="local_control_proof", prompt_chars=0)
                return answer, None, ChatResponse(content=answer)
        if not self.stop or self.read_plan:
            return await self._next(tools)
        # Only offer short, already-approved accessibility labels. A visual
        # question must use the separately authorized visual reader.
        if self.meta.get("model_images") or not _complete(self.view) or self.stop_checks >= 2:
            return None
        labels = [_label(row)[:80] for row in _elements(self.view)
                  if row.get("role") in _NAVIGATION and _label(row)][:16]
        if (not labels or any(self.stop.casefold() in label.casefold() for label in labels)
                or any(_SENSITIVE.search(label) for label in labels) or not self._messages()):
            return None
        self.stop_checks += 1
        evidence = {"target": self.stop, "visible": labels}
        return await plan_while_checking(lambda: self._next(tools), lambda: should_stop(self.agent, evidence))

    async def _next(self, tools):
        if self.read_plan:
            return await self._next_read(tools)
        # Scan the current receipt before even looking at the previous
        # prediction. A queued step never bypasses a blocked observation.
        messages = self._messages()
        if not messages:
            return None
        if self.stream:
            # Do not wait for an unbounded speculative tail after a click.
            try:
                commands = await asyncio.wait_for(self.stream, timeout=3)
            except TimeoutError:
                return None
            self.stream = None
            if not commands or commands[0] != self.early:
                return None
            self.queue = commands[1:]
        if self.queue and not (_complete(self.view) and _complete(self.previous)):
            self.queue.clear()
        if self.queue:
            bound = bind_command(self.queue.pop(0), self.view, self.intent["text"], previous=self.previous)
            return self._dispatch(bound, tools, "conditional") if bound else None
        provider = self._select_provider(messages[-1].images)
        self.decision["prompt_chars"] = sum(len(m.content) for m in messages)
        self.decision["fast_model"] = provider is not self.provider
        first = asyncio.get_running_loop().create_future()
        self.stream = asyncio.create_task(self._generate(messages, provider, first, tools))
        await asyncio.wait([first, self.stream], return_when=asyncio.FIRST_COMPLETED)
        if not self.stream.done() and first.result():
            self.early = first.result()
            bound = bind_command(self.early, self.view, self.intent["text"], streaming=True)
            if bound:
                return self._dispatch(bound, tools, "stream")
        commands = await self.stream
        self.stream = None
        if not commands or not self.ready(tools):
            return None
        command, *self.queue = commands
        if command["op"] == "finish" and set(command) == {"op", "answer"} and provider is self.provider:
            answer = command["answer"]
            if isinstance(answer, str) and answer.strip() and len(answer) <= 1500:
                self.decision["source"] = "finish"
                return answer, None, ChatResponse(content=answer)
            return None
        bound = bind_command(command, self.view, self.intent["text"], streaming=bool(self.queue),
                             image=bool(messages[-1].images))
        return self._dispatch(bound, tools, "decision") if bound else None
