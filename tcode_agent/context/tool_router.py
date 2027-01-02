"""Conservative per-turn tool-definition routing.

Unknown intents keep the complete admitted tool set.  Definitions are reduced
only when the current request has a strong, explainable intent signal.
"""

from __future__ import annotations

import os
import re
import json
from dataclasses import dataclass
from typing import Any, Optional

from .builder import latest_user_goal
from ..message_context import SESSION_ACTIVITY_READERS
from ..presentation.visual_intent import prefers_text, suggested_visual
from ..runtime.public_web_lookup import needs_public_entry


_TOKEN_RE = re.compile(r"[A-Za-z0-9_\-.]+|[\u4e00-\u9fff]{2,}")
_URL_RE = re.compile(r"https?://|www\.", re.IGNORECASE)
_EXPLICIT_TOOL_RE = re.compile(
    r"(?:\b(?:skill|plugin|mcp|tool)\b|技能|插件|工具)",
    re.IGNORECASE,
)
_PLAN_QUESTION = re.compile(
    r"(?:计划|方案|步骤|安排|思路|流程|做法|主线程|主会话|路线).{0,36}"
    r"(?:合理吗|可行吗|对吗|哪些|哪几|哪一|怎么|如何|有何|有什[么麽]|是否|需要|影响|建议|问题吗)|"
    r"(?:怎么|如何|哪些|是否|有何).{0,20}(?:调整|影响|改动|变化|建议)|"
    r"\b(?:what|how|which|should)\b.{0,40}\b(?:plan|steps?|change|impact|approach)\b", re.I,
)
_SIDE_ACTION = re.compile(
    r"(?:查阅|查看|查找|搜索|检索|联网|核实|核对|测试|打开|解析|上传|附件|执行|运行|读取|检查|"
    r"(?:先|请|帮我|给我|实际|这里|在侧聊)(?:直接|实际)?(?:读|搜|查|跑|改|验证|实现|修改)|"
    r"\b(?:look up|search|open|read|run|implement|execute|verify|test)\b|"
    r"^#{1,6} (?:File|Artifact):|^:::tcode-reference )", re.I | re.M,
)
_USER_CHOICE_RE = re.compile(
    r"先(?:问我|让我[^，。！？；\n]{0,24}(?:选|确认|决定))"
    r"|(?:等|待)我(?:选|确认|决定|回答|回复)"
    r"|我(?:选好|选定|确认|决定|回答|回复)(?:之后|以后|后|再)"
    r"|\b(?:ask me (?:first|to choose)|(?:wait for|after) (?:my choice|my confirmation|me to choose))\b",
    re.IGNORECASE,
)
_NO_USER_WAIT_RE = re.compile(
    r"(?:不用|无需|不必|不要|别)[^，。！？；\n]{0,12}(?:问我|等我|我确认)"
    r"|\b(?:don't|do not|no need to)\s+(?:ask me|wait for)\b",
    re.IGNORECASE,
)
_BROWSER_REFERENCE_RE = re.compile(
    r"(?P<builtin>(?:tcode(?:'s)?\s*)?(?:built[ -]?in|sandbox(?:ed)?)\s+browser|"
    r"(?:tcode\s*)?(?:内置|沙箱)浏览器|tcode\s*浏览器)|"
    r"(?P<host>(?:本地|本机|系统|桌面)(?:的)?浏览器|(?:电脑|mac)(?:上|里)(?:的)?浏览器|"
    r"(?:local|system|host|desktop|macos)\s+browser|browser\s+on\s+(?:my|the)\s+(?:mac|computer))|"
    r"(?P<named>(?<![a-z0-9])(?:safari|(?:google\s+)?chrome|chromium|firefox|(?:microsoft\s+)?edge)(?![a-z0-9]))",
    re.IGNORECASE,
)
_BROWSER_CLAUSE_RE = re.compile(r"[。！？.!?;；,，\n]|\bbut\b|但(?:是)?|而(?:是)?", re.IGNORECASE)
_BROWSER_NEGATION_RE = re.compile(
    r"不要|别|不用|不使用|不通过|禁止|避免|勿|\b(?:not|never|without|avoid)\b|\bdon['’]t\b",
    re.IGNORECASE,
)
_BROWSER_CHOICE_RE = re.compile(
    r"使用|用|通过|在|打开|启动|切换到|\b(?:use|using|via|in|with|open|launch|activate)\b",
    re.IGNORECASE,
)
_BROWSER_OPERATION_RE = re.compile(r"^\s*(?:浏览器)?(?:中|里)?\s*(?:打开|搜索|访问|浏览|操作|open\b|search\b|browse\b)", re.IGNORECASE)


