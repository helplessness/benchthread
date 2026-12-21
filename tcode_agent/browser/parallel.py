"""Independent, user-authored public browser programs under one supervised task."""
from __future__ import annotations

import asyncio
import re
from contextvars import ContextVar
from dataclasses import dataclass, replace
from urllib.parse import urlsplit

from ..types import ToolResult
from .program import BrowserProgram, public_entry

_HEADER = re.compile(r"^(?:请)?(?:同时|并行)(?:用(?:内置)?浏览器)?(?:浏览|执行|访问|打开)?(?:以下)?(?:网页|页面|任务|流程)?\s*[：:]\s*")
_TITLES = re.compile(r"(?:请)?(?:同时|并行)打开\s*(.+?)[，,]\s*(?:分别)?(?:告诉我|返回|给出)(?:各自的?)?(?:页面|网页)?标题[。.]?")
_ONE = re.compile(r"打开\s*(https://[^\s，,]+)[，,]\s*告诉我页面标题[。]?")


def _program(text):
    if match := _ONE.fullmatch(text):
        return BrowserProgram(match[1], (), True) if public_entry(match[1]) else None
    return BrowserProgram.parse(text)


def parallel_requests(text: str) -> tuple[str, ...]:
    """Reject a mixed or incomplete list as a whole. Never infer independence."""
    if not isinstance(text, str) or len(text) > 1600:
        return ()
    if match := _TITLES.fullmatch(text):
        urls = re.split(r"\s*(?:和|以及|、|与)\s*", match[1])
        if not all(public_entry(url) for url in urls):
            return ()
        parts = [f"打开 {url}，告诉我页面标题" for url in urls]
    elif header := _HEADER.match(text):
        parts = [re.sub(r"^(?:\d+[.、)]|[-*])\s*", "", row.strip())
                 for row in re.split(r"[；;\n]+", text[header.end():].strip())]
    else:
        return ()
    if not 2 <= len(parts) <= 4 or len(set(parts)) != len(parts) or not all(_program(part) for part in parts):
        return ()
    return tuple(parts)


@dataclass(frozen=True)
class PageResult:
    report: str
    title: str
    h1: str


@dataclass
class BrowserLane:
    instruction: str
    program: BrowserProgram
    owner: str = ""
    session: str = ""
    context: object = None
    result: PageResult | None = None

    def capture(self, program, session, receipts, report):
        """Retain only the last two named fields of this exact, completed page.

        Transport and action verification happen in the child. Parent attestation
        must also agree before any of these fields can drive a downstream task.
        """
        if (not self.owner or not self.session or session != self.session or program is not self.program
                or not report or self.result is not None or not receipts):
            return
        last = next(reversed(receipts.values()))
        h1 = last.get("h1")
        self.result = PageResult(report, last["title"], h1 if isinstance(h1, str) and len(h1) <= 180 else "")

    def accepts(self, owner, args, context):
        if getattr(context, "abort", None) and context.abort.is_set():
            return False
        if args.get("channel") or args.get("public_read_fallback") or args.get("screenshot_mode") != "never":
            return False
        if self.owner:
            return (self.owner == owner and self.session == args["session"] and args["action"] != "open"
                    and bool(args.get("guard")))
        guard = args.get("guard") or {}
        if (args["action"] != "open" or args.get("url") != self.program.url
                or guard.get("kind") != "open" or guard.get("url") != self.program.url):
            return False
        self.owner, self.session, self.context = owner, args["session"], context
        return True

    async def close(self):
        # Reuse the exact transport owner. Never close an unrelated page,
        # a page taken over by the user, or an account profile.
        if self.context is None:
            return
        from .desktop import execute_desktop_browser
        extra = dict(self.context.extra or {})
        extra.pop("__browser_guard__", None)
        # A supervised background worker inherits the opening lane. Closing
        # is host cleanup, not another program step. The host still verifies
        # the exact owner, public partition and absence of user takeover.
        token = current_lane.set(None)
        try:
            await asyncio.wait_for(execute_desktop_browser(
                {"action": "close", "session": self.session, "close_parallel": True},
                replace(self.context, extra=extra, call_id=None)), timeout=5)
        finally:
            current_lane.reset(token)


current_lane: ContextVar[BrowserLane | None] = ContextVar("browser_lane", default=None)


