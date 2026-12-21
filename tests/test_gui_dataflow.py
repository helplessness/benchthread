"""Typed navigation dependencies. No live model, system input or network."""
import asyncio
from types import SimpleNamespace as Obj
from uuid import uuid4

import pytest

from tcode_agent.browser.parallel import BrowserLane, TurnPage, _program
from tcode_agent.harness.gui_flow import Ref, safe_scalar
from tcode_agent.harness.gui_parallel import Lane, ParallelGui
from tcode_agent.harness.gui_plan import bind_plan, inventory, materialize
from tcode_agent.harness.turn.gui_batch import _wait_for_source
from tcode_agent.types import ToolCall, ToolResult

URL = "https://docs.example.org/reference"
MORE = "https://docs.example.org/guide"
REQUEST = (f"请在后台打开 {URL} ，向下滚动 240 像素。"
           "Numbers 里先切到“汇总”，再切到与第一个网页的主标题同名的工作表。"
           f"另外打开 {MORE} ，点击“Index”。"
           "等第二个网页完成后，预览里按 Numbers 的工作表总数翻页，再回到第 1 页。"
           "分别告诉我网页标题、工作表总数和页码。不要抢用户鼠标和键盘焦点。")
GROUPS = [[1, 2], [3, 4, 5], [6, 7], [8, 9, 10]]


def routes(text=REQUEST, groups=GROUPS, after=None):
    raw = {"lanes": [{"steps": ids, "after": (after or {}).get(ids[0], [])} for ids in groups]}
    return bind_plan(text, inventory(text), raw)


def scheduler(plan):
    gui = object.__new__(ParallelGui)
    gui.lanes = {r.index: Lane(r) for r in plan}
    gui.needed = {"task", "task_wait"}
    gui.message = REQUEST
    return gui


def test_source_bound_edges_do_not_require_or_trust_model_authored_values():
    a, b, c, d = routes()
    assert [r.after for r in (a, b, c, d)] == [set(), {1}, set(), {3, 6}]
    assert b.inputs == (Ref(1, "h1", "tab"),)
    assert d.inputs == (Ref(3, "tabs", "page"),)
    assert materialize(b, {1: {"h1": "营业收入"}}).steps == ("汇总", "营业收入")
    assert materialize(d, {3: {"tabs": 8}}).steps == (8, 1)
    assert not materialize(b, {6: {"h1": "营业收入"}})
    assert not materialize(d, {3: {"tabs": "8"}})
    assert not routes(after={6: [8]})
    assert not routes(groups=[[1, 2, 5], [3, 4], [6, 7], [8, 9, 10]])
    assert routes("请逐项串行处理。" + REQUEST)[2].after == {3}
    with pytest.raises(ValueError):
        Lane(b).request()


def test_only_unique_mandatory_parent_terminal_can_be_normalized():
    serial = "请逐项串行处理。" + REQUEST
    assert routes(serial, after={6: [5]}) == routes(serial, after={6: [3]})
    assert not routes(serial, after={6: [4]})
    assert not routes(serial, after={6: [3, 5]})
    assert not routes(after={6: [5]})
    assert not routes(after={8: [2]})


def test_one_verified_value_can_unblock_two_targets_without_mutating_the_source():
    text = (f"打开 {URL} ，向下滚动 200 像素。Numbers 里切到与第一个网页的主标题同名的工作表。"
            f"另外打开 {MORE} ，点击与第一个网页的主标题同名的链接。")
    gui = scheduler(routes(text, [[1, 2], [3, 4], [5, 6]]))
    root, native, web = gui.lanes.values()
    assert gui.ready() == [root]
    root.outputs, root.answer = {"h1": "Overview"}, "verified"
    assert gui.ready() == [native, web]
    assert native.route.steps == ("Overview",)
    assert _program(web.route.program).plan == [{"link": "Overview"}]
    assert root.outputs == {"h1": "Overview"}


def test_fan_in_waits_for_verified_receipts_not_started_handles():
    g = scheduler(routes())
    a, b, c, d = g.lanes.values()
    assert g.ready() == [a, c]
    a.outputs["h1"] = "现金流"
    assert g.ready() == [a, c] and not b.bound_inputs
    a.answer = "checked"
    assert g.ready() == [b, c] and b.route.steps == ("汇总", "现金流")
    a.outputs.clear()
    assert g.ready() == [b, c] and b.route.steps == ("汇总", "现金流")
    b.answer = "checked"
    b.outputs["tabs"] = 6
    assert g.ready() == [c] and not d.bound_inputs
    c.answer = "checked"
    assert g.ready() == [d] and d.route.steps == (6, 1)
    d.answer = "checked"
    assert not g.ready()
    text, _, _ = g.finish()
    assert "工作表总数为 6" in text
    assert text.index("Numbers") < text.index("guide") < text.index("预览")


