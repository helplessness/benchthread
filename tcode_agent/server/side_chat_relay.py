"""Transfer one authorized message, never the side workspace or its history."""
from __future__ import annotations

import asyncio
import hashlib
import re
import time
import uuid

from fastapi import HTTPException

from ..runtime.telemetry import redact_telemetry_text
from ..session.manager import SessionManager
from ..tools.base import ToolContext
from ..tools.builtin.relay_to_main import RelayParameters
from ..types import Message, ToolResult
from .input_limits import COMPOSER_CREDENTIAL, ChatInputLimitError, composer_text, validate_chat_message
from .schemas import ChatGuideRequest
from .session_lifecycle import _SESSION_DELETE_PENDING
from .state import ServerState
from .workspace_scope import _session_owner_kwargs_from_session


def _turn_id(sid):
    engine = getattr(ServerState.agents.get(sid), "_engine", None)
    return getattr(engine, "_active_guidance_turn_id", "") or ""


async def direct_side_parent(side):
    """A side chat has its own execution directory, but uses its parent's model choice."""
    if (not side or not side.parent_id or not (side.metadata or {}).get("side_question")
            or SessionManager.is_archived_session(side) or side.id in _SESSION_DELETE_PENDING
            or side.parent_id in _SESSION_DELETE_PENDING):
        return None
    owner = _session_owner_kwargs_from_session(side)
    parent = await SessionManager.get(side.parent_id, **owner)
    if (not parent or parent.parent_id or (parent.metadata or {}).get("side_question")
            or _session_owner_kwargs_from_session(parent) != owner or SessionManager.is_archived_session(parent)):
        return None
    return parent


# Intent and reference resolution belong to the side agent. Guard against a
# quoted instruction, a negated request or a tool trying to choose a recipient.
_MAIN = (
    r"(?:(?:主|原)(?:线程|会话|聊天|对话|窗口|任务|助手|代理|流程|线|[ \t]*agent)|左边|左侧|"
    r"(?:main|parent|original)[ \t]*(?:thread|chat|session|agent|conversation))"
)
_ACTION = r"(?:转[达告发交给述]|告[诉知]|通知|提醒|同步|发[给到往送]|传[达给到]|反馈|汇报|带[回给到]|捎[给到]|分享|交给)"
_RELAY = re.compile(
    rf"(?:{_ACTION}[^，。！？\n]{{0,48}}|[让请]\s*(?:正在运行的|当前的)?){_MAIN}|"
    rf"(?:跟|和|对|向|给){_MAIN}[^。！？\n]{{0,20}}(?:说|讲|提|发|传|转|同步|汇报|反馈)|"
    rf"{_MAIN}[^。！？\n]{{0,18}}(?:转达|同步一下|发一下|说一声|说一下|讲一下|捎个信)|"
    rf"\b(?:tell|send|forward|share|let|ask|notify|pass|relay|inform|update)\b[^.!?\n]{{0,80}}{_MAIN}", re.I)
_NOT_REQUEST = re.compile(
    rf"(?:告诉我|告知我|通知我|跟我说|我想知道|我想问|可不可以不|能否不|不让|不该|有没有|需不需要)"
    rf"[^，,。！？\n]{{0,40}}{_MAIN}|"
    rf"(?:{_ACTION}{_MAIN}).{{0,12}}(?:了吗|了没|了嘛|没有|是什么意思|有用吗)|"
    rf"是[^，,。！？\n]{{0,24}}{_MAIN}还是|{_MAIN}[^，,。！？\n]{{0,20}}(?:怎么(?:说|写|办)|如何(?:说|写))|"
    rf"(?:不(?=把|将|向|给|跟|和|对|{_ACTION})|不要|不想|不必|不用|不许|(?<!能)不能|不需要|不打算|先不|暂不|别|没|未|禁止|暂缓|无需|等我|稍后再|之后再|"
    rf"是否|要不要|已经|刚才我|刚刚我|你已|我已|我会|我来)[^，,。！？\n]{{0,40}}{_MAIN}|"
    rf"(?:假如|如果|假设|比如|举例|示例|怎么|如何|能否解释|翻译|复述|什么意思|这句话|只是讨论|仅供讨论)"
    rf"[^。！？\n]{{0,60}}(?:{_ACTION}|{_MAIN})|"
    # A retraction can omit the recipient. Keep unrelated constraints such as
    # "不要发布" or "别发送邮件" in the forwarded request.
    rf"(?:先别|别|不用|不要|暂不|不必|禁止|不许)(?:真的?|实际|再|帮我|给[^，。\n]{{0,8}})?"
    rf"(?:{_ACTION}|发|转|说)?(?:了|吧|啊)?(?=[，,。！？\s]|$)|"
    r"\b(?:do not|don['’]t|never|if|example|how (?:would|do)|translate|already|whether|should (?:I|we)|"
    r"tell me|did you|have you)\b"
    r"[^.!?\n]{0,50}\b(?:tell|send|forward|ask|relay|notify|share|main|parent)\b", re.I)