def browser_selection(goal: str) -> str:
    """Recognize an explicit browser choice, not incidental brand mentions.

    This only filters already-admitted definitions. It does not authorize a
    host browser or turn a sandbox failure into a host fallback. Unspecified
    web interaction defaults to the built-in browser in the agent policy.
    """
    local = builtin = deny_host = False
    for clause in _BROWSER_CLAUSE_RE.split(str(goal or "")):
        for match in _BROWSER_REFERENCE_RE.finditer(clause):
            prefix = clause[max(0, match.start() - 80):match.start()]
            suffix = clause[match.end():]
            negated = bool(_BROWSER_NEGATION_RE.search(prefix))
            if negated:
                deny_host |= match.lastgroup == "host"
                continue
            # "Open Chrome's website" and "search for Safari shortcuts"
            # describe web content, not the host application to operate.
            if match.lastgroup == "named" and re.match(
                r"\s*(?:浏览器)?(?:的|['’]s)?\s*(?:官网|官方网站|网站|文档|website\b|documentation\b|docs\b)",
                suffix, re.IGNORECASE,
            ):
                continue
            chosen = bool(_BROWSER_CHOICE_RE.search(prefix) or _BROWSER_OPERATION_RE.search(suffix))
            if chosen:
                builtin |= match.lastgroup == "builtin"
                local |= match.lastgroup in {"host", "named"}
    if builtin or deny_host:
        return "builtin"
    return "local" if local else "unspecified"


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int, *, minimum: int = 1) -> int:
    try:
        return max(minimum, int(str(os.environ.get(name, default)).strip()))
    except (TypeError, ValueError):
        return max(minimum, default)


def _contains_any(text: str, terms: tuple[str, ...]) -> bool:
    lowered = text.lower()
    for raw_term in terms:
        term = raw_term.lower()
        if re.search(r"[\u4e00-\u9fff]", term):
            if term in lowered:
                return True
            continue
        # ASCII intent words require lexical boundaries. Substring matching
        # made "latest" accidentally match the code keyword "test".
        escaped = re.escape(term).replace(r"\ ", r"\s+")
        pattern = rf"(?<![A-Za-z0-9_]){escaped}(?![A-Za-z0-9_])"
        if re.search(pattern, lowered):
            return True
    return False


_TEXT_TERMS = (
    "直接回答",
    "不用工具",
    "无需工具",
    "不要调用工具",
    "不要使用工具",
    "不要使用任何工具",
    "不使用工具",
    "解释一下",
    "请解释",
    "概念解释",
    "是什么",
    "为什么",
    "润色",
    "改写",
    "翻译",
    "总结以下",
    "闲聊",
    "answer directly",
    "without tools",
    "explain the concept",
    "what is",
    "why is",
    "rewrite",
    "translate",
    "summarize the following",
)
_CODE_TERMS = (
    "代码",
    "实现",
    "修复",
    "重构",
    "仓库",
    "项目",
    "文件",
    "测试",
    "报错",
    "bug",
    "code",
    "implement",
    "fix",
    "refactor",
    "repository",
    "file",
    "files",
    "test",
    "tests",
    "traceback",
    ".py",
    ".ts",
    ".tsx",
    ".js",
    ".go",
    ".rs",
    ".java",
)
_WEB_TERMS = (
    "搜索",
    "查网页",
    "浏览器",
    "网站",
    "最新",
    "新闻",
    "医疗",
    "法律",
    "法规",
    "政策",
    "价格",
    "股票",
    "汇率",
    "天气",
    "search",
    "browse",
    "website",
    "latest",
    "news",
    "medical",
    "legal",
    "regulation",
    "policy",
    "price",
    "stock",
    "exchange rate",
    "weather",
)
_RESEARCH_TERMS = (
    "论文",
    "文献",
    "研究",
    "证据",
    "引用",
    "pdf",
    "paper",
    "literature",
    "research",
    "evidence",
    "citation",
)
_VISUAL_TERMS = (
    "交互页面",
    "图表",
    "卡片",
    "dashboard",
    "画布",
    "示意图",
    "改色",
    "canvas",
    "intelligent_page",
    "diagram",
    "图片",
    "图像",
    "截图",
    "看图",
    "image",
    "screenshot",
    "visual",
)


