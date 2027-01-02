"""Helpers for detecting genuinely idle agent streams.

The websocket message iterator is only one of several activity channels.  Tool
progress and subagent lifecycle events are emitted out-of-band, so a watchdog
must observe all of them instead of treating a quiet message iterator as a
stalled turn.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from contextlib import contextmanager
from collections.abc import AsyncIterator, Callable
from typing import Any, Optional


class ReplyWait:
    """Offer a one-turn stop only while this socket is waiting for its own stream.

    Interrupt the shield, never the socket task or a session-wide worker. The
    socket's existing cancellation handler reaps the iterator before moving on.
    """

    _waiting: dict[tuple, ReplyWait] = {}

    @staticmethod
    def _scope(session):
        return (session.tenant_id, session.user_id, session.workspace_id,
                (session.metadata or {}).get("workspace_generation"), session.id, session.created_at)

    def __init__(self, session, *, native_text_agent=None):
        self.scope = self._scope(session) if session is not None else None
        self.id = uuid.uuid4().hex
        self.stopped = False
        self.native_text_agent = native_text_agent
        self.followup = None
        self.handed_over = False
        self.released = asyncio.Event()

    def release(self) -> bool:
        """Wake an admitted foreground follow-up *after* releasing stream, tools and turn."""
        self.released.set()
        return self.followup is not None and not self.followup.done()

    @classmethod
    def current(cls, session):
        wait = cls._waiting.get(cls._scope(session)) if session is not None else None
        if wait and not wait.shield.done() and not wait.item.done() and not wait.stopped:
            return wait
        return None

    @classmethod
    def stop(cls, session, observed: str) -> bool:
        wait = cls.current(session)
        if not wait or wait.id != observed or wait.shield.get_loop() is not asyncio.get_running_loop():
            return False
        wait.stopped = wait.shield.cancel()
        return wait.stopped

    async def next(self, item, timeout):
        self.item = item
        self.shield = asyncio.shield(item)
        if self.scope:
            self._waiting[self.scope] = self
        try:
            return await asyncio.wait_for(self.shield, timeout=timeout)
        finally:
            if self._waiting.get(self.scope) is self:
                del self._waiting[self.scope]


class StreamActivityTracker:
    """Track the most recent meaningful activity for one agent turn."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self.started_at = clock()
        self.last_activity_at = self.started_at
        self.last_activity_kind = "turn_started"
        self._computer_deadlines: dict[object, float] = {}
        self._waiting = 0
        self._wait_started = self.started_at

    @contextmanager
    def wait_for_user(self):
        # Concurrent question cards share one interval of human, not model, time.
        if not self._waiting:
            self._wait_started = self._clock()
        self._waiting += 1
        try:
            yield
        finally:
            self._waiting -= 1
            if not self._waiting:
                self.started_at += self._clock() - self._wait_started
                self.touch("user_wait_finished")

    @contextmanager
    def wait_for_computer(self, seconds: float):
        # A broker response or local observation owns this bounded wait.
        # Wall time still counts against the overall turn deadline.
        token = object()
        self._computer_deadlines[token] = self._clock() + seconds
        try:
            yield
        finally:
            del self._computer_deadlines[token]
            self.touch("computer_wait_finished")

    def touch(self, kind: str) -> None:
        self.last_activity_at = self._clock()
        self.last_activity_kind = str(kind or "activity").strip() or "activity"

    def idle_seconds(self) -> float:
        now = self._clock()
        if self._waiting or any(now < end for end in self._computer_deadlines.values()):
            return 0.0
        return max(0.0, now - self.last_activity_at)

    def elapsed_seconds(self) -> float:
        now = self._wait_started if self._waiting else self._clock()
        return max(0.0, now - self.started_at)


async def cancel_pending_stream_item(
    task: Optional[asyncio.Task],
    stream_iter: AsyncIterator[Any],
) -> None:
    """Cancel and reap a pending ``__anext__`` call, then close its iterator."""

    if task is not None:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    close = getattr(stream_iter, "aclose", None)
    if callable(close):
        try:
            await close()
        except (asyncio.CancelledError, RuntimeError):
            # A cancelled generator may already be closed, or still be unwinding.
            pass