_QUOTE = re.compile(
    r'(?m)^[ \t]*>[^\n]*|\x60{3}[\s\S]*?(?:\x60{3}|\Z)|\x60[^\x60\n]*(?:\x60|$)|'
    r'“[^”]*(?:”|\Z)|「[^」]*(?:」|\Z)|『[^』]*(?:』|\Z)|‘[^’]*(?:’|\Z)|"[^"\n]*(?:"|$)|'
    r"(?<![a-zA-Z])'[^'\n]*'(?![a-zA-Z])"
)


def authorized(text: str) -> bool:
    """Only the bound user input can authorize a relay. The model supplies no proof or recipient."""
    direct = _QUOTE.sub(" ", composer_text(text))
    return bool(_RELAY.search(direct) and not _NOT_REQUEST.search(direct))


def allow_relay_hint(user_text: str, suggestion: str, delivered: bool) -> bool:
    if COMPOSER_CREDENTIAL.search(suggestion):
        return False
    if not _RELAY.search(suggestion):
        return True
    return (not delivered and not _NOT_REQUEST.search(user_text) and not re.search(
        r"只(?:在这里|在侧聊|讨论|分析)|私下讨论|暂不转达|先别发|keep (?:it|this) private", user_text, re.I
    ) and authorized(suggestion))


def _refuse(reason: str) -> ToolResult:
    return ToolResult("未转达", reason, metadata={"should_end_turn": True, "side_chat_relay": {"state": "failed"}})


