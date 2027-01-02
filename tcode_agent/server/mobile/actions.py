"""Admission to a desktop turn. No operation accepts a session, model, tool or path from the phone."""
from __future__ import annotations

import asyncio

from fastapi import HTTPException

from ...runtime.guidance import GuidanceQueueFull, GuidanceStaleTurn
from ...runtime.guidance_store import GuidanceSQLiteStore
from .._shared import _guidance_store_workdir
from ..stream_activity import ReplyWait
from .access import require
from .receipts import Action
from .turns import BUSY, STALE_REPLY, Conversation, editable_reply


class Actions:
    def __init__(self, gateway):
        self.gateway = gateway
        self.locks = gateway.admission.selections

    async def prepare(self):
        if self.gateway.admission.prepared:
            return
        async with self.gateway.writes:
            if not self.gateway.admission.prepared:
                await asyncio.to_thread(GuidanceSQLiteStore.expire_site_foreground,
                                        workdir=_guidance_store_workdir(), run_id=None, phone_only=True)
                self.gateway.admission.prepared = True

    async def dispatch(self, device, kind, data):
        gateway = self.gateway
        action = Action.parse(gateway.reader, device, kind, data)
        async with self.locks.setdefault(device.selection, asyncio.Lock()):
            session = await gateway.reader.resolve(device.selection)
            previous = await action.record()
            gateway.ready()
            gateway.bindings.check(device)
            if previous:
                return previous
            if kind == "receipt":
                return dict(request=data["request"], status="unknown")
            await self.prepare()
            gateway.ready()
            gateway.bindings.check(device)
            if kind in ("send", "continue"):
                require(session.id not in gateway.turns, 409, BUSY)
                turn = gateway.turns[session.id] = Conversation(gateway, action)
                gateway.notice(device, "")
                turn.task = asyncio.create_task(turn.run_turns())
                # A lost HTTP request must not cancel a durable chat. Success
                # returns as soon as the message is saved. A refusal, however,
                # is final only once the previous claim has actually released.
                await asyncio.wait((turn.admitted, turn.task), return_when=asyncio.FIRST_COMPLETED)
                if turn.admitted.done():
                    return turn.admitted.result()
                if not turn.task.cancelled() and isinstance(turn.task.result(), HTTPException):
                    raise turn.task.result()
                raise HTTPException(503, "未能确认发送，请核对电脑上的会话")

            wait = editable_reply(gateway, session, device)
            require(wait and wait.id == action.reply, 409, STALE_REPLY)
            await action.record("reserve")
            try:
                session = await gateway.reader.resolve(device.selection)
                gateway.ready()
                gateway.bindings.check(device)
                if kind == "stop":
                    require(editable_reply(gateway, session, device) is wait, 409, STALE_REPLY)
                    require(ReplyWait.stop(session, action.reply), 409, STALE_REPLY)
                    await action.record("settle", "stopping")
                else:
                    async with gateway.writes:
                        gateway.ready()
                        gateway.bindings.check(device)
                        require(editable_reply(gateway, session, device) is wait, 409, STALE_REPLY)
                        turn = gateway.turns.get(action.sid)
                        if not turn:
                            turn = Conversation(gateway, action)
                            turn.attach(session, wait)
                        await turn.guide(action)
            except (HTTPException, GuidanceStaleTurn, GuidanceQueueFull) as exc:
                await action.record("settle", "rejected")
                if isinstance(exc, GuidanceQueueFull):
                    raise HTTPException(409, "队列已满，请稍后再试") from None
                if isinstance(exc, GuidanceStaleTurn):
                    raise HTTPException(409, STALE_REPLY) from None
                raise
            return await action.record()

    async def withdraw(self, device_id):
        for turn in list(self.gateway.turns.values()):
            expired = [req for req, (device, _) in turn.authority.items() if device.id == device_id]
            if any(d.id == device_id for d in turn.contributors) and turn.wait:
                ReplyWait.stop(turn.session, turn.wait.id)
            if expired:
                for request in expired:
                    turn.authority.pop(request, None)
                await asyncio.to_thread(GuidanceSQLiteStore.expire_site_foreground,
                                        workdir=turn.port.workdir, run_id=turn.run, phone_only=True,
                                        requests=expired)
                self.gateway.changed(turn.sid)

    async def close(self):
        # A transport disconnect is deliberately not a shutdown.
        pending = list(self.gateway.turns.values())
        tasks = [turn.task for turn in pending if turn.task and not turn.task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        # Cancelling before the first coroutine step skips its finally block.
        for turn in pending:
            if self.gateway.turns.get(turn.sid) is turn:
                self.gateway.turns.pop(turn.sid)
