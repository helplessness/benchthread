"""Shared steering signals. Each caller decides when it is safe to claim or cancel."""

from __future__ import annotations

import asyncio
import os
from contextlib import suppress
from typing import Any, Literal


def interrupt_enabled(setting: str) -> bool:
    return str(os.environ.get(setting, "0") or "0").strip().lower() in {"1", "true", "yes", "on"}


def start_steer_wait(
    port: Any, agent: Any, *, turn_id: str, timeout_seconds: float
) -> asyncio.Task[bool]:
    return asyncio.create_task(
        port.wait_for_steer(
            session_id=str(getattr(agent, "session_id", "") or ""),
            turn_id=turn_id,
            timeout_seconds=timeout_seconds,
        )
    )


def signal_ready(waiter: asyncio.Task[bool]) -> bool:
    """Transient notification failures are retried. Cancellation still propagates."""
    with suppress(Exception):
        return bool(waiter.result())
    return False


async def heartbeat(
    port: Any,
    agent: Any,
    *,
    turn_id: str,
    phase: Literal["calling_llm", "executing_tool"],
    owner_id: str | None = None,
) -> None:
    with suppress(Exception):
        await port.heartbeat_turn_owner(
            session_id=str(getattr(agent, "session_id", "") or ""),
            turn_id=turn_id,
            owner_id=owner_id
            if owner_id is not None
            else str(getattr(agent, "_guidance_owner_id", "") or ""),
            phase=phase,
            stream_epoch=int(getattr(agent, "_guidance_stream_epoch", 0) or 0),
        )