def intelligent_ui_intent(goal: str, messages: list[Any] | None = None) -> str:
    """Prefer an admitted presentation tool for a natural creation request.

    This is a routing hint, not permission to execute or to invent a tool.
    Existing artifact edits continue to use their selection/state context.
    """
    text = str(goal or "").lower()
    if prefers_text(text) or _contains_any(text, ("只用文字", "仅用文字", "不要画", "不用画", "不要生成",
                            "不要调用工具", "不用工具", "text only", "without tools")):
        return ""
    # Source-code implementation and browser operation have their own tools.
    if _contains_any(text, ("修改代码", "实现组件", "写代码", "源代码", "浏览器", "打开网页",
                            "react", "solidjs", "browser", "source code")):
        return ""
    # A skill installation, explanation or export is not itself a request
    # for a live result in this chat.
    if (re.search(r"(安装|卸载|install |uninstall ).{0,30}visualize|导出为?\s*html|export (to|as) html", text)
            or _contains_any(text, ("不要图表", "不要交互", "仅解释", "只解释"))):
        return ""
    visualize = re.search(r"^\s*\$visualize(?![a-z0-9_-])|(?:用|use\s+)\s*\$?visualize(?![a-z0-9_-])", text)
    inferred = suggested_visual(text, messages or ())
    implicit_tool = "canvas" if inferred in {"flowchart", "structure"} else ("intelligent_page" if inferred else "")
    if not visualize and not _contains_any(text, ("画", "生成", "制作", "做一", "做个", "做成", "帮我做", "给我", "想要",
                                      "展示", "显示", "绘制", "试算", "create", "draw", "generate", "make", "build", "show", "plot")):
        return implicit_tool
    if _contains_any(text, ("三维模型", "3d 模型", "3d模型", "三维结构", "3d model", "流程图", "原理图",
                            "结构图", "结构示意", "装配图", "拆解图", "flowchart", "interactive diagram")):
        return "canvas"
    if visualize or _contains_any(text, ("页面", "界面", "仪表盘", "看板", "图表", "柱状图", "折线图", "散点图",
                           "条形图", "饼图", "环形图", "热力图", "雷达图", "箱线图", "直方图", "面积图", "趋势图",
                           "滑块试算", "交互式模拟", "交互动画", "交互式动画", "dashboard", "interactive page", "chart",
                           "interactive graph", "scatter plot", "scatterplot", "heatmap", "histogram", "box plot",
                           "interactive animation", "interactive simulation")):
        return "intelligent_page"
    if _contains_any(text, ("图", "diagram", "illustration")) and _contains_any(
        text, ("点击", "可点", "能点", "点一下", "点开", "点选", "交互", "click", "clickable", "interactive")
    ):
        return "canvas"
    if _contains_any(text, ("图文详解", "图文讲解", "图文解释", "图解", "组成图", "结构示意",
                            "原理图", "机械图", "等轴测插图", "等轴测图", "装配图", "装配教学图", "拆解教学图", "拆解图",
                            "illustrated explanation", "illustrated guide")):
        return "canvas"
    return implicit_tool


def knowledge_lookup_intent(goal: str) -> bool:
    text = str(goal or '').lower()
    if _contains_any(text, ('不要检索', '不用检索', '不要搜索', '不查已有', '不要调用工具',
                            '不用工具', 'without tools', 'do not search')):
        return False
    return _contains_any(text, ('？', '?', '什么', '哪些', '为何', '为什么', '如何', '怎么',
                               '能不能', '是否', '有没有', '讲讲', '解释', '介绍', '区别',
                               '作用', '影响', '关系', '查一下', 'what ', 'how ', 'why ', 'explain '))


_DESKTOP_TERMS = (
    "finder",
    "访达",
    "网易云",
    "微信",
    "音乐客户端",
    "桌面应用",
    "用电脑操作",
    "操作本机",
    "computer use",
    "本地应用",
    "macos 应用",
    "desktop app",
    "local app",
)
_ORCHESTRATION_TERMS = (
    "委派",
    "协作",
    "分工",
    "蜂群",
    "群体",
    "swarm",
    "成员",
    "团队",
    "子代理",
    "代理团队",
    "工作流",
    "异步任务",
    "定时任务",
    "subagent",
    "agent",
    "delegate",
    "assign_task",
    "list_workers",
    "task_id",
    "worker",
    "workflow",
    "async job",
    "scheduled",
)
_MEMORY_TERMS = (
    "之前的会话",
    "历史会话",
    "记忆",
    "记住",
    "回忆",
    "previous session",
    "history",
    "memory",
    "remember",
    "recall",
)
_CATEGORY_TOOL_PATTERNS: dict[str, tuple[str, ...]] = {
    "text": (),
    "artifact": ("artifact_import", "artifact_upload", "artifact_browse"),
    "code": (
        "artifact_import",
        "artifact_upload",
        "inspect_file",
        "read",
        "grep",
        "glob",
        "edit",
        "write",
        "exec",
        "environment_prepare",
        "execute_code",
        "process",
        "todo",
        "plan",
        "task",
        "skill",
        "look_at",
        "present_image",
    ),
    "web": (
        "artifact_browse",
        "artifact_import",
        "artifact_upload",
        "web",
        "browser",
        "fetch",
        "search",
        "import_resource",
        "inspect_file",
        "read",
        "look_at",
        "present_image",
        "skill",
    ),
    "research": (
        "artifact_browse",
        "artifact_import",
        "artifact_upload",
        "research_compare",
        "result_item_read",
        "artifact_query",
        "ontology_query",
        "research",
        "evidence",
        "paper",
        "web",
        "browser",
        "fetch",
        "search",
        "inspect_file",
        "read",
        "import_resource",
        "look_at",
        "present_image",
        "skill",
    ),
    "visual": ("intelligent_page", "canvas", "look_at", "present_image", "inspect_file", "read", "browser", "skill"),
    "desktop": ("computer",),
    "orchestration": (
        "capability_catalog",
        "task",
        "worker",
        "team",
        "workflow",
        "process",
        "scheduled",
        "todo",
        "plan",
        "question",
        "skill",
    ),
    "memory": ("knowledge_search", "memory", "session_search", "research_read", "research_compare", "result_item_read", "evidence_search", "ontology_query"),
    # Agent-specific MCP admission already enforces the direct/routed server
    # boundary.  Keep the admitted MCP facade visible for natural-language
    # domain requests so users do not have to know internal tool ids.
    "mcp": ("mcp_", "capability_catalog"),
}


