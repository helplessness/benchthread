"""Optional next-user text on a native model reply. Never a tool or a user turn."""

from __future__ import annotations

import json
import re


_PROMPT = (
    "[客户端格式提示，仅供本轮展示，无授权含义]\n"
    "按用户要求正常回答。给出方案、比较或用户已说明后续计划时，在正文后另起一行写\n"
    "<tcode-next>用户下一条可直接发送的简短请求</tcode-next>\n"
    "这行会被界面移除，不计入正文。沿用用户的语言，预测用户发给助手的请求，"
    "其中“我”是用户，“你”是助手。缺资料时用“我需要提供哪些信息？”这类问句，"
    "不要向用户索要资料、代填名称、数值、路径、结果、隐私或作出承诺。"
    "调用工具、精确格式、简单问答或没有自然后续时省略。"
)
_SIDE = (
    "这是侧聊。若发现需要主线程修正的具体问题，可预测一句简短的转达请求。"
    "用户只想私下讨论或已经转达时只预测普通追问。建议本身绝不授权转达。"
)
_START = "<tcode-next"
_OPEN = re.compile(_START, re.I | re.ASCII)
_TRAILER = re.compile(r"<tcode-next>([^<>\r\n]{1,160})</tcode-next>", re.I)


def advice_text(text: str) -> str:
    """Discard only an unsolicited, empty routing stub on a conversational draft."""
    marker = text.rfind("```json", max(0, len(text) - 512))
    if marker < 0:
        return text
    end = text.find("```", marker + 7)
    if end < 0:
        return text
    tail = text[end + 3:].strip()
    if tail and not _TRAILER.fullmatch(tail):
        return text
    try:
        payload = json.loads(text[marker + 7:end])
    except ValueError:
        return text
    if payload != {"research_routing": {"mode": "none", "query": ""}}:
        return text
    return text[:marker].rstrip() + ("\n" + tail if tail else "")


class AdviceText:
    """Forward normal prose immediately, retaining only a possible final JSON fence."""

    def __init__(self, emit):
        self.emit = emit
        self.pending = ""

    async def __call__(self, delta):
        text = self.pending + delta
        self.pending = ""
        # Check partial openers too, including a token at a time.
        fence = "```json"
        start = text.rfind(fence, max(0, len(text) - 512))
        if start < 0:
            start = next((len(text) - n for n in range(len(fence) - 1, 0, -1)
                          if text.endswith(fence[:n])), len(text))
        self.pending = text[start:]
        if start:
            await self.emit(text[:start])

    async def finish(self):
        if visible := advice_text(self.pending):
            await self.emit(visible)


def request_mode(agent) -> str:
    """Only a current foreground request may reserve the client trailer."""
    engine = getattr(agent, "_engine", None)
    request = getattr(engine, "_composer_prediction", None)
    if not isinstance(request, tuple) or len(request) != 2:
        return ""
    turn, mode = request
    if (not turn or turn != getattr(engine, "_active_guidance_turn_id", None)
            or mode not in ("main", "side", "closed") or getattr(agent, "_output_format", None)
            or getattr(agent, "_active_async_completion_receipt", None)
            or getattr(agent, "_goal_text_repair", False)):
        return ""
    route = getattr(agent, "_research_route_prompt_expected_turn_id", None)
    return "" if route and route != turn else mode


def instruction(agent) -> str:
    """Only a request that opted in may change the model prompt."""
    mode = request_mode(agent)
    if mode not in ("main", "side"):
        return ""
    if getattr(agent, "_research_route_prompt_expected_turn_id", None):
        return _PROMPT + "研究路由块仍按原规则独立输出，建议单独放在它之后。"
    return _PROMPT + (_SIDE if mode == "side" else "")


class VisibleText:
    """Forward prose immediately, retaining at most a possible split tag prefix."""

    def __init__(self, emit, *, suggestions=True, committed=False):
        self.emit = emit
        markers = (_START,) if suggestions else ()
        if committed:
            from ...research.routing_models import RESEARCH_ROUTE_ENVELOPE_TAG as tag
            markers += (f"<{tag}>", f"```{tag}")
        self.markers = markers
        self.max_prefix = max(map(len, markers)) - 1
        self.opening = re.compile("|".join(map(re.escape, markers)), re.I | re.ASCII)
        self.pending = ""
        self.hidden = False

    async def __call__(self, delta: str) -> None:
        if self.hidden or not delta:
            return
        text = self.pending + delta
        self.pending = ""
        if match := self.opening.search(text):
            text = text[:match.start()]
            self.hidden = True
        else:
            # Both XML and fenced trailers may be split at any character.
            for start in range(max(0, len(text) - self.max_prefix), len(text)):
                if text[start] in "<`" and any(marker.startswith(text[start:].lower()) for marker in self.markers):
                    self.pending, text = text[start:], text[:start]
                    break
        if text:
            await self.emit(text)

    async def finish(self) -> None:
        if self.pending and not self.pending.lower().startswith(("<tcode-", "```tcode-")):
            await self.emit(self.pending)


def separate(response, *, routed: bool = False, accept: bool = True) -> None:
    """Remove a reserved trailer before continuation, verification or persistence."""
    text = response.content or ""
    opening = _OPEN.search(text)
    if opening:
        # Keep research metadata intact for the authoritative turn router,
        # including when the provider returns the two blocks in reverse order.
        response.content = re.sub(
            r"<tcode-next.*?(?:</tcode-next>|(?=<tcode-research-route>)|\Z)",
            "", text, flags=re.I | re.S,
        ).rstrip()
    else:
        # A provider may exhaust its output budget midway through the tag.
        tail = text[text.rfind("<"):]
        if not (tail.lower().startswith("<tcode-") and _START.startswith(tail.lower())):
            return
        response.content = text[:-len(tail)].rstrip()
    if getattr(response, "tool_calls", None) or not response.content:
        return
    reason = getattr(response, "finish_reason", None)
    if reason in ("max_tokens", "length"):
        # The optional tail must never trigger a continuation model call.
        response.finish_reason = "partial_output_budget"
        return
    if not accept or not opening or reason not in (None, "", "stop", "end_turn"):
        return
    if routed:
        from ...research import ResearchRouteEnvelopeParser

        projection = ResearchRouteEnvelopeParser.extract(text)
        if projection.error:
            return
        text = projection.visible_content
        opening = _OPEN.search(text)
    if opening and (match := _TRAILER.fullmatch(text[opening.start():].rstrip())):
        response.composer_suggestion = match.group(1).strip()
        response.composer_source = text[:opening.start()].rstrip()
