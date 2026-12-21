"""User-entered, strictly bounded browser tasks and opt-in per-conversation templates."""
from __future__ import annotations

import hashlib
import json
import os
import re

from ..browser.program import BrowserProgram
from ..browser.parallel import parallel_requests
from ..browser.title_report import direct_title_task
from ..prompt.builder import ProjectPromptAssembler
from ..providers.base import ChatResponse
from ..runtime.execution_profile import profile_allows_tool

_NAME = r'[“"]([\w-]{1,24})[”"]'
_SAVE = re.compile(rf'保存浏览器流程\s*{_NAME}\s*[：:]\s*(.+)', re.S)
_RUN = re.compile(rf'(?:运行|执行)浏览器流程\s*{_NAME}((?:\s*[，,]\s*搜索\s*[“"][\w .+()/-]{{1,100}}[”"])*)[。]?')
_DELETE = re.compile(rf'删除浏览器流程\s*{_NAME}[。]?')
_LIST = {"查看浏览器流程", "列出浏览器流程", "我的浏览器流程"}
_STORE = "browser_routines_v1"
_INVALID = "未执行操作。流程仅支持打开公开 HTTPS 网址、搜索“关键词”、点击链接“完整名称”和按像素滚动，可在末尾加上“告诉我页面标题”。"


def _scope(session):
    return {k: getattr(session, k, None) for k in ("tenant_id", "user_id", "workspace_id")}


def _owner(session):
    return hashlib.sha256(json.dumps([session.id, _scope(session)], sort_keys=True).encode()).hexdigest()


def _library(session):
    data = (session.metadata or {}).get(_STORE) if session else None
    if isinstance(data, dict) and data.get("owner") == _owner(session) and isinstance(data.get("items"), dict):
        return {k: v for k, v in data["items"].items()
                if isinstance(k, str) and re.fullmatch(r"[\w-]{1,24}", k) and isinstance(v, dict)}
    return {}