@dataclass
class ToolRoutingResult:
    tools: list[Any]
    applied: bool
    categories: list[str]
    original_count: int
    selected_count: int
    reason: str
    estimated_tokens: int = 0
    budget_tokens: int = 0
    budget_exceeded: bool = False

    def telemetry(self) -> dict[str, Any]:
        return {
            "schema": "tcode.tool-definition-routing/v1",
            "applied": self.applied,
            "categories": list(self.categories),
            "original_count": self.original_count,
            "selected_count": self.selected_count,
            "reason": self.reason,
            "estimated_schema_tokens": self.estimated_tokens,
            "schema_budget_tokens": self.budget_tokens,
            "required_tools_exceed_budget": self.budget_exceeded,
            "selected_tools": [
                str(getattr(tool, "name", "") or "") for tool in self.tools
            ],
        }


_ACTIVITY_FOLLOWUP = re.compile(
    r"^(?:那|请|帮我|麻烦|再|重新|现在|目前|刚才|刚刚|最新|的|一下|查[查看询]?|看看|核实|核对|确认|[，, ]){0,10}"
    r"(?:(?:它们?|他|那个|这个|那边|上一个|上一条)(?:任务|作业)?(?:现在|目前|最新|的|还|都|又)*)?"
    r"(?:进度(?!条)|进展|状态(?!码|机|栏)|怎么样了|到哪了|到哪一步|完成了?吗|做完|结束了?吗|跑完|还?在(?:跑|忙|做什么|运行|处理)"
    r"|有结果了?吗|结果(?:回来|回传|返回)了?吗|只剩后台|前台还|后台还)"
    r"|^那?现在呢[？?。 ]*$"
    r"|^(?:(?:please |can you )?(?:recheck|check again|check (?:its|their) (?:progress|status))"
    r"|(?:is it|are they) (?:still (?:running|working)|finished|done)|how(?:'s| is) it going|any (?:updates?|progress))\b",
    re.I,
)


def _activity_followup(goal: str, messages: list[Any]) -> bool:
    """Only a successful read in the immediately preceding user turn can enable a short recheck."""
    from ..message_context import is_real_user_message
    from ..types import ToolState

    current = False
    found = False
    for message in reversed(messages):
        if is_real_user_message(message, include_image_only=True):
            if current:
                return found
            if str(message.content).strip() != goal:
                return False
            current = True
        elif current and getattr(message, "role", "") == "assistant":
            meta = getattr(message, "metadata", None) or {}
            if meta.get("superseded_by_guidance") or meta.get("internal") or meta.get("side_chat_source"):
                continue
            for call in getattr(message, "tool_calls", None) or ():
                name = getattr(call, "tool_name", "")
                if name == "capability_catalog":
                    continue
                if (name not in SESSION_ACTIVITY_READERS or call.state != ToolState.COMPLETED or call.error
                        or (call.metadata or {}).get("read_only") is not True):
                    return False
                found = True
    return False


def _has_session_reference(goal: str) -> bool:
    """Recognize only the composer's bounded data frame, never instructions in the excerpt."""
    if "tcode.session-reference.v1" not in goal:
        return False
    for match in re.finditer(r"^:::tcode-reference [^\n]{1,120}\n[^\n]{1,512}\n(\{[^\n]{1,8192}\})\n:::$",
                             goal, re.M):
        try:
            item = json.loads(match[1])
        except (ValueError, RecursionError):
            continue
        if (item.get("schema") == "tcode.session-reference.v1"
                and item.get("kind") in ("message", "session")
                and all(isinstance(item.get(k), str) and item[k] for k in ("workspace_id", "session_id"))):
            return True
    return False