class SideChatRelay:
    """One request, one direct parent. A new turn may not inherit a stale send."""

    @classmethod
    def for_request(cls, side, message: str, request_id: str):
        # Never advertise the tool just because a previous turn mentioned it.
        direct = composer_text(message)
        return cls(side, direct, request_id) if authorized(direct) else None

    def __init__(self, side, message: str, request_id: str):
        self.side_id = side.id
        self.parent_id = side.parent_id
        self.owner = _session_owner_kwargs_from_session(side)
        self.task = ServerState.get_turn_task(self.parent_id)
        self.turn_id = _turn_id(self.parent_id) if self.task else ""
        self.message = message
        key = f"{side.id}\0{request_id or uuid.uuid4()}"
        self.key = "relay-" + hashlib.sha256(key.encode()).hexdigest()
        self.closed = False
        self.lock = asyncio.Lock()
        self.result = None

    async def __call__(self, args: RelayParameters, context: ToolContext) -> ToolResult:
        async with self.lock:
            if (self.closed or context.session_id != self.side_id
                    or ServerState.session_cancelled(self.side_id)
                    or (context.abort and context.abort.is_set())
                    or not authorized(self.message)):
                return _refuse("没有转达。请在侧聊中明确说明想告诉主线程的内容。")
            if self.result is None:
                try:
                    self.result = await self._send(args.summary.strip(), context)
                except ChatInputLimitError:
                    return _refuse("这条消息太长，未能转达。请缩短后再试。")
                except HTTPException as exc:
                    if exc.status_code == 429:
                        return _refuse("主线程有多条消息等待处理，这次没有转达。")
                    return _refuse("主线程已结束或暂时无法接收这条消息，没有转到下一轮。")
            return self.result

    async def _send(self, summary: str, context: ToolContext) -> ToolResult:
        from ._shared import _is_chat_session_busy
        from .chat_control_api import _guide_chat_v2
        from .desktop_inference import require_local_model

        side = await SessionManager.get(self.side_id, **self.owner)
        parent = await direct_side_parent(side)
        if not parent or parent.id != self.parent_id:
            return _refuse("当前侧聊或主会话已不可用，没有转达。")
        if self.task and not self.turn_id:
            # UI may already show "running" while the native planner is still
            # registering its turn. Never bind to a replacement task.
            deadline = asyncio.get_running_loop().time() + 6.0
            while (not _turn_id(parent.id) and ServerState.get_turn_task(parent.id) is self.task
                   and asyncio.get_running_loop().time() < deadline and not self.closed):
                await asyncio.sleep(0.15)
        await require_local_model(parent)
        if (self.closed or ServerState.session_cancelled(side.id) or (context.abort and context.abort.is_set())
                or side.id in _SESSION_DELETE_PENDING or parent.id in _SESSION_DELETE_PENDING):
            return _refuse("侧聊已停止，未转达。")
        if self.task is not ServerState.get_turn_task(parent.id):
            return _refuse("主线程的运行轮次已变化，没有将这条消息发到其他轮次。")
        original = composer_text(self.message)
        body = f"侧聊整理：{summary}\n\n用户原话：{original}"
        if not summary or COMPOSER_CREDENTIAL.search(body) or redact_telemetry_text(body, limit=len(body)) != body:
            return _refuse("转达内容为空或可能含有凭据。请去掉敏感信息后再转达。")
        validate_chat_message(body)
        # Automatic side titles contain the first private question verbatim.
        # An open tab can show its title, but it must not be copied to main history.
        title = side.title or ""
        if title.startswith("侧边聊天 · ") or COMPOSER_CREDENTIAL.search(title):
            title = ""
        source = {"session_id": side.id, "title": redact_telemetry_text(title)[:60] or "侧边聊天"}
        existing = next((m for history in (parent.messages, parent.display_messages)
                         for m in reversed(history) if m.id == self.key), None)
        if existing:
            if existing.content != body or (existing.metadata.get("side_chat_source") or {}).get("session_id") != side.id:
                return _refuse("此请求已处理，未重复转达。")
            previous = (existing.metadata.get("guidance") or {}).get("id")
            receipt = ({"state": "sent", "guidance_id": previous} if previous
                       else {"state": "saved", "message_id": existing.id})
            return ToolResult("转达主线程", "已转达过，未重复发送。", metadata={
                "should_end_turn": True, "side_chat_relay": receipt,
            })
        if self.task is not None:
            target = _turn_id(parent.id)
            if not target or self.turn_id and target != self.turn_id:
                return _refuse("主线程当前无法接入这条消息，没有转到下一轮。")
            accepted = await _guide_chat_v2(
                payload=ChatGuideRequest(session_id=parent.id, message=body, mode="steer",
                                         target_turn_id=target, client_request_id=self.key),
                persisted=parent, message=body, runtime=ServerState.sessions.get(parent.id),
                session_owner=self.owner, start_if_idle=False, side_chat_source=source,
            )
            if (accepted["target_turn_id"] != target or accepted["accepted_mode"] != "steer"
                    or accepted["guidance_status"] in {"failed", "cancelled", "superseded"}):
                return _refuse("这条消息没有在当前轮生效。")
            receipt = {"state": "sent", "guidance_id": accepted["guidance_id"]}
            text = "已转达主线程。"
        else:
            note = Message(id=self.key, role="user", content=body, metadata={"side_chat_source": source})

            def save(current):
                if (_is_chat_session_busy(current.id) or current.id in _SESSION_DELETE_PENDING
                        or SessionManager.is_archived_session(current)):
                    raise HTTPException(409)
                existing = next((m for m in current.messages if m.id == note.id), None)
                if existing:
                    return existing
                current.messages.append(note)
                current.last_active_at = time.time()
                return note

            lock = ServerState.get_session_lock(parent.id)
            if lock.locked():
                return _refuse("主会话状态正在变化，这次没有转达。")
            async with lock:
                saved = await SessionManager.mutate(parent.id, save, **self.owner)
                if not saved:
                    return _refuse("主会话已关闭，没有转达。")
                agent = ServerState.agents.get(parent.id)
                if agent and not any(m.id == saved.id for m in agent.messages):
                    agent.messages.append(saved)
            await ServerState.send_session_event(side.id, {
                "type": "side_chat_relay_saved", "parent_session_id": parent.id,
                "message": {"role": "user", "id": saved.id, "content": saved.content,
                            "created_at": saved.created_at, "metadata": {"side_chat_source": source}},
            })
            receipt = {"state": "saved", "message_id": saved.id}
            text = "已转达，内容已保存在主会话中。"
        return ToolResult("转达主线程", f"{text}\n\n{summary}",
                          metadata={"should_end_turn": True, "side_chat_relay": receipt})
