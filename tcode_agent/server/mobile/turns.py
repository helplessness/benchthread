"""Phone-originated, foreground-only chat on an already admitted desktop session."""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from contextlib import suppress
from dataclasses import asdict

from fastapi import HTTPException

from ...harness.turn.lifecycle import TurnLifecycle
from ...runtime import async_resume
from ...runtime.capacity import CapacityRejected, ExecutionCapacityController
from ...runtime.guidance import GuidanceMode, GuidanceSafePoint
from ...runtime.guidance_store import GuidanceSQLiteStore as Store, PHONE_FOREGROUND
from ...session.manager import SessionManager
from ...types import Message
from .. import session_activity
from .._shared import _bind_guidance_v2_to_agent, _ensure_session_guidance_drain_v2
from ..goal_mode import claim_ordinary_turn
from ..state import ServerState
from ..stream_activity import ReplyWait
from . import reply
from .access import require
from .workspace import result_version, selected, visible_text

log = logging.getLogger(__name__)
BUSY = "这个会话正在处理其他请求，请稍后再试"
STALE = "会话已有更新，请核对后再发送"
STALE_REPLY = "这次回复已经结束或发生变化，请核对当前会话"


def native_question(session, wait):
    """Match only the initial text model call on the active desktop socket.

    A reply id alone is not permission to steer a tool, a child session, a
    subsequent iteration or a model that needs separate desktop approval.
    """
    agent = wait.native_text_agent if wait else None
    if (agent is None or agent is not ServerState.agents.get(session.id)
            or getattr(agent, "_existing_session", None) is not session
            or not getattr(agent, "_guidance_port", None)
            or not ServerState.get_turn_task(session.id)
            or ServerState.session_cancelled(session.id)
            or reply.model_ref(session).startswith("site:")):
        return None
    engine = agent._engine
    if (getattr(engine, "_guidance_lease_phase", "") != "calling_llm"
            or any(getattr(engine, k, None) for k in ("_gui_plan", "_browser_loop", "_computer_loop"))):
        return None
    user = session.messages[-1] if session.messages else None
    if (user and user.role == "user" and user.id and agent.messages and agent.messages[-1].id == user.id
            and getattr(engine, "_active_guidance_turn_id", "") == "turn-" + user.id):
        return user
    return None


def editable_reply(gateway, session, device):
    """Use the same positive eligibility check for rendering and each action."""
    wait = ReplyWait.current(session)
    if not wait:
        return None
    turn = gateway.turns.get(session.id)
    if turn:
        if turn.first.model_choice and turn.first.device.id != device.id:
            return None
        if (turn.wait is not wait or (turn.resume and device.access not in ("continue", "agent"))
                or (turn.first.device.agent or device.agent) and turn.first.device.id != device.id):
            return None
        if turn.native is not wait:
            return wait
    return wait if native_question(session, wait) else None


