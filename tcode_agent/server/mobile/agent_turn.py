"""Run a paired instruction through the ordinary native Agent and guidance lifecycle."""
from __future__ import annotations

import asyncio
import hashlib
import os
import stat
from contextlib import aclosing
from dataclasses import replace
from functools import partial
from pathlib import Path

from ...agent.agent import Agent
from ...runtime import async_resume, computer
from ..desktop_permissions import request_user_approval, turn_permissions
from ..state import ServerState
from ..stream_activity import ReplyWait, StreamActivityTracker
from .access import require
from .approvals import PROJECT_TOOLS
from .workspace import visible_text


def desktop_agent(session, provider, device):
    """Use a turn-local instance to keep device permissions off the desktop's cached agent."""
    agent = Agent.create(session.agent_name or "build", provider, session.id, session.workdir,
                         existing_session=session)
    scope = (*PROJECT_TOOLS, "mcp_*", "capability_catalog", "inspect_file",
             "task_graph_read", "evidence_search", "wiki_search", "wiki_read", "ontology_search")
    if device.options.computer:
        scope += tuple(computer.COMPUTER_TOOL_IDS)
    info = agent.agent_info
    agent.agent_info = replace(info, tool_scopes=(*info.tool_scopes, scope))
    for key in ("reasoning_effort", "scheduler_mode", "execution_profile"):
        if value := (session.metadata or {}).get(key):
            getattr(agent, "set_" + key)(value)
    agent.set_use_swarms(False)
    return agent


async def control_status(gateway, device):
    require(device.agent and device.options.computer)
    session = await gateway.reader.resolve(device.selection)
    if gateway.bindings.locked:
        return "locked"
    if (session.agent_name or "build") != "build":
        return "mode"
    client = computer.computer_broker_client()
    if client is not None:
        try:
            status = await asyncio.wait_for(client.request("status", {
                "task_id": session.id, "phone_support": True
            }, timeout=2), timeout=3)
            result = (status.get("result") or {}).get("state")
            if status.get("status") == "completed_known" and result in (
                    "disabled", "ready", "locked", "permission"):
                return result
        except (asyncio.TimeoutError, OSError, computer.ComputerBrokerError):
            pass
    return "unavailable"