@dataclass
class TurnPage(BrowserLane):
    """A closed program that can run while its parent navigates native apps."""
    parent_id: str = ""
    turn_id: str = ""
    handle: str = ""
    job: asyncio.Task | None = None

    @classmethod
    def ticket(cls, context, program):
        page = current_lane.get()
        if (isinstance(page, cls) and page.instruction == program and page.job is None
                and page.parent_id == context.session_id and page.turn_id
                and page.turn_id == (context.extra or {}).get("turn_id")):
            return page
        return None

    def collected(self, receipt):
        """A started task or text in a wait response cannot attest completion."""
        meta = receipt.metadata or {}
        rows = meta.get("tasks") or []
        if (receipt.error or meta.get("permission_denied") or meta.get("execution_skipped")
                or meta.get("outcome_unknown") or not self.job or not self.job.done() or self.job.cancelled()
                or self.job.exception() or meta.get("all_done") is not True or len(rows) != 1
                or rows[0].get("task_id") != self.handle or rows[0].get("done") is not True):
            return None
        return self.job.result()

    async def drain(self):
        if self.job:
            if not self.job.done():
                self.job.cancel()
            await asyncio.gather(self.job, return_exceptions=True)


async def run_parallel(requests, execute, args, context):
    """Each member re-enters the normal policy, session and supervision path."""
    async def member(index, text):
        if context.abort and context.abort.is_set():
            raise asyncio.CancelledError
        lane = BrowserLane(text, _program(text))
        token = current_lane.set(lane)
        try:
            child = replace(context, extra={**(context.extra or {}), "__browser_program__": text})
            return await execute({**args, "description": f"核验第 {index} 路公开网页", "prompt": text}, child)
        finally:
            current_lane.reset(token)
            try:
                await lane.close()
            except (OSError, ValueError, RuntimeError, TimeoutError):
                # Transport loss is not grounds to repeat a page action.
                pass

    group = asyncio.gather(*(member(i, text) for i, text in enumerate(requests, 1)), return_exceptions=True)
    # A desktop stop can arrive as an abort event while a child is waiting on
    # network I/O. Close all children before exposing the parent as stopped.
    stopped = asyncio.create_task(context.abort.wait()) if isinstance(context.abort, asyncio.Event) else None
    try:
        if stopped:
            await asyncio.wait((group, stopped), return_when=asyncio.FIRST_COMPLETED)
            if stopped.done():
                raise asyncio.CancelledError
        results = await group
    finally:
        if stopped:
            stopped.cancel()
        if not group.done():
            group.cancel()
        await asyncio.gather(group, *([stopped] if stopped else []), return_exceptions=True)
    if (context.abort and context.abort.is_set()) or any(isinstance(r, asyncio.CancelledError) for r in results):
        raise asyncio.CancelledError
    rows, summary = [], []
    for i, (text, result) in enumerate(zip(requests, results), 1):
        meta = (result.metadata or {}) if isinstance(result, ToolResult) else {}
        answer = meta.get("verified_browser_answer")
        ok = bool(isinstance(answer, str) and answer and not result.error and meta.get("subagent") == "browser"
                  and meta.get("outcome_status") == "completed" and meta.get("child_outcome_status") == "completed")
        host = urlsplit(_program(text).url).hostname
        denied = (not ok and meta.get("blocked_browser_open") is True and meta.get("subagent") == "browser"
                  and meta.get("outcome_status") == "blocked" and meta.get("child_outcome_status") == "blocked")
        rows.append({"index": i, "host": host, "verified": ok, "task_id": meta.get("task_id", ""),
                     "status": "completed" if ok else "blocked" if denied else "unverified"})
        failure = "未通过公网地址校验，页面未打开。" if denied else "未逐步核实，已停止。"
        summary.append(f"{i}. {host}　" + (answer if ok else failure))
    count = sum(row["verified"] for row in rows)
    success = count == len(rows)
    report = "\n".join(summary)
    return ToolResult(title="并行浏览", output=report, error=None if success else "部分或全部网页未完成核验",
                      metadata={"subagent": "browser", "scheduler_mode": "supervisor", "browser_lanes": rows,
                                "participant_count": len(rows), "successful_count": count, "failed_count": len(rows) - count,
                                "outcome_status": "completed" if success else "partial", "retryable": False,
                                "termination_scope": "child",
                                **({"verified_browser_answer": report} if success else {"partial_browser_report": report})})
