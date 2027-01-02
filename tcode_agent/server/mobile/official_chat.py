"""Continue a paired desktop turn. A phone cannot nominate a recipient or a payer."""
from __future__ import annotations

import asyncio
import time
import uuid

from fastapi import HTTPException

from ...providers import site
from ...types import Message
from .. import desktop_inference as desktop
from ..inference_sources import Selection, assemble, conversation_scope, independent
from ..remote_agent import RemoteAgent, assistant_context
from ..stream_activity import ReplyWait
from ..workdirs import WorkspaceContext
from .access import digest, require

CHANGED = "电脑上的模型或权益已变化，请刷新后核对。"


def binding(device, epoch, target):
    return digest(f"{device.id}:{device.focus}:{epoch}:{conversation_scope(target)}")


async def describe(gateway, session, device):
    if not site.available():
        return None
    owner = WorkspaceContext(session.tenant_id, session.user_id, session.workspace_id)
    epoch, target = await desktop.current_choice(owner, session.id)
    if not desktop.managed(target):
        return None
    choice = binding(device, epoch, target)
    saved = gateway.model_views.get(device.id)
    if saved and saved[0] == choice and time.monotonic() < saved[1]:
        return saved[2]
    # This is a display cache only. No model call relies on the cached percentage.
    try:
        groups = await asyncio.wait_for(site.call("models"), 5)
        fresh, quota = next(((m, g.get("balance")) for g in groups for m in g["models"]
                             if m["ref"] == target["ref"]), (None, None))
    except (site.InferenceError, TimeoutError):
        fresh, quota = None, None
    mark = (fresh or target)["catalog"]
    result = dict(name=mark["label"], payer=mark["payer"], available=bool(fresh), choice=choice)
    if quota:
        result.update(percent=quota["percent"], low=quota["low"])
    ttl = 1 if not fresh or (quota or {}).get("settling") else 12
    gateway.model_views[device.id] = choice, time.monotonic() + ttl, result
    return result


async def resolve(action):
    require(site.available() and action.kind == "send" and not action.files, 409, CHANGED)
    epoch, target = await desktop.current_choice(action.owner, action.sid)
    require(desktop.managed(target) and binding(action.device, epoch, target) == action.model_choice,
            409, CHANGED)
    return target


async def run(turn):
    action, session, device = turn.first, turn.session, turn.first.device
    target = await resolve(action)
    try:
        await site.call("check", target=target)
    except site.InferenceError as exc:
        raise HTTPException(409, CHANGED) from exc
    # Text-only grants never authorize resource retrieval. Files, reports,
    # computer control, screens and approvals cannot ride on this selection.
    sources = bool(device.agent and device.options.scope in ("workspace", "all")
                   and target["tools"] and independent(session))
    selection = Selection(text=action.text, files=[], history=[], reports=False,
                          agent=True, conversation=True, sources=sources)
    rid = digest("phone-model:" + device.id + ":" + action.request + ":" + action.signature)[:32]
    body, _ = await asyncio.to_thread(assemble, selection, session, action.owner, rid, target)
    user = await turn.admit()

    async def delta(text):
        turn.check()
        if len(turn.preview) < 12000:
            turn.preview = (turn.preview + text)[:12000]
            turn.gateway.changed(turn.sid)

    await turn.verify()
    agent = RemoteAgent(session, user, target, body, guard=turn.verify, delta=delta)
    turn.wait = wait = ReplyWait(session)
    generation = asyncio.create_task(agent.respond())
    turn.gateway.changed(turn.sid)
    try:
        text = await wait.next(generation, 600)
        await turn.verify()
        message = Message("assistant", text, id=str(uuid.uuid4()), parent_id=user.id, finish="stop",
                          metadata={"native_chat_request_id": action.request, "phone_action": "reply",
                                    **assistant_context(target, body, selection, used_sources=agent.used_sources)})
        await turn.append([message])
        return "completed"
    except asyncio.CancelledError:
        if not wait.stopped or turn.task.cancelling():
            raise
        return "stopped"
    finally:
        turn.gateway.model_views.pop(device.id, None)
        turn.wait = None
        turn.preview = ""
        if not generation.done():
            generation.cancel()
        await asyncio.gather(generation, return_exceptions=True)
