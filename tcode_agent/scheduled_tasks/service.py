from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import time
from typing import Any, Awaitable, Callable

from .notifications import ResultEvidence
from .schedule import compute_next_run
from .store import ScheduledTaskStore, get_scheduled_task_store


TaskExecutor = Callable[[dict[str, Any]], Awaitable[str | dict[str, Any]]]
TaskCompletionNotifier = Callable[[dict[str, Any], dict[str, Any]], Awaitable[None]]
logger = logging.getLogger(__name__)


class ScheduledTaskService:
    def __init__(
        self,
        store: ScheduledTaskStore | None = None,
        *,
        poll_interval: float | None = None,
        max_concurrency: int | None = None,
    ):
        self.store = store or get_scheduled_task_store()
        configured_poll = os.environ.get("TCODE_SCHEDULE_POLL_SECONDS", "1")
        configured_concurrency = os.environ.get("TCODE_SCHEDULE_MAX_CONCURRENCY", "2")
        self.poll_interval = max(
            0.1,
            float(configured_poll if poll_interval is None else poll_interval),
        )
        self.max_concurrency = max(
            1,
            int(configured_concurrency if max_concurrency is None else max_concurrency),
        )
        self._executor: TaskExecutor | None = None
        self._completion_notifier: TaskCompletionNotifier | None = None
        self._loop_task: asyncio.Task | None = None
        self._inflight: set[asyncio.Task] = set()
        self._semaphore = asyncio.Semaphore(self.max_concurrency)
        self._research_tick = None
        self._research_task = None
        self._research_schedule = None
        self._stopping = False

    def set_research_tick(self, callback, schedule=None) -> None:
        self._research_tick = callback
        self._research_schedule = schedule

    def set_executor(self, executor: TaskExecutor) -> None:
        self._executor = executor

    def set_completion_notifier(self, notifier: TaskCompletionNotifier) -> None:
        self._completion_notifier = notifier

    @property
    def running(self) -> bool:
        return bool(self._loop_task and not self._loop_task.done())

    async def start(self) -> None:
        from ..maintenance.runtime import background_allowed
        if not background_allowed():
            return
        if self.running:
            return
        self.store.ensure_initialized()
        interrupted = []
        self.store.recover_interrupted(completions=interrupted)
        for task, result in interrupted:
            await self._notify(task, result)
        self._stopping = False
        self._loop_task = asyncio.create_task(
            self._run_loop(), name="tcode-scheduled-task-loop"
        )
        if self._research_tick:
            self._research_task = asyncio.create_task(self._research_tick(), name="tcode-research-startup")
            self._track(self._research_task)
            if self._research_schedule:
                self._track(asyncio.create_task(
                    self._research_schedule(self._research_task), name="tcode-research-schedule"
                ))

    async def stop(self) -> None:
        self._stopping = True
        if self._loop_task is not None:
            self._loop_task.cancel()
            try:
                await self._loop_task
            except asyncio.CancelledError:
                pass
            self._loop_task = None
        inflight = list(self._inflight)
        for task in inflight:
            task.cancel()
        if inflight:
            await asyncio.gather(*inflight, return_exceptions=True)
        self._inflight.clear()

    async def _run_loop(self) -> None:
        # Some hosts suspend the monotonic clock during sleep. A long asyncio
        # timer can then remain asleep well past a wall-clock deadline. Reuse
        # the ordinary tick solely to signal a jump, without polling research.
        loop = asyncio.get_running_loop()
        offset = None
        while not self._stopping:
            if self._research_schedule:
                current = time.time() - loop.time()
                if offset is not None and abs(current - offset) > 5:
                    from ..research import wake

                    wake.emit("clock_change")
                offset = current
            try:
                await self.run_due_once()
            except sqlite3.OperationalError:
                logger.warning("定时任务领取失败，将在下一轮重新检查", exc_info=True)
            await asyncio.sleep(self.poll_interval)

    def _track(self, task: asyncio.Task) -> None:
        self._inflight.add(task)
        task.add_done_callback(self._inflight.discard)

    async def run_due_once(self, *, now_ts: float | None = None) -> list[str]:
        from ..maintenance.runtime import background_allowed
        if self._stopping or not background_allowed():
            return []
        claims = self.store.claim_due(now_ts=now_ts, limit=self.max_concurrency * 4)
        run_ids: list[str] = []
        for claim in claims:
            run_ids.append(str(claim["run_id"]))
            task = asyncio.create_task(
                self._execute_claim(claim),
                name=f"scheduled-run-{claim['run_id']}",
            )
            self._track(task)
        return run_ids

    async def dispatch_now(
        self,
        task_id: str,
        *,
        tenant_id: str,
        user_id: str | None,
        trigger: str = "manual",
    ) -> str:
        from ..maintenance.runtime import background_allowed
        if self._stopping or not background_allowed():
            raise RuntimeError("scheduled tasks are paused")
        claim = self.store.claim_now(
            task_id,
            tenant_id=tenant_id,
            user_id=user_id,
            trigger=trigger,
        )
        task = asyncio.create_task(
            self._execute_claim(claim),
            name=f"scheduled-run-{claim['run_id']}",
        )
        self._track(task)
        return str(claim["run_id"])

    async def execute_claim_and_wait(self, claim: dict[str, Any]) -> dict[str, Any]:
        """Synchronous execution hook used by tests and maintenance code."""
        return await self._execute_claim(claim)

    async def _execute_claim(self, claim: dict[str, Any]) -> dict[str, Any]:
        from ..maintenance.runtime import background_allowed
        if self._stopping or not background_allowed():
            raise RuntimeError("scheduled tasks are paused")
        run_id = str(claim["run_id"])
        task = dict(claim["task"])
        trigger = str(claim.get("trigger") or "scheduled")
        preserve_schedule = trigger != "scheduled"
        async with self._semaphore:
            if self._stopping or not background_allowed():
                raise RuntimeError("scheduled tasks are paused")
            if not self.store.authorized_claim(run_id, task):
                raise RuntimeError("计划授权已撤销")
            if self._executor is None:
                error = "定时任务执行器尚未初始化"
                return await self._finish_and_notify(
                    task=task,
                    run_id=run_id,
                    trigger=trigger,
                    status="failed",
                    error=error,
                    preserve_schedule=preserve_schedule,
                )
            try:
                from ..server.server_discovery import configured
                if configured():
                    from ..server.site_identity import job_owner
                    from ..server.site_policy import authority
                    tenant, user = task["tenant_id"], task["user_id"]
                    epoch = authority(tenant, user)
                    if not epoch or not self.store.authorized_claim(run_id, task):
                        return {"status": "interrupted"}
                    guard = job_owner.set((tenant, user, epoch))
                    try:
                        result = await self._executor(task)
                    finally:
                        job_owner.reset(guard)
                else:
                    result = await self._executor(task)
                status = "completed"
                if isinstance(result, dict):
                    status = str(result.get("status") or "").strip().lower()
                    output = str(
                        result.get("output")
                        or result.get("response")
                        or result.get("content")
                        or ""
                    )
                    if status not in {"completed", "success", "succeeded", "blocked", "partial"}:
                        raise RuntimeError(str(result.get("error") or output or "未确认任务完成状态"))
                else:
                    output = str(result or "")
                if status not in {"blocked", "partial"} and not output.strip():
                    raise ValueError("本次任务没有返回可交付结果")
                next_run_at = None
                if task.get("schedule_type") not in {"at", "delay"} and not preserve_schedule:
                    # Calculate from the current wall clock so service recovery replays only
                    # the most recent missed recurring occurrence.
                    next_run_at = compute_next_run(
                        str(task.get("schedule_type") or ""),
                        dict(task.get("schedule") or {}),
                        str(task.get("timezone") or "Asia/Shanghai"),
                        after_ts=time.time(),
                    )
                return await self._finish_and_notify(
                    task=task,
                    run_id=run_id,
                    trigger=trigger,
                    status=status if status in {"blocked", "partial"} else "succeeded",
                    output=output,
                    evidence=result.get("evidence") if isinstance(result, dict) and not result.get("error") else None,
                    next_run_at=next_run_at,
                    preserve_schedule=preserve_schedule,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if not self.store.authorized_claim(run_id, task):
                    return {"status": "interrupted"}
                next_run_at = None
                if task.get("schedule_type") not in {"at", "delay"} and not preserve_schedule:
                    try:
                        next_run_at = compute_next_run(
                            str(task.get("schedule_type") or ""),
                            dict(task.get("schedule") or {}),
                            str(task.get("timezone") or "Asia/Shanghai"),
                            after_ts=time.time(),
                        )
                    except Exception:
                        next_run_at = None
                return await self._finish_and_notify(
                    task=task,
                    run_id=run_id,
                    trigger=trigger,
                    status="failed",
                    error=str(exc) or "任务执行失败",
                    next_run_at=next_run_at,
                    preserve_schedule=preserve_schedule,
                )

    async def _finish_and_notify(
        self,
        *,
        task: dict[str, Any],
        run_id: str,
        trigger: str,
        status: str,
        output: str = "",
        error: str = "",
        next_run_at: float | None = None,
        preserve_schedule: bool = False,
        evidence: ResultEvidence | None = None,
    ) -> dict[str, Any]:
        finished = self.store.finish_run(
            run_id,
            run_status=status,
            output=output,
            error=error,
            next_run_at=next_run_at,
            preserve_schedule=preserve_schedule,
            evidence=evidence,
        )
        payload = {
            **dict(finished or {}),
            "run_id": run_id,
            "trigger": trigger,
            "success": status == "succeeded",
            "output": str(output or ""),
            "error": str(error or ""),
        }
        if finished.get("notification_sent"):
            await self._notify(task, payload)
        return finished

    async def _notify(self, task: dict[str, Any], payload: dict[str, Any]) -> None:
        if self._completion_notifier is not None:
            try:
                from ..server.server_discovery import configured
                if not configured():
                    await self._completion_notifier(dict(task), payload)
                    return
                from ..server.site_identity import job_owner
                from ..server.site_policy import schedules_enabled
                epoch = self.store.notification_epoch(task, payload["run_id"])
                if epoch and schedules_enabled():
                    mark = job_owner.set((task["tenant_id"], task["user_id"], epoch))
                    try:
                        await self._completion_notifier(dict(task), payload)
                    finally:
                        job_owner.reset(mark)
            except Exception:
                # The inbox record was committed. Never rerun a completed task on delivery failure.
                logger.warning("Failed to notify scheduled run %s", payload.get("run_id"), exc_info=True)


_SERVICE: ScheduledTaskService | None = None
_SERVICE_KEY = ""


def get_scheduled_task_service() -> ScheduledTaskService:
    global _SERVICE, _SERVICE_KEY
    key = str(os.environ.get("TCODE_WORKDIR") or os.getcwd()).strip()
    if _SERVICE is None or _SERVICE_KEY != key:
        _SERVICE = ScheduledTaskService(get_scheduled_task_store())
        _SERVICE_KEY = key
    return _SERVICE