class AgentBoundary:
    """A single computer and tool authority, never shared between queued instructions."""
    def __init__(self, turn, *, handoff=""):
        self.turn = turn
        self.handoff = handoff
        self.device = turn.first.device
        self.running = asyncio.Event()
        self.running.set()
        self.closed = self.control_used = False
        self.step = ""
        self.steps = []
        self.seen = set()
        self.frame = None

    def changed(self):
        self.turn.gateway.changed(self.turn.sid)

    def check(self):
        require(not self.closed and self.turn.boundary is self and not self.turn.wait.stopped, 409)
        self.turn.check(self.device)

    async def checkpoint(self):
        self.check()
        await self.running.wait()
        await self.turn.verify()
        self.check()

    async def before_dispatch(self):
        await self.checkpoint()
        # Never restart the old desktop instruction if phone steering was
        # withdrawn or did not reach this exact turn at its safe point.
        if self.handoff:
            require(any((m.metadata.get("guidance") or {}).get("id") == self.handoff
                        for m in self.turn.agent.messages if m.role == "user" and m.metadata),
                    409, "追加指令未生效，请核对会话")
            self.handoff = ""

    async def before_tool(self, call):
        await self.before_dispatch()
        name = call.tool_name
        require(self.turn.agent.agent_info.permits_tool_name(name), 403, "此操作仅限电脑端")
        if computer.is_computer_tool(name):
            self.check_computer()
        if call.call_id not in self.seen:
            self.seen.add(call.call_id)
            self.step = name[:120]
            self.steps = (self.steps + [self.step])[-12:]
            self.changed()

    def check_computer(self):
        self.check()
        require(self.device.options.computer and not self.turn.gateway.bindings.locked
                and not self.turn.resume, 403, "电脑未解锁或未授权")

    async def prepare_command(self, operation, payload):
        self.check_computer()
        await self.running.wait()
        self.check_computer()
        intent = payload.get("task_intent")
        require(payload.get("task_id") == self.turn.sid, 403)
        # No foreground activation or host-wide revoke from a phone turn.
        require(operation not in ("activate_app", "release_control"), 403)
        self.control_used = True
        if operation == "status":
            return {"task_id": self.turn.sid, "phone_turn": self.turn.target["turn_id"]}
        if operation in ("query_action", "end_task", "window_signal"):
            return payload
        require(isinstance(intent, dict) and intent.get("turn_id") == self.turn.target["turn_id"]
                and payload.get("delivery_mode", "background") == "background", 403)
        return {**payload, "task_intent": {**intent, "phone": self.device.label,
                                          "phone_preview": self.device.options.screen}}

    def observed(self, response, root):
        self.frame = None
        if not self.device.options.screen or response.get("status") != "completed_known":
            return
        image = (response.get("result") or {}).get("model_image")
        if not image or not image.get("path") or not image.get("sha256"):
            return
        path = Path(image["path"])
        if path.parent != Path(root) or path.resolve().parent != Path(root).resolve():
            return
        self.frame = (path, image["sha256"])
        self.changed()

    async def waiting_for_window(self):
        """Expose only a pending decision for this phone turn, never other host activity."""
        if not self.control_used or self.closed or self.turn.gateway.bindings.locked:
            return False
        client = computer.computer_broker_client()
        if not client:
            return False
        try:
            previous = self.frame
            status = await asyncio.wait_for(client.request("status", {
                "task_id": self.turn.sid, "phone_turn": self.turn.target["turn_id"]
            }, timeout=.6), timeout=.8)
            if previous and self.frame == previous and (status.get("result") or {}).get("frame") != previous[1]:
                self.frame = None
            return (not self.closed and status.get("status") == "completed_known"
                    and (status.get("result") or {}).get("waiting") is True)
        except (asyncio.TimeoutError, OSError, computer.ComputerBrokerError):
            return False

    async def preview(self):
        self.check_computer()
        client = computer.computer_broker_client()
        require(self.device.options.screen and self.frame and client, 409, "本次暂无可看的画面")
        path, expected = self.frame

        def read():
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
                st = os.fstat(stream.fileno())
                require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and 0 < st.st_size <= 10 * 1024 * 1024)
                data = stream.read(st.st_size)
                require(hashlib.sha256(data).hexdigest() == expected)
                return data

        # A desktop revocation can unlink the private capture between reads.
        try:
            raw = await asyncio.to_thread(read)
            check = await client.request("status", {"task_id": self.turn.sid,
                                         "phone_turn": self.turn.target["turn_id"]}, timeout=3)
        except (OSError, computer.ComputerBrokerError, asyncio.TimeoutError):
            check = {}
        self.check_computer()
        if (check.get("status") != "completed_known" or (check.get("result") or {}).get("frame") != expected
                or self.frame != (path, expected)):
            if self.frame == (path, expected):
                self.frame = None
                self.changed()
            require(False, 409, "画面已更新或授权已结束")
        return raw

    def public(self):
        return {"paused": not self.running.is_set(), "steps": self.steps, "step": self.step,
                "control": self.control_used, "hasFrame": bool(self.frame)}

    async def event(self, payload):
        if payload.get("type") in ("permission", "permission_closed"):
            self.turn.gateway.changed(self.turn.sid, committed=True)
        elif payload.get("type") == "agent_event":
            self.changed()

    async def run(self, user):
        turn = self.turn
        agent = turn.agent
        agent._phone_turn = self
        agent._active_client_request_id = turn.request_id
        # Bootstrap rehydrates an empty history, and will remove this admitted
        # message by ID before registering the same turn (also on a first send).
        agent.messages = [m for m in turn.session.messages if m.id != user.id]
        agent.set_next_user_message_context(metadata=dict(user.metadata), message_id=user.id)
        agent.set_session_resource_context((turn.session.metadata or {}).get("resource_context") or {})
        agent.set_next_user_input_images(getattr(user, "input_images", None))
        agent._next_computer_task_text = user.content if self.device.options.computer and not turn.resume else ""
        agent._computer_stream_wait = StreamActivityTracker().wait_for_computer
        agent._frontend_stream = True
        agent._always_allowed_tools.clear()
        agent._always_allowed_permission_patterns.clear()
        agent.set_agent_event_emitter(self.event)
        agent.set_permission_handler(partial(request_user_approval, turn.sid, send=self.event))
        permissions = turn_permissions(turn.session, send=self.event)
        require(permissions is not None)
        request = permissions.request

        async def review(reviewer, name, args, actor):
            await self.checkpoint()
            if (actor is agent and reviewer == "ask" and name in turn.allowed_in_turn
                    and not args.get("sandbox_escalation")):
                return "once"
            return await request(reviewer, name, args, actor)

        permissions.request = review
        agent.desktop_permissions = permissions
        origin = async_resume.active_origin.set(dict(session_id=turn.sid, request_id=turn.request_id,
                                                      request=user.content, message_id=user.id))
        token = computer.delegated_turn.set(self)
        try:
            await self.checkpoint()
            async with aclosing(agent.run_stream(user.content)) as responses:
                async for item in responses:
                    self.check()
                    if item.role == "assistant" and not item.tool_calls and item.content:
                        turn.preview = visible_text(item.content)[:12000]
                        self.step = ""
                    self.changed()
            await self.checkpoint()
            await turn.commit_agent(user)
        finally:
            computer.delegated_turn.reset(token)
            async_resume.active_origin.reset(origin)
            self.closed = True
            self.frame = None
            self.running.set()
            if self.control_used:
                await computer.finalize_computer_task(turn.sid, turn.request_id)


async def respond(turn, user, *, handoff=""):
    turn.wait = wait = ReplyWait(turn.session)
    turn.allowed_in_turn.clear()
    turn.boundary = boundary = AgentBoundary(turn, handoff=handoff)
    generation = asyncio.create_task(boundary.run(user))
    turn.gateway.changed(turn.sid)
    try:
        await wait.next(generation, 3600)
        return "completed"
    except asyncio.CancelledError:
        if not wait.stopped or turn.task.cancelling():
            raise
        return "stopped"
    finally:
        if not generation.done():
            generation.cancel()
        await asyncio.gather(generation, return_exceptions=True)
        turn.preview = ""
        turn.wait = turn.boundary = None
        turn.allowed_in_turn.clear()
        turn.gateway.changed(turn.sid, committed=True)