class Conversation:
    """One foreground claim; all accepted text stays in SessionManager or Guidance v2."""

    def __init__(self, gateway, action):
        self.gateway = gateway
        self.first = action
        self.sid = action.sid
        self.owner = asdict(action.owner)
        self.run = PHONE_FOREGROUND + uuid.uuid4().hex
        self.admitted = asyncio.get_running_loop().create_future()
        self.task = self.wait = self.port = None
        self.resume = None
        self.used = False
        self.authority = {}
        self.contributors = set()
        self.preview = ""
        self.wake = asyncio.Event()
        self.native = None
        self.handoff_guidance = ""
        self.boundary = None
        self.allowed_in_turn = set()
        self.resources = {}
        self.agent = None

    def attach(self, session, wait):
        user = native_question(session, wait)
        require(user and not wait.followup, 409, STALE_REPLY)
        self.session = session
        self.ref = reply.model_ref(session)
        self.native = self.wait = wait
        self.port = wait.native_text_agent._guidance_port
        self.target = {"turn_id": "turn-" + user.id}
        self.desktop_owner = ServerState.get_turn_task(self.sid)
        self.gateway.turns[self.sid] = self
        self.task = wait.followup = asyncio.create_task(self.run_turns())

    def check(self, device=None):
        self.gateway.ready()
        for d in self.contributors | ({device} if device else set()):
            self.gateway.bindings.check(d)
            require(d.selection == self.first.device.selection and d.access in ("chat", "continue", "agent"))
        current_owner = self.desktop_owner if self.native and not self.native.released.is_set() else self.task
        require(ServerState.get_turn_task(self.sid) is current_owner and
                not ServerState.session_cancelled(self.sid), 409, STALE_REPLY)

    async def current(self):
        session = await self.gateway.reader.resolve(self.first.device.selection)
        self.check()
        require(reply.model_ref(session) == self.ref and session is self.session, 409, STALE)
        return session

    async def append(self, messages, *, expected=None, consume=False):
        def mutate(s):
            self.check()
            require(selected(s) == self.first.device.selection and not SessionManager.is_archived_session(s)
                    and session_activity._eligible(s)
                    and reply.model_ref(s) == self.ref
                    and (expected is None or s.current_revision == expected), 409, STALE)
            if self.resume:
                self.check_result(s)
            if self.resources:
                from .._shared import _merge_resource_context
                context = _merge_resource_context((s.metadata or {}).get("resource_context"), self.resources)
                s.metadata = {**s.metadata, "resource_context": context}
            s.messages.extend(messages)
            if self.first.device.agent and s.title in ("", "New Chat") and messages and messages[0].role == "user":
                s.title = messages[0].content[:72]
            s.last_active_at = time.time()
            return s

        async with self.gateway.writes:
            if consume:
                await async_resume.commit_resume(self.resume, session_id=self.sid, **self.owner, with_reply=mutate)
                self.used = True
                live = self.session
            else:
                live = await SessionManager.mutate(self.sid, mutate, isolate=True, **self.owner)
        require(live is self.session, 409, STALE)
        self.resources = {}
        if self.agent:
            self.agent.messages = list(live.messages)
        self.publish(live)

    def publish(self, live):
        # Refresh only this session's existing projection. Never install the
        # narrow provider, stream or permissions as the desktop's next Agent.
        runtime = ServerState.sessions.get(self.sid)
        if runtime is not None and session_activity._eligible(live):
            runtime["messages"] = list(live.messages)
            cached = ServerState.agents.get(self.sid)
            if cached and getattr(cached, "_existing_session", None) is live:
                cached.messages = list(live.messages)
        self.gateway.changed(self.sid, committed=True)

    async def commit_agent(self, user):
        # The harness checkpoints calls as it runs. Merge its final projection
        # by ID so a job delivery during this turn is never lost or duplicated.
        messages = self.agent.messages
        start = next((i for i, m in enumerate(messages) if m.id == user.id), None)
        require(start is not None and any(m.role == "assistant" for m in messages[start+1:]),
                409, "没有收到完整回复")

        def apply(live):
            self.check()
            require(selected(live) == self.first.device.selection and session_activity._eligible(live)
                    and not SessionManager.is_archived_session(live), 409, STALE)
            seen = {m.id for m in live.messages}
            live.messages.extend(m for m in messages[start:] if m.id not in seen)
            live.last_active_at = time.time()
            return live

        async with self.gateway.writes:
            if self.resume:
                await async_resume.commit_resume(self.resume, session_id=self.sid, **self.owner, with_reply=apply)
                self.used = True
            else:
                await SessionManager.mutate(self.sid, apply, isolate=True, **self.owner)
        self.publish(self.session)

    async def pause(self, paused):
        boundary = self.boundary
        require(boundary and not boundary.closed, 409, STALE_REPLY)
        boundary.check()
        if paused:
            boundary.running.clear()
        else:
            if boundary.control_used:
                boundary.check_computer()
            boundary.running.set()
        self.gateway.changed(self.sid)
        return {"paused": paused}

    def check_result(self, session):
        require(result_version(session, self.first.task) == self.first.version, 409,
                "任务结果已变化，请核对原任务")

    async def verify(self):
        session = await self.current()
        if self.first.model_choice:
            from .official_chat import resolve
            await resolve(self.first)
        else:
            await reply.require_local_model(session)
        self.check()
        require(reply.model_ref(session) == self.ref, 409, STALE)
        if self.resume:
            await self.gateway.reader.check_result(self.first)
            self.check_result(self.session)
            self.check()

    def public(self, device):
        return {"preview": visible_text(self.preview),
                **(self.boundary.public() if self.boundary and self.first.device.id == device.id else {}),
                "queued": sum(kind == "queue" and d.id == device.id for d, kind in self.authority.values())}

    async def guide(self, action):
        require(not self.first.model_choice, 409, "本轮暂不支持追加")
        self.check(action.device)
        require(self.wait and self.wait.id == action.reply and ReplyWait.current(self.session) is self.wait,
                409, STALE_REPLY)
        mode = GuidanceMode(action.kind)
        native = self.native is self.wait
        if native:
            require(native_question(self.session, self.wait), 409, STALE_REPLY)
        self.authority[action.request] = (action.device, action.kind)
        try:
            item, duplicate = await asyncio.to_thread(
                Store.accept, session_id=self.sid, owner=self.port.owner, workdir=self.port.workdir,
                client_request_id=action.request, target_turn_id=self.target["turn_id"],
                expected_queue_turn=self.target["turn_id"], mode=mode, message=action.text,
                file_refs=[], output_format=None, outcome_contract=None, descendant_policy="preserve",
                supersedes_guidance_id="", received_phase="calling_llm", source_run_id=self.run,
                apply_policy="next_safe_point", require_active_steer=True, classify_steer=False)
            require(not duplicate, 409, "这条消息已有记录，请核对原会话")
            if native and mode == GuidanceMode.STEER:
                # The store has fenced the original turn against completion and
                # privileged consumption. Only the exact live text wait may yield.
                if not (native_question(self.session, self.wait)
                        and ReplyWait.stop(self.session, action.reply)):
                    await asyncio.to_thread(Store.expire_site_foreground, workdir=self.port.workdir,
                                            run_id=self.run, phone_only=True, requests=[action.request])
                    raise HTTPException(409, STALE_REPLY)
                self.handoff_guidance = item.id
                self.wait.handed_over = True
        except Exception:
            self.authority.pop(action.request, None)
            raise
        if mode == GuidanceMode.STEER:
            self.wake.set()
        self.gateway.changed(self.sid)

    def grant(self, item):
        # The store owns sequence and payload. Only the live grant is kept in
        # memory. A lost execution context cannot authorize a later replay.
        d, kind = self.authority.pop(item.client_request_id, (None, ""))
        require(d and self.run == item.source_run_id and kind == item.mode.value, 409, STALE_REPLY)
        self.check(d)
        return d

    @staticmethod
    def message(device, kind, text, request, mid, item=None):
        meta = {"phone_action": kind, "phone_device": device.id, "phone_scope": device.access,
                "native_chat_request_id": request, "source_runtime_id": "tcode-native"}
        if item:
            meta["guidance"] = {"id": item.id, "mode": kind, "sequence": item.sequence,
                                "target_turn_id": item.target_turn_id}
        return Message("user", text, id=mid, metadata=meta)

    async def merge(self):
        added = []
        items = await self.port.claim_for_turn(**self.target, safe_point=GuidanceSafePoint.BEFORE_MODEL_CALL)
        for item in items:
            try:
                grant = self.grant(item)
            except HTTPException:
                await self.reject(item)
                continue
            self.contributors.add(grant)
            added.append(self.message(grant, "steer", item.message, item.client_request_id, str(uuid.uuid4()), item))
        if added:
            ids = {msg.metadata["guidance"]["id"] for msg in added}
            applying = await self.port.mark_applying(items=[item for item in items if item.id in ids])
            require(len(applying) == len(added), 409, STALE_REPLY)
            await self.verify()
            await self.append(added)
            await self.port.mark_applied(items=applying, effect="replanned")
        return bool(added)

    async def reject(self, item):
        await self.port.mark_failed(item=item, failure_code="expired_turn_unapplied",
                                    failure_detail="授权已失效，请核对会话后再决定是否发送")

    async def next_queued(self):
        while True:
            mid = str(uuid.uuid4())
            item = await asyncio.to_thread(
                Store.claim_next_queue, session_id=self.sid, owner_id=self.run, new_turn_id="turn-" + mid,
                foreground_run=self.run, owner=self.port.owner, workdir=self.port.workdir)
            if not item:
                return None
            self.contributors.clear()
            try:
                grant = self.grant(item)
            except HTTPException:
                await self.reject(item)
                continue
            self.contributors.add(grant)
            await self.current()
            applying = await self.port.mark_applying(items=[item])
            msg = self.message(grant, "queue", item.message, item.client_request_id, mid, item)
            await self.append([msg])
            await self.port.mark_applied(items=applying, effect="started_next_turn")
            return msg

    async def generate(self, user, *, taking_over=False):
        async def delta(text):
            self.check()
            # Only the normal provider's public text channel. Never include
            # thoughts, stream metadata, receipts or tool arguments.
            if len(self.preview) < 12000:
                self.preview += text[:12000]
                self.gateway.changed(self.sid)

        while True:
            self.wake.clear()
            self.preview = ""
            merged = await self.merge()
            if taking_over:
                require(merged, 409, STALE_REPLY)
                taking_over = False
            await self.verify()
            answer = asyncio.create_task(reply.respond(
                self.agent, self.session, self.target["turn_id"], self.request_id,
                self.resume, self.verify, delta))
            interrupt = asyncio.create_task(self.wake.wait())
            try:
                done, _ = await asyncio.wait((interrupt, answer), return_when=asyncio.FIRST_COMPLETED)
                if interrupt in done and not answer.done():
                    # Take the next safe point in this very turn. This is not
                    # another user submission, nor a queue fallback.
                    continue
                text = answer.result()
                if not self.wake.is_set() and await self.port.fence_completion(**self.target) == "fenced":
                    return text
            finally:
                for task in (interrupt, answer):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(interrupt, answer, return_exceptions=True)

    async def respond(self, user, *, taking_over=False):
        self.request_id = self.first.request if taking_over else user.metadata["native_chat_request_id"]
        self.target = dict(session_id=self.sid, turn_id="turn-" + user.id,
                           owner_id=self.agent._guidance_owner_id)
        if self.first.device.agent:
            from .agent_turn import respond
            return await respond(self, user, handoff=self.handoff_guidance if taking_over else "")
        engine = self.agent._engine
        async with TurnLifecycle(engine) as lease:
            await self.port.register_turn_owner(**self.target, phase="calling_llm")
            engine._active_guidance_turn_id = self.target["turn_id"]
            lease.bind(self.target["turn_id"])
            self.wait = wait = ReplyWait(self.session)
            generation = asyncio.create_task(self.generate(user, taking_over=taking_over))
            self.gateway.changed(self.sid)
            try:
                text = await wait.next(generation, 600)
            except asyncio.CancelledError:
                if not wait.stopped or self.task.cancelling():
                    raise
                return "stopped"
            finally:
                self.wait = None
                self.preview = ""
                if not generation.done():
                    generation.cancel()
                await asyncio.gather(generation, return_exceptions=True)
            await self.verify()
            message = Message("assistant", text, id=str(uuid.uuid4()), parent_id=user.id, finish="stop",
                              metadata={"native_chat_request_id": self.request_id,
                                        "phone_action": "reply"})
            await self.append([message], consume=bool(self.resume))
            return "completed"

    async def admit(self):
        action = self.first
        self.contributors.add(action.device)
        s = await self.current()
        require(s.current_revision == action.revision, 409, STALE)
        if action.task:
            summary = await self.gateway.reader.check_result(action)
            s = await self.current()
            self.check_result(s)
            require(s.current_revision == action.revision, 409, STALE)
            try:
                self.resume = async_resume.claim_resume(s, action.task, action.request)
                self.resume["phone_summary"] = summary
            except ValueError:
                raise HTTPException(409, "任务已被领取或结果尚未核实，请核对后再继续") from None
        additions = ""
        images = []
        if action.files:
            from .files import attachments
            self.resources, additions, images = await attachments(self, action.files)
        async with self.gateway.writes:
            self.check()
            self.gateway.check_current(action.device)
            mid = await action.record("reserve")
        await self.verify()
        text = f"继续异步任务 {action.task}。" if action.task else action.text
        message = self.message(action.device, action.kind, text + additions, action.request, mid)
        message.input_images = images
        await self.append([message], expected=action.revision)
        receipt = await action.record()
        require(receipt and receipt["message"] == mid, 503, "消息正在核实，请保留原请求")
        self.admitted.set_result(receipt)
        return message

    def release_resume(self):
        if self.resume:
            scope, self.resume = self.resume, None
            async_resume.finish_resume(scope, completed=self.used)

    async def run_turns(self):
        action = self.first
        claimed = False
        capacity = agent = None
        try:
            if self.native:
                # Never wait inside the native socket and never hold two owners
                # concurrently. Ordinary desktop queue drain follows this run.
                await self.native.released.wait()
                self.wait = None
                async with self.gateway.writes:
                    if not self.authority or ServerState.session_cancelled(self.sid):
                        return
                    self.gateway.ready()
            session = await self.gateway.reader.resolve(action.device.selection)
            if self.native:
                require(session is self.session and reply.model_ref(session) == self.ref, 409, STALE)
            else:
                self.gateway.bindings.check(action.device)
            require(not ServerState.is_running(self.sid) and not ServerState.get_guidance_task(self.sid)
                    and not session_activity._workflow_background_task_active(self.sid, prune=False), 409, BUSY)
            status = await claim_ordinary_turn(self.sid, self.owner, action.request, self.task)
            require(status == "accepted", 409,
                    "请先在电脑上暂停目标模式" if status == "goal_mode_active" else BUSY)
            claimed = True
            capacity = await ExecutionCapacityController.current().acquire(
                kind="chat", tenant_id=session.tenant_id, user_id=session.user_id,
                session_id=self.sid, request_id=action.request)
            ServerState.clear_session_cancelled(self.sid)
            self.session = session
            self.ref = reply.model_ref(session)
            self.check(None if self.native else action.device)
            if action.model_choice:
                from . import official_chat
                outcome = await official_chat.run(self)
                await action.record("settle", outcome)
                return
            agent = self.agent = await reply.open_agent(session, **({"device": action.device} if action.device.agent else {}))
            _bind_guidance_v2_to_agent(agent, session, foreground=True)
            agent._guidance_owner_id = self.run
            self.port = agent._guidance_port
            taking_over = bool(self.native and self.native.handed_over)
            if taking_over:
                if action.device.agent:
                    require(self.handoff_guidance and self.authority, 409, STALE_REPLY)
                    self.contributors.add(action.device)
                    self.check(action.device)
                user = session.messages[-1] if session.messages else None
                require(user and user.role == "user" and "turn-" + user.id == self.target["turn_id"], 409, STALE)
            else:
                user = await self.next_queued() if self.native else await self.admit()
            while user:
                token = async_resume.active_resume.set(self.resume)
                try:
                    outcome = await self.respond(user, taking_over=taking_over)
                finally:
                    async_resume.active_resume.reset(token)
                    self.release_resume()
                taking_over = False
                if not self.native and user.id == self.admitted.result()["message"]:
                    await action.record("settle", outcome)
                user = await self.next_queued()
        except BaseException as exc:
            if not self.native and not self.admitted.done():
                if isinstance(exc, CapacityRejected):
                    exc = HTTPException(429, "电脑正忙，稍后再试")
                if isinstance(exc, HTTPException):
                    return exc
            else:
                self.gateway.notice(action.device, "回复中断，请查看电脑上的记录。没有自动重发。")
                if not self.native:
                    with suppress(Exception):
                        await action.record("settle", "failed")
            if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt, SystemExit)):
                raise
            if not isinstance(exc, HTTPException):
                log.warning("Phone turn ended early (%s)", type(exc).__name__)
        finally:
            try:
                self.release_resume()
                if self.port:
                    await asyncio.to_thread(Store.expire_site_foreground, workdir=self.port.workdir,
                                            run_id=self.run, phone_only=True)
                if agent:
                    await reply.close_provider(agent.provider)
            finally:
                if capacity:
                    capacity.release()
                if claimed:
                    ServerState.finish_chat_turn(self.sid, self.task)
                try:
                    if self.port and (claimed or (self.native and self.native.released.is_set())):
                        # An empty drainer also owns the session temporarily.
                        # Do not make immediate retries race a phantom turn.
                        counts = await asyncio.to_thread(
                            Store.pending_counts, session_id=self.sid, owner=self.port.owner,
                            workdir=self.port.workdir, background_only=True)
                        if counts["pending_queue_count"] or counts["pending_restart_turn_count"]:
                            _ensure_session_guidance_drain_v2(self.sid)
                finally:
                    if self.gateway.turns.get(self.sid) is self:
                        self.gateway.turns.pop(self.sid)
                    self.gateway.changed(self.sid, committed=True)