class BrowserShortcut:
    """A normal task call is the sole route to the managed browser. No permissions
    or browser handles are retained. Only a trusted local child completion can save.
    """
    @classmethod
    def create(cls, agent, user):
        if not isinstance(user.content, str):
            return None
        text = (user.content or "").strip()
        trace = getattr(agent, "_active_tool_trace_context", {}) or {}
        if (os.getenv("TCODE_DESKTOP_MANAGED") != "1" or os.getenv("TCODE_BROWSER_LOOP", "1") == "0"
                or os.getenv("TCODE_BROWSER_SHORTCUTS", "1") == "0"
                or agent.agent_info.name != "build" or not getattr(agent.agent_info, "native", False)
                or getattr(agent.provider, "_web_managed", False) or user.input_images
                or (getattr(user, "metadata", None) or {}).get("internal") or len(text) > 1600
                or getattr(agent, "_output_format", None) or getattr(agent, "_subtask_continuation", None)
                or getattr(agent, "_active_async_completion_receipt", None)
                or getattr(getattr(agent, "_existing_session", None), "parent_id", None)
                or any(trace.get(k) for k in ("workflow_run_id", "subagent_session_id", "parent_session_id"))):
            return None
        command = _SAVE.fullmatch(text) or _RUN.fullmatch(text) or _DELETE.fullmatch(text)
        natural = False
        if not command and text not in _LIST and not re.match(r"^(?:保存|删除|执行|运行)浏览器流程", text):
            if not BrowserProgram.parse(text) and not parallel_requests(text):
                if (not direct_title_task(text)
                        or any(m.role == "user" and m.id != user.id for m in agent.messages)):
                    return None
                natural = True
        if (ProjectPromptAssembler(agent).build_project_rules_section() or "").strip():
            return None
        return cls(agent, user, text, command, natural)

    def __init__(self, agent, user, text, command, natural):
        self.agent, self.user_id, self.message = agent, user.id, user.content
        self.session = getattr(agent, "_existing_session", None)
        self.session_id = agent.session_id
        self.owner = _owner(self.session) if self.session else None
        self.name, self.operation = (command[1], command.re) if command else ("", None)
        self.request = text
        self.parallel = parallel_requests(text) if not command else ()
        self.natural = natural
        self.pending = self.response = None
        self.disabled = False
        self.incomplete = False
        self.blocked_open = ""
        self.notice = ""
        if natural:
            return
        if not command and text not in _LIST:
            if not self.parallel and not BrowserProgram.parse(text):
                self.notice = _INVALID
            return
        if not self.session or self.session.id != self.agent.session_id:
            self.notice = "当前会话不可用，未读取或保存流程。"
            return
        items = _library(self.session)
        if text in _LIST:
            rows = []
            for name, template in items.items():
                steps = template.get("steps")
                if not isinstance(steps, list):
                    continue
                count = steps.count(["search", None])
                if BrowserProgram.render(template, ["关键词"] * count):
                    rows.append(f"- {name} · {template['url']} · {len(steps)} 项操作 · {count} 个搜索词")
            self.notice = "本会话的浏览器流程\n" + "\n".join(rows) if rows else "本会话还没有保存浏览器流程。"
        elif self.operation == _SAVE:
            self.request = command[2]
            program = BrowserProgram.parse(self.request)
            if not program:
                self.notice = _INVALID
            elif self.name in items:
                self.notice = "本会话已有同名流程。请换个名称，或先删除原流程。未执行操作。"
            elif len(items) >= 20:
                self.notice = "本会话最多保存 20 个流程，未执行操作。"
        elif self.name not in items:
            self.notice = "本会话没有这个浏览器流程，未执行操作。"
        elif self.operation == _RUN:
            values = re.findall(r'[“"]([^”"]+)[”"]', command[2])
            self.request = BrowserProgram.render(items[self.name], values)
            if not self.request:
                self.notice = "未执行操作。请按保存时的数量和顺序逐项提供搜索词，例如「运行浏览器流程“查文档”，搜索“asyncio”」。"

    def current(self):
        user = next((m for m in reversed(self.agent.messages) if m.role == "user"), None)
        return (not self.disabled and not self.agent._abort_event.is_set() and user and user.id == self.user_id
                and user.content == self.message and not user.input_images
                and self.session_id == self.agent.session_id
                and (not self.session or (self.agent._existing_session and self.owner == _owner(self.session)
                     and self.owner == _owner(self.agent._existing_session))))

    async def _update(self, template=None):
        from ..session.manager import SessionManager

        def update(session):
            if not self.current() or _owner(session) != self.owner:
                return False, session
            items = _library(session)
            if self.operation == _DELETE:
                if self.name not in items:
                    return False, session
                del items[self.name]
            elif self.operation == _SAVE and template and self.name not in items and len(items) < 20:
                items[self.name] = template
            else:
                return False, session
            session.metadata = {**(session.metadata or {}), _STORE: {"owner": _owner(session), "items": items}}
            return True, session

        try:
            saved = await SessionManager.mutate(self.session.id, update, agent_snapshot=True, **_scope(self.session))
            if saved:
                ok, self.agent._existing_session = saved
                return ok
        except Exception:
            pass  # A failed metadata write never repeats a browser action.
        return False

    def ticket(self, call):
        if self.pending and self.pending[0] == call.call_id:
            if self.current() and call.tool_name == "task" and self.pending[1] == call.arguments:
                return self.request
            return False
        return None

    def record(self, call, result):
        if not self.ticket(call):
            self.disabled = True
            return
        metadata = result.metadata or {}
        if self.parallel and result.error and metadata.get("partial_browser_report"):
            self.incomplete = True
            self.response = metadata["partial_browser_report"]
            return
        if (not result.error and metadata.get("outcome_status") == "completed"
                and metadata.get("subagent") == "browser" and metadata.get("verified_browser_answer")):
            self.response = metadata["verified_browser_answer"]
        elif (result.error and metadata.get("blocked_browser_open") is True
              and metadata.get("subagent") == "browser" and metadata.get("outcome_status") == "blocked"
              and metadata.get("child_outcome_status") == "blocked" and not metadata.get("verified_browser_answer")):
            # Only an attested first-open denial for this exact ticket. Do
            # not use page or error text as a signal, or save a failed run.
            from .browser_loop import BLOCKED_OPEN
            self.blocked_open = BLOCKED_OPEN + ("未保存新流程。" if self.operation == _SAVE else "")
            self.incomplete = True
            self.response = ""
        elif self.natural:
            # An ordinary task can need a longer plan or a qualified answer.
            # The parent now has the actual child transcript and tool result.
            self.disabled = True
        else:
            self.response = ""
            self.incomplete = True

    async def propose(self, tools):
        if not self.current():
            self.disabled = True
            return None
        last = self.agent.messages[-1]
        text = self.notice
        if self.pending:
            if (last.role != "tool" or len(last.tool_calls or []) != 1
                    or last.tool_calls[0].call_id != self.pending[0] or self.response is None):
                self.disabled = True
                return None
            if self.response:
                text = self.response
                if self.operation == _SAVE:
                    program = BrowserProgram.parse(self.request)
                    if program and await self._update(program.template()):
                        text += f"\n已将「{self.name}」保存在本会话。再次运行时需提供 {len(program.parameters)} 个搜索词。"
                    else:
                        self.incomplete = True
                        text += "\n本次操作已完成，流程保存失败。"
            else:
                text = self.blocked_open or "浏览器操作未能逐步核实，已停止。未保存新流程，也未自动重试。"
        elif last.role != "user" or last.id != self.user_id:
            return None
        elif not text and self.operation == _DELETE:
            text = f"已删除本会话的浏览器流程「{self.name}」。" if await self._update() else "流程未删除。"
        elif not text and getattr(self.agent, "_scheduler_mode", "supervisor") != "supervisor":
            # Every browser program requires its own supervised child.
            self.incomplete = True
            text = "浏览器快捷流程仅支持监督式调度。本次未执行，请切换到监督式后再试。"
        elif not text:
            if (not any(t.name == "task" and t.provider_id == "tcode.builtin" for t in tools)
                    or not self.agent._is_tool_enabled_for_agent("task")
                    or not profile_allows_tool(getattr(self.agent, "_execution_profile", None), "task")):
                self.disabled = True
                return None if self.operation is None else self._answer("当前没有可用的浏览器任务入口，未执行操作。")
            args = {"description": "按顺序核验公开网页操作", "subagent_type": "agent-browser",
                    "prompt": self.request, "wait": True, "allowed_tools": ["browser"]}
            if self.parallel:
                args["description"] = f"并行核验 {len(self.parallel)} 路公开网页"
            uid = self.agent._generate_id()
            self.pending = (uid, {**args, "allowed_tools": ["browser"]})
            return "", [{"id": uid, "function": {"name": "task", "arguments": args}}], ChatResponse(content="")
        return self._answer(text)

    def _answer(self, text):
        self.disabled = True
        return text, None, ChatResponse(content=text)