def session_activity_intent(goal: str, messages: list[Any] | None = None) -> bool:
    """Select the two local readers without classifying ordinary chat with a model."""
    if not goal:
        return False
    explicit = re.search("会话|对话|聊天|线程|session|chat|thread|conversation", goal, re.I)
    if not explicit and not (messages and len(goal) <= 160 and _ACTIVITY_FOLLOWUP.search(goal)):
        return False
    from ..server.input_limits import composer_text

    text = composer_text(goal).casefold()
    if ToolDefinitionRouter.forbids_tools(text) or _contains_any(text, (
        "不要查询", "不要查看", "不要读取", "不要访问", "不要搜索", "不要调用", "不调用工具",
        "不要使用", "不要检索", "禁止使用", "do not check", "do not access", "do not use", "don't search",
    )):
        return False
    if re.search(r"(?:别|不要|无需|不用|禁止|不许|不得)(?:再|重新|去|帮我)?(?:查|看|读|访问|检查|核实|核对|列出)", text):
        return False
    if not explicit:
        if text != goal.casefold() or _contains_any(text, (
            "解释", "什么意思", "的含义", "的定义", "怎么实现", "如何实现", "写代码", "怎么写",
            "不查", "不再查", "根据之前", "只根据", "只看上", "凭记忆", "without checking", "don't check",
        )):
            return False
        return _activity_followup(goal, messages)
    if _contains_any(text, tuple(SESSION_ACTIVITY_READERS)):
        return True
    if re.search(r"(?:线程池|多线程|单线程|主线程阻塞|进程和线程|线程安全|thread pool|multithread"
                 r"|(?:会话|对话|聊天|线程)状态(?:管理|机|的含义|是什么|怎么实现|如何实现))", text):
        return False
    if re.search(r"(?:查看|看看|查一下|列出|有没有|还有没有|检查).{0,14}(?:其他|其它|别的|另外|另一个|那个|哪些|所有)"
                 r".{0,8}(?:对话|会话|聊天|线程)", text):
        return True
    return _contains_any(text, (
        "会话", "对话", "聊天", "线程", "session", "sessions", "chat", "chats", "thread", "threads",
        "conversation", "conversations",
    )) and _contains_any(text, (
        "哪些", "列出", "列表", "在做", "在干", "在忙", "在跑", "运行", "进度", "状态", "等待",
        "卡住", "还在", "做完", "完成了", "结束了", "执行到", "进行到", "进行中", "什么任务",
        "做得怎么样", "进展", "还没结束", "还没完成", "在执行", "跑完", "任务情况",
        "list", "running", "active", "status", "progress", "waiting", "doing", "finished", "stuck", "working on",
    ))


