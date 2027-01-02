"""Scoped, deterministic public-browser orchestration. No network or real account."""

from tcode_agent.browser.parallel import BrowserLane
from tcode_agent.browser.program import BrowserProgram


FIRST = '打开 https://docs.example.org/ ，搜索“test”，点击链接“Example”，告诉我页面标题'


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
