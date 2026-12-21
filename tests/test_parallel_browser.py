"""Scoped, deterministic public-browser orchestration. No network or real account."""
import asyncio

import pytest

from tcode_agent.browser.parallel import BrowserLane, current_lane, parallel_requests, run_parallel
from tcode_agent.browser.program import BrowserProgram
from tcode_agent.tools.base import ToolContext
from tcode_agent.types import ToolResult


FIRST = '打开 https://docs.example.org/ ，搜索“test”，点击链接“Example”，告诉我页面标题'
SECOND = '打开 https://other.example.org/ ，向下滚动 200 像素，告诉我页面标题'
REQUEST = f"请并行浏览以下网页：\n1. {FIRST}\n2. {SECOND}"


def test_public_programs_are_complete_and_bounded():
    assert parallel_requests(REQUEST) == (FIRST, SECOND)
    assert len(parallel_requests('请同时打开 https://a.example.org/ 和 https://b.example.org/，分别告诉我页面标题。')) == 2
    for invalid in (FIRST, FIRST + "；" + SECOND, REQUEST + "，再下载文件", REQUEST + "\n" + FIRST,
                    REQUEST.replace("https", "http"), REQUEST.replace("Example", "登录"),
                    REQUEST.replace("test", "password"), REQUEST.replace("并行", "不要并行"),
                    "并行：" + "；".join(SECOND.replace("other", f"site{i}") for i in range(5))):
        assert not parallel_requests(invalid)


def test_lane_does_not_accept_switching_session_account_or_owner():
    lane = BrowserLane(FIRST, BrowserProgram.parse(FIRST))
    args = dict(action="open", url=lane.program.url, session="one", screenshot_mode="never")
    assert not lane.accepts("worker", args, None)
    args["guard"] = {"kind": "open", "url": lane.program.url}
    assert not lane.accepts("worker", dict(args, channel="private"), None)
    assert lane.accepts("worker", args, None)
    assert not lane.accepts("worker", args, None)
    step = dict(args, action="scroll", guard={"kind": "scroll"})
    assert not lane.accepts("worker", dict(step, session="two"), None)
    assert not lane.accepts("other", step, None)
    assert not lane.accepts("worker", dict(step, screenshot_mode="always"), None)
    assert lane.accepts("worker", step, None)


@pytest.mark.parametrize("fail", [False, True])
def test_receipts_are_ordered_and_each_child_has_its_own_scope(fail):
    ctx = ToolContext("owner", "m", "build", asyncio.Event(), extra={"__browser_program__": REQUEST})
    barrier = asyncio.Event()
    seen = []

    async def execute(args, context):
        text = args["prompt"]
        assert text == context.extra["__browser_program__"] == current_lane.get().instruction
        assert context.session_id == "owner"
        seen.append(current_lane.get())
        if text == FIRST:
            await asyncio.wait_for(barrier.wait(), 1)
        else:
            barrier.set()
            if fail:
                raise RuntimeError("private server failure")
        return ToolResult(title="browser", output="untested", metadata={
            "subagent": "browser", "outcome_status": "completed", "child_outcome_status": "completed",
            "verified_browser_answer": "first" if text == FIRST else "second",
        })

    result = asyncio.run(run_parallel(parallel_requests(REQUEST), execute, {}, ctx))
    assert current_lane.get() is None and seen[0] is not seen[1]
    assert ctx.extra["__browser_program__"] == REQUEST
    assert result.metadata["successful_count"] == 2 - int(fail)
    assert ("verified_browser_answer" in result.metadata) == (not fail)
    assert "private server" not in result.output and "first" in result.output.splitlines()[0]
    assert ("second" in result.output) == (not fail)


@pytest.mark.parametrize("signal", ["event", "cancel"])
def test_cancel_drains_children_before_returning(signal):
    started, closed = set(), set()
    ready = asyncio.Event()
    ctx = ToolContext("owner", "m", "build", asyncio.Event(), extra={})

    async def execute(args, context):
        started.add(args["prompt"])
        if len(started) == 2:
            ready.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.add(args["prompt"])

    async def cancel():
        task = asyncio.create_task(run_parallel((FIRST, SECOND), execute, {}, ctx))
        await asyncio.wait_for(ready.wait(), 1)
        if signal == "event":
            ctx.abort.set()
        else:
            task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)

    asyncio.run(cancel())
    assert closed == started == {FIRST, SECOND}


def test_last_scroll_remains_local_and_does_not_request_a_screenshot():
    from types import SimpleNamespace
    from tcode_agent.harness.browser_loop import BrowserExecutionLoop
    user = SimpleNamespace(id="msg", content=SECOND)
    agent = SimpleNamespace(provider=object())
    loop = BrowserExecutionLoop(agent, user, url=BrowserProgram.parse(SECOND).url)
    loop.session = "other"
    loop.view = {"url": loop.program.url, "page_revision": 14}
    step = loop.queue.pop()
    args, guard = asyncio.run(loop._bind(step))
    assert args == {"action": "scroll", "delta_y": 200, "page_revision": 14, "screenshot_mode": "never"}
    assert guard["session"] == "other" and guard["kind"] == "scroll"


def test_title_only_admission_requires_the_exact_lane_in_a_fresh_session(monkeypatch):
    from types import SimpleNamespace
    from tcode_agent.harness.browser_loop import eligible
    monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1")
    monkeypatch.setenv("TCODE_BROWSER_LOOP", "1")
    one, two = parallel_requests("同时打开 https://one.example.org/ 和 https://two.example.org/，分别告诉我页面标题")
    user = SimpleNamespace(role="user", id="1", content=one, input_images=None)
    agent = SimpleNamespace(provider=object(), agent_info=SimpleNamespace(name="browser", native=True), messages=[user])
    tools = [SimpleNamespace(name="browser", provider_id="tcode.builtin")]
    assert not eligible(agent, user, None, tools)
    token = current_lane.set(BrowserLane(one, BrowserProgram("https://one.example.org/", (), True)))
    try:
        assert eligible(agent, user, None, tools)
        user.content = two
        assert not eligible(agent, user, None, tools)
        user.content = one
        agent.messages.append(user)
        assert not eligible(agent, user, None, tools)
    finally:
        current_lane.reset(token)
