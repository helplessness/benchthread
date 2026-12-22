"""Tracker transport and polling shared by the Bridge and Symphony workers."""

import asyncio
import os
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, NoReturn

import aiohttp

from .env_file import load_process_env_file, resolve_env_path
from .tracker_scope import (
    _suspend_tracker_scope,
    _tracker_base,
    _tracker_headers,
    _tracker_scope_poll_suspended,
    _tracker_scopes,
)


def load_worker_env(root: Path) -> None:
    if os.environ.get("TCODE_DESKTOP_MANAGED") == "1":
        return
    configured = os.environ.get("TCODE_ENV_FILE") or str(root / "config/symphony_route.env")
    try:
        load_process_env_file(resolve_env_path(configured.strip(), base=root))
    except (OSError, ValueError, RuntimeError):
        pass


def poll_interval(env_key: str) -> float:
    try:
        return max(1.0, float(os.environ.get(env_key, "2")))
    except ValueError:
        return 2.0


def lease_seconds(env_key: str) -> int:
    try:
        return max(15, int(os.environ.get(env_key, "30")))
    except ValueError:
        return 30


async def run_worker_loop(
    *,
    label: str,
    claim: Callable[[aiohttp.ClientSession], Awaitable[dict[str, Any] | None]],
    process: Callable[[aiohttp.ClientSession, dict[str, Any]], Awaitable[None]],
    interval: Callable[[], float],
) -> NoReturn:
    from ..maintenance.runtime import current, verify_epoch
    lease = current()
    epoch = lease.state["dispatch_epoch"] if lease else None
    async with aiohttp.ClientSession() as session:
        while True:
            if epoch is not None:
                verify_epoch(epoch)
            phase = "loop"
            try:
                task = await claim(session)
                if task:
                    phase = "task"
                    await process(session, task)
                    continue
            except Exception as exc:
                print(f"[{label}] {phase} error: {exc}", file=sys.stderr, flush=True)
            await asyncio.sleep(interval())


class TrackerRequestError(RuntimeError):
    def __init__(self, message: str, *, status_code: int):
        super().__init__(message)
        self.status_code = status_code


async def _request(
    session: aiohttp.ClientSession, method: str, endpoint: str,
    scope: dict[str, str] | None, **kwargs: Any,
) -> dict[str, Any]:
    from ..maintenance.runtime import current, verify_epoch
    lease = current()
    if lease:
        verify_epoch(lease.state["dispatch_epoch"])
    async with session.request(
        method, f"{_tracker_base()}{endpoint}", headers=_tracker_headers(scope),
        timeout=aiohttp.ClientTimeout(total=30), **kwargs,
    ) as response:
        data = await response.json(content_type=None)
        if response.status >= 400:
            detail = data.get("detail") if isinstance(data, dict) else None
            raise TrackerRequestError(
                str(detail or data or f"tracker request failed: {response.status}"),
                status_code=response.status,
            )
        return data if isinstance(data, dict) else {}


async def post(
    session: aiohttp.ClientSession, endpoint: str, payload: dict[str, Any],
    scope: dict[str, str] | None = None,
) -> dict[str, Any]:
    return await _request(session, "POST", endpoint, scope, json=payload)


async def get_task(
    session: aiohttp.ClientSession, task_id: str, scope: dict[str, str] | None = None,
) -> dict[str, Any]:
    data = await _request(session, "GET", f"/api/tracker/tasks/{task_id}", scope)
    return _task(data)


def _task(data: dict[str, Any]) -> dict[str, Any]:
    task = data.get("task")
    return task if isinstance(task, dict) else {}


async def claim_next(
    session: aiohttp.ClientSession, *, channel: str, worker_id: str,
    lease_seconds: int, allowed_servers: list[str],
) -> dict[str, Any] | None:
    payload = {
        "channel": channel, "worker_id": worker_id,
        "lease_seconds": lease_seconds, "allowed_servers": allowed_servers,
    }
    for scope in _tracker_scopes():
        if _tracker_scope_poll_suspended(scope):
            continue
        data = await post(session, "/api/tracker/claim-next", payload, scope)
        if data.get("scope_available") is False:
            _suspend_tracker_scope(scope, data.get("retry_after_seconds"))
            continue
        if task := _task(data):
            return {**task, "_tracker_scope": scope}
    return None


async def heartbeat(
    session: aiohttp.ClientSession, task_id: str, claim_token: str, *,
    worker_id: str, lease_seconds: int, status: str,
    workspace_patch: dict[str, Any] | None = None,
    result_summary: str = "", error_summary: str = "", scope: dict[str, str] | None = None,
) -> dict[str, Any]:
    data = await post(session, f"/api/tracker/tasks/{task_id}/heartbeat", {
        "claim_token": claim_token, "worker_id": worker_id, "lease_seconds": lease_seconds,
        "status": status, "workspace_patch": workspace_patch or {},
        "result_summary": result_summary, "error_summary": error_summary,
    }, scope)
    return _task(data)
