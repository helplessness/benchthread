"""Own a single engine's turn resources until the outermost iterator closes."""

from __future__ import annotations

import asyncio
import logging
from contextlib import nullcontext
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..engine import AgentHarnessEngine

log = logging.getLogger(__name__)


class TurnLifecycle:
    def __init__(self, engine: AgentHarnessEngine):
        self.engine = engine
        agent = engine.agent
        self.port = getattr(agent, "_guidance_port", None)
        self.owner_id = str(getattr(agent, "_guidance_owner_id", "") or "")
        self.session_id = str(getattr(agent, "session_id", "") or "")
        self.turn_id = ""
        self.heartbeat: asyncio.Task | None = None
        self._writer = None

    def checkpoint_scope(self, session_id: str):
        if not session_id or session_id != self.session_id or not any(
            getattr(self.engine, key, None) is not None
            for key in ("_gui_plan", "_browser_loop", "_computer_loop")
        ):
            return nullcontext()
        if self._writer is None:
            from ...session.store_sqlite import CheckpointWriter

            self._writer = CheckpointWriter(session_id)
        return self._writer.bind()

    async def __aenter__(self):
        if getattr(self.engine, "_turn_lifecycle", None) is not None:
            raise RuntimeError("当前 Agent 的上一轮尚未结束。")
        self.engine._turn_lifecycle = self
        if self.port is not None and self.owner_id:
            self.heartbeat = asyncio.create_task(self._renew())
        return self

    def bind(self, turn_id: str) -> None:
        # Bootstrap knows the ID before the first model/tool await. Adapters
        # that supply their own turn can bind it at the first yield instead.
        if not self.turn_id:
            self.turn_id = turn_id

    async def _renew(self) -> None:
        while True:
            await asyncio.sleep(5)
            if not self.turn_id or self.turn_id != getattr(self.engine, "_active_guidance_turn_id", ""):
                continue
            try:
                await self.port.heartbeat_turn_owner(
                    session_id=self.session_id, turn_id=self.turn_id, owner_id=self.owner_id,
                    phase=str(getattr(self.engine, "_guidance_lease_phase", "preparing")),
                    stream_epoch=int(getattr(self.engine.agent, "_guidance_stream_epoch", 0) or 0),
                )
            except Exception:
                pass  # The store still verifies ownership at each commit.

    async def _release(self, resources, turn_id):
        if self.heartbeat is not None:
            self.heartbeat.cancel()
            await asyncio.gather(self.heartbeat, return_exceptions=True)
        first_error = None
        if self._writer is not None:
            try:
                await asyncio.to_thread(self._writer.close)
            except Exception as exc:
                log.warning("Turn checkpoint cleanup failed (%s)", type(exc).__name__)
                first_error = exc
        for label, resource in resources:
            if resource is None:
                continue
            try:
                await resource.close()
            except (Exception, asyncio.CancelledError) as exc:
                log.warning("Turn %s cleanup failed (%s)", label, type(exc).__name__)
                if first_error is None:
                    first_error = exc
        if self.port is not None and self.owner_id and turn_id:
            try:
                await self.port.clear_turn_owner(
                    session_id=self.session_id, turn_id=turn_id, owner_id=self.owner_id,
                )
            except (Exception, asyncio.CancelledError) as exc:
                log.warning("Turn lease cleanup failed (%s)", type(exc).__name__)
        return first_error

    async def __aexit__(self, exc_type, primary, traceback):
        engine = self.engine
        active = getattr(engine, "_active_guidance_turn_id", "")
        # Terminal persistence may already have cleared the exact owner.
        turn_id = (self.turn_id or active) if active else ""
        resources = []
        if not active or active == turn_id:
            engine._active_guidance_turn_id = ""
            engine._direct_tool_retries = None
            engine.agent._improvement = None
            engine._browser_vision_cache = {}
            engine._image_observations = None
            for host, attr in (
                (engine, "_gui_plan"), (engine.agent, "_computer_turn_vision"),
                (engine, "_browser_loop"), (engine, "_computer_loop"),
            ):
                resources.append((attr, getattr(host, attr, None)))
                setattr(host, attr, None)

        # Cancellation of the caller (including a second stop request) must
        # not interrupt cleanup halfway through, or let a new turn race it.
        try:
            cleanup = asyncio.create_task(self._release(resources, turn_id))
            cancelled = None
            while not cleanup.done():
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError as exc:
                    cancelled = exc
            failure = cleanup.result()
            if cancelled is not None and (primary is None or isinstance(primary, GeneratorExit)):
                raise cancelled
            if failure is not None and primary is None:
                raise failure
        finally:
            engine._turn_lifecycle = None