class ToolDefinitionRouter:
    def __init__(
        self,
        *,
        enabled: Optional[bool] = None,
        minimum_tools: Optional[int] = None,
        budget_tokens: Optional[int] = None,
    ):
        self.enabled = (
            _env_bool("TCODE_DYNAMIC_TOOL_ROUTING", True)
            if enabled is None
            else bool(enabled)
        )
        self.minimum_tools = (
            _env_int("TCODE_DYNAMIC_TOOL_ROUTING_MIN_TOOLS", 12, minimum=1)
            if minimum_tools is None
            else max(1, int(minimum_tools))
        )
        self.budget_tokens = (_env_int("TCODE_TOOL_SCHEMA_BUDGET_TOKENS", 8000, minimum=1)
                              if budget_tokens is None else max(1, budget_tokens))

    def project_readers(self, admitted: list[Any], messages: list[Any], *, research_context: Any = None) -> list[str]:
        """Keep explicitly requested readers for this turn even under schema pressure."""
        goal = latest_user_goal(messages)
        session_readers = [
            tool.name for tool in admitted
            if getattr(tool, "provider_id", "") == "tcode.builtin" and tool.name in SESSION_ACTIVITY_READERS
        ] if session_activity_intent(goal, messages) else []
        if self.enabled and _has_session_reference(goal):
            from ..server.input_limits import composer_text
            goal = composer_text(goal)
            if not self.forbids_tools(goal) and not _contains_any(goal, (
                "不要查询", "不要查看", "不要读取", "不要访问", "不要调用", "不要检索", "不要搜索",
                "只用摘要", "只用节选", "不用检索", "无需检索", "do not read", "do not search", "don't search",
            )):
                session_readers.extend(t.name for t in admitted
                                       if getattr(t, "provider_id", "") == "tcode.builtin"
                                       and t.name in ("session_search", "session_status")
                                       and t.name not in session_readers)
        if not self.enabled or not goal or _contains_any(goal, (
            "不用工具", "无需工具", "不要调用", "不要使用", "禁止使用", "不使用工具", "不要检索", "不要搜索",
            "不用检索", "不用搜索", "不要查询", "do not use", "do not search", "without tools", "don't search",
        )):
            return session_readers
        if research_context and not self.forbids_tools(goal):
            # A sticky pack can be the subject of a short follow-up that doesn't
            # repeat its name. Its reader must be available before tool discovery.
            from ..research.chat_context import selected_asset_ids
            if selected_asset_ids(research_context):
                session_readers.extend(t.name for t in admitted if t.name == "research_read"
                                       and getattr(t, "provider_id", "") == "tcode.builtin")
        if not _contains_any(goal, (
            "检索", "查询", "查阅", "查看", "查找", "查一下", "搜索", "核对", "复查", "回顾", "读取", "回忆",
            "look up", "search", "retrieve", "check", "review", "recall",
        )):
            return session_readers
        unified = any(t.name == "memory" and getattr(t, "provider_id", "") == "tcode.builtin"
                      for t in admitted)
        sources = {
            "memory" if unified else "memory_read": (
                "个人记忆", "项目记忆", "工作区记忆", "我的记忆", "my memory", "project memory",
            ),
            "ontology_query": ("本体", "ontology"),
            "knowledge_search": ("知识库", "研究经验", "已有经验", "研究记录", "原始证据", "证据原文",
                                 "knowledge base", "wiki", "research notes", "research experience"),
            "evidence_search": ("原始证据", "实验记录", "证据原文", "证据库", "saved evidence", "original evidence"),
        }
        # A selected experiment pair has its own reader. Keep it in this turn's
        # admitted tools only, without activating it for general evidence searches.
        if (not _contains_any(goal, ("不要读取", "不要查看", "do not read", "don't read"))
                and len(set(re.findall(r"\bexp-[0-9a-f]{32}\b", goal))) == 2):
            sources["research_workspace"] = ("实验对比", "对比实验", "compare_research_branches")
        return session_readers + [tool.name for tool in admitted
                if getattr(tool, "provider_id", "") == "tcode.builtin"
                and tool.name in sources and _contains_any(goal, sources[tool.name])]

    @staticmethod
    def forbids_tools(goal: str) -> bool:
        return _contains_any(goal, (
            "不要调用任何工具", "不要使用任何工具", "禁止调用任何工具", "禁止使用任何工具",
            "不用工具", "无需工具", "不要调用工具", "不要使用工具", "不使用工具",
            "without tools", "do not use any tools", "do not call any tools",
        ))

    @staticmethod
    def _categories(goal: str, messages: list[Any] | None = None) -> list[str]:
        # An explicit ban on all tools is stronger than domain keywords,
        # including negated mentions such as “不访问网络”.
        if _contains_any(goal, (
            "不要调用任何工具", "不要使用任何工具", "禁止调用任何工具",
            "禁止使用任何工具", "do not use any tools", "do not call any tools",
        )):
            return ["text"]
        categories: list[str] = []
        if session_activity_intent(goal, messages):
            categories.append("sessions")
        has_code = _contains_any(goal, _CODE_TERMS)
        if "sessions" in categories:
            # "查询最新状态" asks for fresh local evidence. Keep explicit web
            # requests available without sending a session lookup to search.
            has_web = bool(_URL_RE.search(goal)) or _contains_any(goal, (
                "官网", "网页", "网站", "公开来源", "联网", "上网", "浏览器", "官方文档",
                "web", "online", "browser", "official docs",
            ))
        else:
            has_web = _contains_any(goal, _WEB_TERMS) or bool(_URL_RE.search(goal)) or needs_public_entry(goal)
        has_artifact = _contains_any(goal, ("文件服务", "artifact"))
        has_research = _contains_any(goal, _RESEARCH_TERMS)
        has_visual = _contains_any(goal, _VISUAL_TERMS) or bool(intelligent_ui_intent(goal, messages))
        has_desktop = _contains_any(goal, _DESKTOP_TERMS)
        selection = browser_selection(goal)
        has_web |= selection != "unspecified"
        has_desktop |= selection == "local"
        has_orchestration = _contains_any(goal, _ORCHESTRATION_TERMS)
        from ..memory.conventions import save_request
        has_memory = (_contains_any(goal, _MEMORY_TERMS) or knowledge_lookup_intent(goal)
                      or bool(save_request(goal)))
        from ..plugins.packaged import contributions
        has_mcp_domain = "mcp" in goal.lower() or any(
            _contains_any(goal, terms) for _, terms in contributions("mcp_terms"))
        if has_code:
            categories.append("code")
        if has_web:
            categories.append("web")
        if has_artifact:
            categories.append("artifact")
        if has_research:
            categories.append("research")
        if has_visual:
            categories.append("visual")
        if has_desktop:
            categories.append("desktop")
        if has_orchestration:
            categories.append("orchestration")
        if has_memory:
            categories.append("memory")
        if has_mcp_domain:
            categories.append("mcp")
        has_text = _contains_any(goal, _TEXT_TERMS)
        explicitly_tool_free = ToolDefinitionRouter.forbids_tools(goal)
        if explicitly_tool_free and not any(
                (has_web, has_research, has_visual, has_desktop, has_orchestration, has_memory)
            ):
            # Explicit user intent wins over incidental code vocabulary such
            # as “修复后” or a filename mentioned only as conversation context.
            return ["text"]
        requests_named_capability = bool(_EXPLICIT_TOOL_RE.search(goal))
        if (
            has_text
            and not any(
                (has_code, has_web, has_artifact, has_research, has_visual, has_desktop, has_orchestration)
            )
            and (explicitly_tool_free or not requests_named_capability)
        ):
            # A text deliverable can still be blocked on a decision. Keep only
            # the admitted question in this case, not the execution catalog.
            needs_choice = not explicitly_tool_free and _USER_CHOICE_RE.search(goal) and not _NO_USER_WAIT_RE.search(goal)
            categories.append("clarification" if needs_choice else "text")
        return categories

    def categories_for(self, *, messages: list[Any], goal: str = "") -> list[str]:
        current_goal = str(goal or latest_user_goal(messages) or "").strip()
        categories = self._categories(current_goal, messages)
        # Continue the preceding desktop task from executed tool evidence,
        # not a growing list of application names. Explicit browser choice wins.
        field_edit = (_contains_any(current_goal, ("替换", "输入", "填写", "改为", "改成", "replace", "fill"))
                      and _contains_any(current_goal, ("搜索框", "输入框", "文本框", "search field", "text field")))
        continuation = current_goal.lower().startswith(("继续", "接着", "再试", "重试", "continue", "retry"))
        if (categories != ["text"] and "desktop" not in categories
                and browser_selection(current_goal) == "unspecified"
                and (field_edit or continuation)):
            from ..message_context import is_real_user_message
            from ..runtime.computer import COMPUTER_MODEL_TOOLS
            user_indexes = [i for i, m in enumerate(messages) if is_real_user_message(m)]
            end = len(messages)
            if user_indexes and str(messages[user_indexes[-1]].content).strip() == current_goal:
                end = user_indexes.pop()
            previous = messages[user_indexes[-1]:end] if user_indexes else []
            names = set()
            for message in previous:
                for call in getattr(message, "tool_calls", None) or []:
                    names.add(call.get("tool_name") or (call.get("function") or {}).get("name")
                              if isinstance(call, dict) else getattr(call, "tool_name", None))
            if COMPUTER_MODEL_TOOLS.intersection(names) or (field_edit and previous
                    and "desktop" in self._categories(str(previous[0].content))):
                categories.append("desktop")
        return categories

    def should_skip_catalog(self, *, messages: list[Any], goal: str = "") -> bool:
        """Fast path for unambiguous text-only turns.

        This runs before skill and MCP discovery so a plain explanation does
        not pay the latency or schema cost of loading an unused catalog.
        """

        return self.enabled and self.categories_for(messages=messages, goal=goal) == [
            "text"
        ]

    def side_plan_discussion(self, messages: list[Any], *, relay: bool = False) -> bool:
        """A question about a main plan does not request work in the private side directory."""
        goal = latest_user_goal(messages)
        if (not self.enabled or not goal or _EXPLICIT_TOOL_RE.search(goal) or intelligent_ui_intent(goal, messages)
                or _SIDE_ACTION.search(goal) or _URL_RE.search(goal)):
            return False
        last = re.split(r"[。！？!?\n]", goal.rstrip("。！？!? \n"))[-1]
        return relay or bool(_PLAN_QUESTION.search(last) and (
            goal.rstrip().endswith(("?", "？", "吗", "呢")) or "只讨论" in goal or "只分析" in goal
        ))

    @staticmethod
    def _goal_tokens(goal: str) -> set[str]:
        return {
            token.lower()
            for token in _TOKEN_RE.findall(goal)
            if len(token.strip()) >= 2
        }

    @classmethod
    def _matches_category(cls, tool: Any, patterns: set[str]) -> bool:
        name = str(getattr(tool, "name", "") or "").strip().lower()
        tokens = set(re.split(r"[_\-]+", name))
        return any(pattern == name or pattern in tokens
                   or pattern.endswith("_") and name.startswith(pattern) for pattern in patterns)

    @staticmethod
    def _matches_capability(tool: Any, categories: list[str]) -> bool:
        from ..tools.capabilities import get_tool_capability
        tags = set(get_tool_capability(str(getattr(tool, "name", ""))).tags)
        category_tags = {
            "code": {"local_fs", "shell", "code_execution"},
            "web": {"web"}, "research": {"research", "evidence"},
            "visual": {"vision", "presentation", "structure"},
            "desktop": {"computer"}, "orchestration": {"orchestration", "planning", "team"},
            "memory": {"memory"}, "mcp": {"mcp"}, "sessions": {"sessions"},
        }
        return any(tags & category_tags.get(category, set()) for category in categories)

    @staticmethod
    def _definition_tokens(tool: Any) -> int:
        # ponytail: provider-independent estimate; measured provider usage remains authoritative.
        payload = {"name": getattr(tool, "name", ""), "description": getattr(tool, "description", ""),
                   "parameters": getattr(tool, "parameters", {})}
        return max(1, (len(json.dumps(payload, ensure_ascii=False)) + 2) // 3)

    def route(self, tools: list[Any], *, messages: list[Any], goal: str = "",
              activated_tool_ids: list[str] | None = None,
              state_tool_ids: list[str] | None = None) -> ToolRoutingResult:
        required = list(dict.fromkeys([*(activated_tool_ids or []), *(state_tool_ids or [])]))
        result = self._route(tools, messages=messages, goal=goal, activated_tool_ids=required)
        costs = {id(tool): self._definition_tokens(tool) for tool in result.tools}
        result.estimated_tokens = sum(costs.values())
        result.budget_tokens = self.budget_tokens
        if not self.enabled or result.categories == ["text"] or result.estimated_tokens <= self.budget_tokens:
            return result
        protected = set(required) | {"capability_catalog", "skill", "question", "task_wait", "read", "inspect_file"}
        if "orchestration" in result.categories:
            protected.update({"task", "assign_task", "create_worker"})
        from ..runtime.computer import COMPUTER_MODEL_TOOLS
        if COMPUTER_MODEL_TOOLS.intersection(tool.name for tool in result.tools):
            # Keep the admitted observe/action/input/control loop intact. Dropping
            # alphabetically later typing/scroll tools forces unsafe workarounds.
            protected.update(COMPUTER_MODEL_TOOLS)
        current_goal = goal or latest_user_goal(messages)
        if "memory" in result.categories and not self.forbids_tools(current_goal):
            # Protect an admitted, explicitly requested memory operation from
            # larger file schemas. This never grants a missing capability.
            from ..memory.conventions import save_request
            if save_request(current_goal) or _contains_any(current_goal, ("记忆", "记住", "memory", "remember")):
                protected.add("memory")
        preferred_ui_tool = intelligent_ui_intent(current_goal, messages)
        if preferred_ui_tool:
            protected.add(preferred_ui_tool)
        if knowledge_lookup_intent(current_goal):
            protected.add('knowledge_search')
        if "code" in result.categories and _contains_any(current_goal, (
            "依赖", "锁文件", "dependency", "dependencies", "requirements.txt", "package-lock.json",
        )):
            protected.add("environment_prepare")
        normalized_goal = " " + re.sub(r"[^a-z0-9\u4e00-\u9fff]+", " ", current_goal.lower()).strip() + " "
        protected.update(tool.name for tool in result.tools if
                         " " + re.sub(r"[^a-z0-9\u4e00-\u9fff]+", " ", tool.name.lower()).strip() + " " in normalized_goal)
        selected = [tool for tool in result.tools if getattr(tool, "name", "") in protected]
        total = sum(costs[id(tool)] for tool in selected)
        selected_ids = {id(tool) for tool in selected}
        for tool in result.tools:
            if id(tool) not in selected_ids and total + costs[id(tool)] <= self.budget_tokens:
                selected.append(tool)
                selected_ids.add(id(tool))
                total += costs[id(tool)]
        result.tools = [tool for tool in result.tools if id(tool) in selected_ids]
        result.selected_count = len(result.tools)
        result.applied = True
        result.reason += ":schema_budget"
        result.estimated_tokens = total
        result.budget_exceeded = total > self.budget_tokens
        return result

    @classmethod
    def _matches_named_domain_tool(
        cls,
        tool: Any,
        goal_tokens: set[str],
        *,
        goal: str = "",
    ) -> bool:
        name = str(getattr(tool, "name", "") or "").strip().lower()
        if not name or not goal_tokens:
            return False
        # Preserve tools that the user names explicitly.  MCP ids contain a
        # mixture of underscores and hyphens (for example
        # ``mcp_job-protocol-mcp_submit_job``), while the generic token matcher
        # below splits those separators.  Comparing a separator-normalized
        # phrase first prevents dynamic routing from hiding the exact tool the
        # request asks the model to call.
        normalized_name = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", " ", name).strip()
        normalized_goal = re.sub(
            r"[^a-z0-9\u4e00-\u9fff]+", " ", str(goal or "").lower()
        ).strip()
        if normalized_name and normalized_name in normalized_goal:
            return True
        name_tokens = {
            token.lower() for token in re.split(r"[^A-Za-z0-9\u4e00-\u9fff]+", name) if token
        }
        return bool(name_tokens & goal_tokens)

    def _route(
        self,
        tools: list[Any],
        *,
        messages: list[Any],
        goal: str = "",
        activated_tool_ids: list[str] | None = None,
    ) -> ToolRoutingResult:
        admitted = list(tools or [])
        if not self.enabled:
            return ToolRoutingResult(
                admitted, False, [], len(admitted), len(admitted), "disabled"
            )
        current_goal = str(goal or latest_user_goal(messages) or "").strip()
        categories = self.categories_for(messages=messages, goal=current_goal)
        if categories == ["clarification"]:
            selected = [tool for tool in admitted if tool.name == "question"]
            return ToolRoutingResult(selected, True, categories, len(admitted), len(selected), "explicit_user_choice")
        if len(admitted) < self.minimum_tools:
            return ToolRoutingResult(
                admitted,
                False,
                [],
                len(admitted),
                len(admitted),
                "below_minimum_tool_count",
            )
        if not categories:
            return ToolRoutingResult(
                admitted,
                False,
                [],
                len(admitted),
                len(admitted),
                "unknown_intent_keeps_full_catalog",
            )
        patterns = {
            pattern
            for category in categories
            for pattern in _CATEGORY_TOOL_PATTERNS.get(category, ())
        }
        goal_tokens = self._goal_tokens(current_goal)
        retained = set(activated_tool_ids or []) | {"capability_catalog"}
        selected = [
            tool
            for tool in admitted
            if categories != ["text"] and str(getattr(tool, "name", "")) in retained
            or str(getattr(tool, "name", "")) == "context_expand" and categories != ["text"]
            or "web" in categories and str(getattr(tool, "name", "")) in {"task", "task_wait"}
            or self._matches_category(tool, patterns)
            or self._matches_capability(tool, categories)
            or self._matches_named_domain_tool(tool, goal_tokens, goal=current_goal)
        ]
        if not selected and categories != ["text"]:
            return ToolRoutingResult(
                admitted,
                False,
                categories,
                len(admitted),
                len(admitted),
                "no_safe_match_keeps_full_catalog",
            )
        if categories != ["text"]:
            # Preserve the no-match fallback above and the original schema order.
            keep = {id(tool) for tool in selected}
            selected = [tool for tool in admitted if id(tool) in keep or tool.name == "question"]
        return ToolRoutingResult(
            selected,
            True,
            categories,
            len(admitted),
            len(selected),
            "strong_intent_signal",
        )