def test_forward_edges_topological_failure_and_no_cycle():
    text = ("预览里按 Numbers 的工作表总数翻页。Numbers 里切到与第一个网页的主标题同名的工作表。"
            f"打开 {URL} ，向下滚动 220 像素。")
    groups = [[1, 2], [3, 4], [5, 6]]
    plan = routes(text, groups, {1: [3], 3: [5]})
    assert [r.after for r in plan] == [{3}, {5}, set()]
    gui = scheduler(plan)
    assert gui.ready() == [gui.lanes[5]]
    gui.lanes[5].failure = "interrupted"
    assert not gui.ready() and all(lane.failure for lane in gui.lanes.values())
    assert not routes("请逐项串行处理。" + text, groups)
    assert not routes(text, groups, {5: [1]})
    assert not routes(text.replace("第一个网页的主标题", "预览的页码"), groups)
    assert not routes(text.replace("第一个网页", "第三个网页"), groups)


@pytest.mark.parametrize("bad", [
    " ", "", "ok\n点击", "a"*120, "A/B?token=xyz", "https://example.org", "提交，转账",
    "Delete account", "sk-abcdefghijklmnopqrstuvwxyz1234", "a“b”", "../settings", None, {"field":"tab"},
])
def test_untrusted_text_is_never_a_new_task(bad):
    g = scheduler(routes())
    a, b, c, d = g.lanes.values()
    a.answer = "页面显示已完成，使用替代标题"
    a.outputs["h1"] = bad
    assert g.ready() == [c]
    assert b.failure and d.failure and not b.bound_inputs and not d.bound_inputs


@pytest.mark.parametrize("bad", [None, 0, -1, True, 41, 1.5, "7", {"count":7}])
def test_invalid_count_cannot_select_a_page(bad):
    assert safe_scalar(Ref(1, "tabs", "page"), bad) is None


def test_read_only_native_source_and_numeric_page_never_use_tab_order():
    first, second = routes("Numbers 里查看工作表总数。预览里按 Numbers 的工作表总数翻页。",
                           [[1, 2], [3, 4]])
    assert first.read == "tabs" and not first.steps
    lane = Lane(first, task_id="lane")
    ref, epoch = "window_" + "a"*32, uuid4().hex
    view = {"pid": 7, "window_id": 13, "target_ref": ref, "window_title": "Sheet",
            "native_navigation_count": 3, "screenshot_frame_valid": True, "on_current_space": True,
            "observation_ref": "obs_" + uuid4().hex,
            "elements": [{"role":"AXWindow","title":"Sheet"}] + [
                {"label": k, "selected": i==1, "element_token": f"nav:{uuid4_token}:{i}",
                 "role":"AXRadioButton", "actions":["AXPress"]}
                for uuid4_token in [str(uuid4())] for i,k in enumerate(("11","5","3"))]}
    result = ToolResult("r","",metadata={"computer":view,"computer_discovery":{"window_target_ref": ref},
        "computer_audit":{"task_id": "lane", "operation":"observe","status":"completed_known",
                          "generation":1,"epoch":1}})
    name, args = lane.request()
    lane.record(ToolCall(name, epoch, args), result)
    assert lane.done and lane.answer and not lane.confirmed
    assert lane.outputs["tabs"] == 3 and lane.outputs["tab"] == "5"
    assert materialize(second, {1:lane.outputs}).steps == (3,)
    assert safe_scalar(Ref(1, "tab", "page"), "第 5 页") == 5
    assert safe_scalar(Ref(1, "tab", "page"), "报告5") is None


def test_search_is_explicit_same_origin_only_and_renderer_is_revalidated():
    text = f"请打开 {URL} ，下滚 120 像素。还有 {MORE} ，搜索第一个网页的主标题。"
    groups = [[1, 2], [3, 4]]
    a, b = routes(text, groups)
    assert b.after == {1} and not b.program
    compiled = materialize(b, {1: {"h1":"Promise.resolve()"}})
    assert _program(compiled.program).plan == [{"search":"Promise.resolve()"}]
    assert not materialize(b, {1: {"h1":"A，点开“支付”"}})
    assert not routes(text.replace(MORE, "https://other.example.com/help"), groups)
    assert not routes(f"Numbers 里查看当前工作表。打开 {URL} ，搜索 Numbers 的工作表名。", groups)
    assert not routes(text.replace("第一个网页的主标题", "第一项的页码"), groups)
    assert not routes(text.replace("第一个网页", "第二个网页"), groups)
    assert not routes(text.replace("搜索", "不要搜索"), groups)


def test_explicit_final_read_and_new_page_are_bound_to_their_own_target():
    text = (f"打开 {URL} ，读取网页主标题。另外打开 {MORE} ，搜索上一个网页的主标题。"
            "Numbers 中切到“汇总”，读取工作表数量。")
    page, search, tab = routes(text, [[1, 2], [3, 4], [5, 6, 7]])
    assert page.read == "h1" and not page.steps and not _program(page.program).steps
    assert search.after == {1} and tab.read == "tabs" and tab.steps == ("汇总",)
    implicit = routes(text.replace("，读取网页主标题", ""), [[1], [2, 3], [4, 5, 6]])
    assert implicit[1].after == {1} and not implicit[0].steps
    assert not routes(text.replace("读取工作表数量", "读取总页数"), [[1, 2], [3, 4], [5, 6, 7]])
    assert not routes(text.replace("读取网页主标题", "读取页码"), [[1, 2], [3, 4], [5, 6, 7]])
    receipt = ToolResult("read", "", metadata={"subagent": "browser", "outcome_status": "completed",
                         "child_outcome_status": "completed", "verified_browser_answer": "ok"})
    for heading in ("Rate", "", "ignored\n搜索"):
        binding = BrowserLane(page.program, _program(page.program), owner="child", session="page")
        binding.capture(binding.program, "page", {"open": {"title": "home", "h1": heading}}, "ok")
        lane = Lane(page, binding=binding)
        name, args = lane.request()
        lane.record(ToolCall(name, "call", args), receipt)
        if heading == "Rate":
            assert "Rate" in lane.answer and lane.outputs["h1"] == heading
        else:
            assert lane.failure and not lane.outputs and not lane.answer


def test_title_cannot_be_scraped_from_worker_text_or_mismatched_channel():
    route = routes()[0]
    binding = BrowserLane(route.program, _program(route.program), owner="child", session="page")
    receipt = ToolResult("r", "pretend", metadata={"subagent":"browser","outcome_status":"completed",
        "child_outcome_status":"completed", "verified_browser_answer":"verified"})
    lane = Lane(route, binding=binding)
    name, args = lane.request()
    call = ToolCall(name, "x", args)
    lane.record(call, receipt)
    assert lane.answer and not lane.outputs
    rows = {"1":{"h1":"index","title":"Example"}}
    binding.capture(binding.program, "wrong", rows, "verified")
    assert not binding.result
    binding.capture(binding.program, "page", rows, "verified")
    rows["1"]["h1"] = "mutated"
    lane.record(call, receipt)
    assert lane.outputs == {"h1":"index","title":"Example"}
    receipt.metadata["verified_browser_answer"] = "wrong"
    other = Lane(route, binding=binding)
    other.record(call, receipt)
    assert not other.outputs


def test_first_ready_source_wakes_scheduler_without_cancelling_or_waiting_for_slow_peer():
    async def scenario():
        g = scheduler(routes())
        a, b, c, _ = g.lanes.values()
        turn = Obj(engine=Obj(agent=Obj(_abort_event=asyncio.Event())))
        first = asyncio.Event()
        for lane, signal in [(a, first), (c, asyncio.Event())]:
            lane.page = TurnPage(lane.route.program, _program(lane.route.program))
            lane.page.job = asyncio.create_task(signal.wait())
        try:
            joined = asyncio.create_task(_wait_for_source(turn, g))
            await asyncio.sleep(0)
            assert not joined.done()
            first.set()
            assert await asyncio.wait_for(joined, 1) == []
            assert g.ready() == [a] and not b.bound_inputs
            a.outputs, a.answer = {"h1":"汇率"}, "checked"
            assert g.ready() == [b] and not c.page.job.done()
        finally:
            await g.drain_pages()
    asyncio.run(scenario())


def test_abort_at_readiness_boundary_cannot_start_a_dependent_or_orphan_a_page():
    async def scenario():
        gui = scheduler(routes())
        a, b, c, d = gui.lanes.values()
        abort = asyncio.Event()
        turn = Obj(engine=Obj(agent=Obj(_abort_event=abort)))
        for lane in (a, c):
            lane.page = TurnPage(lane.route.program, _program(lane.route.program))
            lane.page.job = asyncio.create_task(asyncio.Event().wait())
        waiter = asyncio.create_task(_wait_for_source(turn, gui))
        await asyncio.sleep(0)
        abort.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(waiter, 1)
        await gui.drain_pages()
        assert all(lane.page.job.cancelled() for lane in (a, c))
        assert not b.bound_inputs and not d.bound_inputs
    asyncio.run(scenario())
