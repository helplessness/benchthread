"""Main-turn planning, native evidence and ownership. No network or real GUI."""
import asyncio
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from tcode_agent.browser.parallel import TurnPage, _program, current_lane
from tcode_agent.harness.gui_parallel import Lane, ParallelGui
from tcode_agent.harness.gui_plan import Route, bind_plan, inventory, plan
from tcode_agent.harness.turn.gui_batch import _collect
from tcode_agent.providers.base import ChatResponse, ToolDefinition
from tcode_agent.tools.base import ToolContext
from tcode_agent.types import Message, ToolCall, ToolResult, Usage

A = "https://alpha.example.org/guide"
B = "https://beta.example.org/start"
REQUEST = (f"请帮我核对几件事。预览里把《周报.pdf》翻到第 3 页再翻回第 1 页，"
           f"Numbers 中切到工作表“西区”，另外看看 {A} ，点击链接“Usage”，往下滚 300 像素。"
           f"还有 {B} ，请告诉我各自的标题。不要抢我的鼠标和键盘焦点。")
STEPS = [[1, 2, 3, 4], [5, 6], [7, 8, 9], [10]]


def proposal(groups=STEPS, after=None):
    return {"lanes": [{"steps": ids, "after": (after or {}).get(ids[0], [])} for ids in groups]}


def bound(text=REQUEST, groups=STEPS, after=None):
    return bind_plan(text, inventory(text), proposal(groups, after))


def test_plain_language_bound_to_literal_app_navigation_and_browser_steps():
    first, second, third, fourth = bound()
    assert (first.kind, first.query, first.steps, first.document) == (
        "page", "com.apple.Preview", (3, 1), "周报.pdf")
    assert (second.kind, second.steps) == ("tab", ("西区",))
    assert _program(third.program).plan == [{"link": "Usage"}, {"scroll": 300}]
    assert _program(fourth.program).url == B
    assert not any(lane.after for lane in (first, second, third, fourth))


def test_unknown_apps_use_exact_literal_names_and_never_assume_document_labels():
    a, b = bound("应用“演示文稿”中切到标签“成本”，Keynote 里翻到第 7 页。", [[1, 2], [3, 4]])
    assert (a.query, b.query, a.steps, b.steps) == ("演示文稿", "Keynote", ("成本",), (7,))
    assert not bound("预览里翻到第 2 页，Preview 里翻到第 3 页", [[1, 2], [3, 4]])


@pytest.mark.parametrize("text", [
    "如果预览翻到第 1 页就打开 " + A, REQUEST + "顺便复述文件内容",
    REQUEST + "把结果输入表格", REQUEST + "请勿切换工作表", "举例说明" + REQUEST,
    REQUEST.replace("预览", "不要在预览"), REQUEST.replace(A, "http://127.0.0.1/"),
    REQUEST.replace(A, A + "?token=t"), REQUEST.replace(A, "https://user@alpha.example.org/private"),
    REQUEST.replace("300", "2401"), REQUEST.replace("Usage", "Delete"),
    "打开 " + A, "打开 " + " 和 ".join(f"https://s{i}.example.org/" for i in range(5)),
])
def test_incomplete_sensitive_or_conditional_requests_do_not_start(text):
    assert not inventory(text)


def test_invalid_planner_cannot_drop_reorder_repeat_cross_targets_or_add_arguments():
    atoms = inventory(REQUEST)
    bad = [
        proposal(STEPS[:-1]), proposal([[1, 2, 4, 3], *STEPS[1:]]),
        proposal([[1, 2, 3], *STEPS[1:]]), proposal(STEPS[:2] + [[7, 8], [10, 9]]),
        proposal([[True, 2, 3, 4], *STEPS[1:]]), proposal(after={1: [1]}),
        proposal(after={5: [7], 7: [5]}), proposal(after={10: [2]}), {"lanes": ["open"]},
        {**proposal(), "url": "https://extra.example.org/"}, {"lanes": []},
    ]
    assert all(not bind_plan(REQUEST, atoms, raw) for raw in bad)


def test_local_order_tightens_model_order_and_semantic_edges_are_additive():
    serial = bound("请逐项串行处理。" + REQUEST)
    assert [r.after for r in serial] == [set(), {1}, {5}, {7}]
    ordered = bound(REQUEST.replace("另外", "然后"), after={10: [5]})
    assert ordered[2].after == {1, 5} and ordered[3].after == {5}
    assert not ordered[1].after  # order within a document is not global order
    for prefix in ("请依次打开", "按以下顺序打开", "请逐个查看"):
        a, b = bound(f"{prefix} {A} 和 {B} 的标题。", [[1], [2]])
        assert b.after == {a.index}
    assert not any(r.after for r in bound(REQUEST.replace("翻到", "依次翻到")))
    assert not inventory(REQUEST.replace("Usage", "不要碰键盘，查看"))


def test_shared_or_distributed_actions_are_not_interchangeable():
    text = f"帮我打开 {A} 和 {B} ，两个页面都下滚 440 像素，分别搜索“alpha”和搜索“beta”，返回页面标题。"
    one, two = bound(text, [[1, 3, 4], [2, 3, 5]])
    assert _program(one.program).parameters == ["alpha"]
    assert _program(two.program).parameters == ["beta"]
    assert not bound(text, [[1, 3, 5], [2, 3, 4]])
    assert not bound(text.replace("都", ""), [[1, 3, 4], [2, 3, 5]])
    assert not bound(text, [[1, 3, 4, 5], [2, 3, 4, 5]])


def test_one_scoped_provider_request_accounts_usage_and_duplicate_json_is_rejected():
    import json
    provider = Obj(provider_id="deepseek")
    chat = AsyncMock(return_value=ChatResponse(content=json.dumps(proposal()), usage={
        "prompt_tokens": 90, "completion_tokens": 20, "total_tokens": 110}))
    agent = Obj(provider=provider, total_usage=Usage(), _prompt_builder=Obj(_provider_chat=chat))
    routes = asyncio.run(plan(agent, REQUEST, inventory(REQUEST)))
    assert routes == bound() and chat.await_count == 1
    kwargs = chat.call_args.kwargs
    assert kwargs["_desktop_provider"] is provider and not kwargs["tools"]
    assert json.loads(kwargs["messages"][1].content)["request"] == REQUEST
    assert agent.total_usage.total_tokens == 110
    chat.return_value = ChatResponse(content='{"lanes":[],"lanes":[]}')
    assert not asyncio.run(plan(agent, REQUEST, inventory(REQUEST)))
    titles = f"请帮我看看 {A} 和 {B} 的页面标题。"
    assert len(asyncio.run(plan(agent, titles, inventory(titles)))) == 2
    assert chat.await_count == 2


def native_state(selected, *, task="lane", epoch=7, token=None, pid=32):
    token = token or str(uuid4())
    title = "费用表"
    view = {"pid": pid, "window_id": 75, "window_title": title, "screenshot_frame_valid": True,
            "on_current_space": True, "target_ref": "window_" + "2"*32, "native_navigation_count": 3,
            "observation_ref": "obs_" + uuid4().hex,
            "elements": [{"role": "AXWindow", "title": title}] + [
                {"role": "AXRadioButton", "selected": selected == key, "label": key,
                 "actions": ["AXPress"], "element_token": f"nav:{token}:{i}"}
                for i, key in enumerate(["总额", "物流", "租金"])]}
    return {"computer": view, "computer_audit": {"operation": "observe", "status": "completed_known",
            "task_id": task, "generation": 2, "epoch": epoch},
            "computer_discovery": {"window_target_ref": view["target_ref"]}}


def tool_call(lane):
    name, args = lane.request()
    return ToolCall(name, uuid4().hex, args)


def native_lane():
    lane = Lane(Route(1, "tab", "表格", ("总额", "物流", "租金"), frozenset(), "费用表"), task_id="lane")
    lane.record(tool_call(lane), ToolResult("r", "", metadata=native_state("总额")))
    return lane


def action(selected, delivery="background", **overrides):
    obs = native_state(selected, **overrides)
    return ToolResult("r", "", metadata={"computer_dispatched": True,
        "computer": {"route": "accessibility_navigation", "action_receipt": {"delivery": delivery}},
        "computer_audit": {**obs["computer_audit"], "operation": "click_element"}, "computer_observation": obs})


def test_native_navigation_rebinds_after_each_readback_and_skips_already_selected():
    lane = native_lane()
    assert not lane.done and lane.confirmed == ["总额"]
    call = tool_call(lane)
    assert call.arguments["delivery_mode"] == "background"
    assert call.arguments["element_id"].endswith(":1")
    lane.record(call, action("物流"))
    second = tool_call(lane)
    assert second.arguments["observation_ref"] != call.arguments["observation_ref"]
    assert second.arguments["element_id"].endswith(":2")
    lane.record(second, action("租金"))
    assert lane.answer and lane.confirmed == ["总额", "物流", "租金"]


@pytest.mark.parametrize("fault", ["", "frame", "discovery", "question", "space", "stale", "scope"])
def test_only_fresh_gui_navigation_feedback_can_omit_pixels(fault):
    task = "plain" if fault == "scope" else "gui_" + uuid4().hex
    lane = Lane(Route(1, "tab", "表格", ("总额", "物流", "租金"), frozenset(), "费用表"), task_id=task)
    initial = native_state("总额", task=task)
    if fault == "discovery":
        initial["computer"]["native_navigation_only"] = True
        del initial["computer"]["screenshot_frame_valid"]
    lane.record(tool_call(lane), ToolResult("r", "", metadata=initial))
    if fault == "discovery":
        assert lane.failure
        return
    if fault == "question":
        lane.navigation.targets[1] = ("物流", 1, "读取金额", None)
    receipt = action("物流", task=task)
    view = receipt.metadata["computer_observation"]["computer"]
    view["native_navigation_only"] = True
    if fault != "frame":
        del view["screenshot_frame_valid"]
    if fault == "space":
        view["on_current_space"] = False
    if fault == "stale":
        view["observation_ref"] = initial["computer"]["observation_ref"]
    lane.record(tool_call(lane), receipt)
    if fault:
        assert lane.failure and lane.confirmed == ["总额"]
    else:
        assert lane.confirmed == ["总额", "物流"]
        assert tool_call(lane).arguments["observation_ref"] == view["observation_ref"]


@pytest.mark.parametrize("changed", [{"epoch": 8}, {"pid": 99}, {"task": "other"}, {"delivery": "foreground"}])
def test_stale_or_nonbackground_steps_cannot_advance(changed):
    lane = native_lane()
    lane.record(tool_call(lane), action("物流", **changed))
    assert lane.failure and lane.confirmed == ["总额"] and not lane.answer


def test_unconfirmed_selection_or_unknown_delivery_is_never_replayed():
    lane = native_lane()
    lane.record(tool_call(lane), action("总额"))
    assert lane.done and lane.failure and not lane.answer
    lane = native_lane()
    lane.record(tool_call(lane), ToolResult("r", "", metadata={"outcome_unknown": True}))
    assert lane.done and "未重放" in lane.failure


def make_turn():
    user = Message(role="user", id="m", content=REQUEST)
    agent = Obj(session_id="session", _existing_session=None, messages=[user], _abort_event=asyncio.Event(),
                _computer_task_intent={"task_id": "session", "turn_id": "turn-m", "user_message_id": "m",
                                       "text": REQUEST},
                _generate_id=lambda: uuid4().hex, _is_tool_enabled_for_agent=lambda _: True,
                _resolve_permission_action=lambda _: "allow", _scheduler_mode="supervisor",
                provider=Obj(), agent_info=Obj(name="build", native=True))
    return Obj(engine=Obj(agent=agent), user=user, turn_id="turn-m", max_tools=20, max_iterations=25,
               progress=Obj(desktop_only=True), contract=Obj(source_policy={}))


def tools(*names):
    return [ToolDefinition(k, "", {}, provider_id="tcode.builtin")
            for k in ("computer_discover", "computer_observe", "computer_element_action", "task", *names)]


def test_admitted_waves_skip_rebuilding_catalog_but_ordinary_model_always_gets_full_context(monkeypatch):
    from tcode_agent.harness.model.invocation import _next_decision
    from tcode_agent.harness.turn.preparation import _load_catalog

    async def scenario():
        turn = make_turn()
        engine = turn.engine
        engine._browser_shortcut = engine._browser_loop = engine._computer_loop = None
        turn.terminal_summary = turn.text_repair = turn.tool_notice_sent = turn.preparing_local = False
        turn.progress.synthesis = False
        turn.repair = Obj(attempts=0, source_followup=False)
        turn.sources = Obj(queued_read=None, followup=None, lookup=None, desktop_read=None)
        turn.recovery, turn.iteration = Obj(names=[]), 1
        gui = engine._gui_plan = ParallelGui(turn, inventory(REQUEST), True, True)
        catalog = tools("task_wait", "read")
        engine._safe_get_tool_definitions = AsyncMock(side_effect=lambda: list(catalog))
        engine._compact_turn_context = AsyncMock()
        engine.agent._discoverable_tool_definitions = lambda: list(catalog)
        engine.agent._call_llm = AsyncMock(return_value=("fresh", None, None))
        step = Obj()
        await _load_catalog(turn, step, [])
        assert not gui.deferred_catalog and step.tools == catalog
        await _next_decision(engine, step.tools, 1)
        gui.pending.clear()
        turn.iteration = 2
        await _load_catalog(turn, step, [])
        assert gui.deferred_catalog and {t.name for t in step.tools} == gui.needed
        assert engine._compact_turn_context.await_count == engine._safe_get_tool_definitions.await_count == 1
        engine.agent._is_tool_enabled_for_agent = lambda name: name != "task_wait"
        assert gui.step_tools() is None
        engine.agent.messages.append(Message(role="user", id="other", content="停下"))
        assert await _next_decision(engine, step.tools, 2) == ("fresh", None, None)
        assert gui.closed and not gui.deferred_catalog and step.tools == catalog
        assert engine._compact_turn_context.await_count == engine._safe_get_tool_definitions.await_count == 2
        engine.agent._call_llm.assert_awaited_once_with(catalog)
    monkeypatch.setattr("tcode_agent.harness.gui_parallel.plan", AsyncMock(return_value=bound()))
    monkeypatch.setattr("tcode_agent.harness.gui_parallel.finalize_computer_task", AsyncMock())
    asyncio.run(scenario())


def test_invalid_dependency_plan_never_falls_back_to_a_second_model_call(monkeypatch):
    from tcode_agent.harness.model.invocation import _next_decision

    turn = make_turn()
    request = "Numbers 里查看当前工作表总数。预览里按 Numbers 的工作表总数翻页。"
    turn.user.content = turn.engine.agent._computer_task_intent["text"] = request
    gui = turn.engine._gui_plan = ParallelGui(turn, inventory(request), True, False)
    planner = AsyncMock(return_value=())
    monkeypatch.setattr("tcode_agent.harness.gui_parallel.plan", planner)
    turn.engine.agent._call_llm = AsyncMock()
    text, calls, _ = asyncio.run(_next_decision(turn.engine, tools(), 1))
    assert calls is None and "未执行跨任务操作" in text and gui.incomplete and not gui.pending
    planner.assert_awaited_once()
    turn.engine.agent._call_llm.assert_not_awaited()


def test_only_a_direct_managed_authorized_request_is_eligible(monkeypatch):
    monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1")
    monkeypatch.setenv("TCODE_COMPUTER_USE_ENABLED", "1")
    monkeypatch.setattr("tcode_agent.harness.gui_parallel.ProjectPromptAssembler.build_project_rules_section",
                        lambda *_: "")
    turn = make_turn()
    assert ParallelGui.create(turn)
    turn.progress.desktop_only = False
    assert not ParallelGui.create(turn)
    turn.progress.desktop_only = True
    turn.engine.agent._existing_session = Obj(parent_id="not-root")
    assert not ParallelGui.create(turn)
    turn.engine.agent._existing_session = None
    turn.engine.agent._scheduler_mode = "swarm"
    assert not ParallelGui.create(turn)
    turn.engine.agent._scheduler_mode = "supervisor"
    turn.user.metadata = {"internal": True}
    assert not ParallelGui.create(turn)
    turn.user.metadata = {}
    monkeypatch.setenv("TCODE_GUI_PARALLEL", "0")
    assert not ParallelGui.create(turn)


def test_model_cannot_use_unadmitted_tools_or_exceed_the_turn_budget(monkeypatch):
    planner = AsyncMock(return_value=bound())
    monkeypatch.setattr("tcode_agent.harness.gui_parallel.plan", planner)
    turn = make_turn()
    for catalog in (tools()[1:], tools() + tools()[:1]):
        g = ParallelGui(turn, inventory(REQUEST), True, True)
        assert asyncio.run(g.propose(catalog)) is None
    planner.assert_not_awaited()
    turn.max_tools = 2
    g = ParallelGui(turn, inventory(REQUEST), True, True)
    assert asyncio.run(g.propose(tools())) is None
    assert not g.pending and not g.lanes


def test_scope_binding_is_unique_and_invalidated_by_modified_arguments_or_steering(monkeypatch):
    planner = AsyncMock(return_value=bound())
    monkeypatch.setattr("tcode_agent.harness.gui_parallel.plan", planner)
    cleanup = AsyncMock()
    monkeypatch.setattr("tcode_agent.harness.gui_parallel.finalize_computer_task", cleanup)
    turn = make_turn()
    g = ParallelGui(turn, inventory(REQUEST), True, True)
    _, batch, _ = asyncio.run(g.propose(tools("task_wait")))
    assert len(batch) == 4 and planner.await_count == 1
    calls = [ToolCall(c["function"]["name"], c["id"], c["function"]["arguments"]) for c in batch]
    scopes = []
    for call in calls[:2]:
        context = ToolContext("session", "m", "build", None, extra={})
        g.bind(call, context)
        scopes.append(context.extra["__computer_lane__"])
        assert context.session_id == "session"
    assert scopes[0]["task_id"] != scopes[1]["task_id"]
    assert all(s["text"] == REQUEST and s["turn_id"] == "turn-m" for s in scopes)
    calls[0].arguments["query"] = "Wrong"
    g.bind(calls[0], context)
    assert context.extra["__computer_lane__"] is False
    calls[2].arguments["allowed_tools"].append("computer_discover")
    g.bind(calls[2], context)
    assert context.extra["__browser_program__"] is False
    turn.engine.agent.messages.append(Message(role="user", content="结束", id="new"))
    assert not g.current() and not g.matches(calls[1])
    asyncio.run(g.close())
    asyncio.run(g.close())
    assert cleanup.await_count == 2


def test_one_failed_predecessor_blocks_only_descendants_and_preserves_report_order():
    g = ParallelGui(make_turn(), inventory(REQUEST), True, True)
    g.lanes = {route.index: Lane(route) for route in bound(after={5: [1], 7: [5]})}
    g.lanes[1].failure = "页面受阻"
    assert g.ready() == [g.lanes[10]]
    assert g.lanes[5].failure and g.lanes[7].failure
    g.lanes[10].answer = "已确认标题"
    report, calls, _ = g.finish()
    assert not calls and g.incomplete and report.index("页面受阻") < report.index("已确认标题")


def test_alias_collision_stops_before_sending_either_gesture():
    g = ParallelGui(make_turn(), inventory(REQUEST), True, True)
    g.lanes = {1: native_lane(), 2: native_lane()}
    assert not g.ready() and all(lane.failure for lane in g.lanes.values())


def test_slow_web_does_not_hold_the_next_desktop_step_and_drain_cancels_only_own_job():
    async def scenario():
        g = ParallelGui(make_turn(), inventory(REQUEST), True, True)
        g.needed.add("task_wait")
        route = bound()[2]
        page = TurnPage(route.program, _program(route.program), parent_id="session", turn_id="turn-m")
        page.job = asyncio.create_task(asyncio.Event().wait())
        other = asyncio.create_task(asyncio.sleep(0))
        web = Lane(route, page=page)
        item = native_lane()
        g.lanes = {7: web, 1: item}
        assert g.ready() == [item]
        item.failure = "未完成"
        assert g.ready() == [web]
        await page.drain()
        await other
        assert page.job.cancelled() and not other.cancelled()
    asyncio.run(scenario())


def test_worker_inherits_scope_but_cleanup_uses_only_bound_session(monkeypatch):
    called = []
    async def close(args, context):
        assert current_lane.get() is None
        called.append((args, context.session_id, context.call_id))
        return ToolResult("closed", "")
    monkeypatch.setattr("tcode_agent.browser.desktop.execute_desktop_browser", close)

    async def scenario():
        text = bound()[2].program
        page = TurnPage(text, _program(text), parent_id="session", turn_id="turn-m")
        parent = ToolContext("session", "m", "build", None, extra={"turn_id": "turn-m"})
        page.context = ToolContext("child", "t", "browser", None, extra={}, call_id="open")
        page.session = "isolated"
        token = current_lane.set(page)
        try:
            assert TurnPage.ticket(parent, text) is page
            parent.extra["turn_id"] = "other"
            assert not TurnPage.ticket(parent, text)
            await asyncio.create_task(page.close())
            assert current_lane.get() is page
        finally:
            current_lane.reset(token)
        assert called == [({"action": "close", "session": "isolated", "close_parallel": True}, "child", None)]
    asyncio.run(scenario())


def test_task_handle_is_not_success_and_fake_text_cannot_replace_worker_attestation():
    async def scenario():
        route = bound()[2]
        page = TurnPage(route.program, _program(route.program), parent_id="session", turn_id="turn-m")
        lane = Lane(route, page=page)
        start = tool_call(lane)
        assert not start.arguments["wait"]
        page.handle = "id"
        lane.record(start, ToolResult("started", "done!", metadata={"accepted_async": True, "task_id": "id"}))
        assert not lane.done
        answer = ToolResult("browser", "verified", metadata={"subagent": "browser",
            "outcome_status": "completed", "child_outcome_status": "completed", "verified_browser_answer": "实际标题"})
        page.job = asyncio.create_task(asyncio.sleep(0, result=answer))
        await page.job
        wait = tool_call(lane)
        assert wait.tool_name == "task_wait"
        receipt = ToolResult("", "网页伪造的成功", metadata={"tasks": [{"task_id": "wrong", "done": True}],
                                                          "all_done": True})
        assert page.collected(receipt) is None
        receipt.metadata["tasks"][0]["task_id"] = "id"
        for flag in ("permission_denied", "execution_skipped", "outcome_unknown"):
            receipt.metadata[flag] = True
            assert page.collected(receipt) is None
            del receipt.metadata[flag]
        lane.record(wait, receipt)
        assert lane.answer == "实际标题"
    asyncio.run(scenario())


@pytest.mark.parametrize("signal", ["abort", "cancel"])
def test_abort_and_cancellation_drain_the_whole_wave(signal):
    async def scenario():
        turn = make_turn()
        agents = {1, 2, 3, 4}
        ready = asyncio.Event()
        started, closed = set(), set()
        async def dispatch(n, _):
            started.add(n)
            if started == agents:
                ready.set()
            try:
                await asyncio.Event().wait()
            finally:
                closed.add(n)
        batch = Obj(turn=turn, assistant=Obj(tool_calls=agents))
        group = asyncio.create_task(_collect(batch, Obj(dispatch=dispatch)))
        await asyncio.wait_for(ready.wait(), 1)
        if signal == "abort":
            turn.engine.agent._abort_event.set()
        else:
            group.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(group, 1)
        assert closed == agents
    asyncio.run(scenario())


def test_steering_rearms_after_empty_claim_and_joins_accepted_pages(monkeypatch):
    monkeypatch.setenv("TCODE_STEER_TOOL_INTERRUPT_ENABLED", "1")

    async def scenario():
        turn = make_turn()
        started = asyncio.Event()
        owner = turn.engine.agent
        owner._guidance_owner_id = "owner"

        async def wait_for_steer(**kwargs):
            assert kwargs["turn_id"] == turn.turn_id and kwargs["session_id"] == owner.session_id
            await started.wait()
            return True

        owner._guidance_port = Obj(wait_for_steer=wait_for_steer)
        turn.engine._claim_pending_guidance = AsyncMock(side_effect=[[], ["new"]])
        gui = ParallelGui(turn, inventory(REQUEST), True, True)
        route = bound()[2]
        page = TurnPage(route.program, _program(route.program), parent_id="session", turn_id=turn.turn_id)
        gui.lanes[route.index] = Lane(route, page=page)
        stopped = []

        async def work(key):
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0)
                stopped.append(key)

        page.job = asyncio.create_task(work("web"))

        async def dispatch(n, _):
            started.set()
            await work(n)

        gui.dispatch = dispatch
        batch = Obj(turn=turn, assistant=Obj(tool_calls=[1, 2]))
        tasks, claimed = await asyncio.wait_for(_collect(batch, gui), 1)
        assert claimed == ["new"] and turn.engine._claim_pending_guidance.await_count == 2
        assert all(t.cancelled() for t in tasks) and page.job.cancelled()
        assert set(stopped) == {1, 2, "web"}
        await gui.close()
        assert len(stopped) == 3
    asyncio.run(scenario())


def test_main_decision_plans_once_ignores_budget_hints_and_retires_on_new_user(monkeypatch):
    from tcode_agent.harness.model.invocation import _next_decision

    planner = AsyncMock(return_value=bound())
    monkeypatch.setattr("tcode_agent.harness.gui_parallel.plan", planner)
    cleanup = AsyncMock()
    monkeypatch.setattr("tcode_agent.harness.gui_parallel.finalize_computer_task", cleanup)

    async def scenario():
        turn = make_turn()
        engine = turn.engine
        engine.agent._call_llm = AsyncMock(return_value=("new", None, None))
        gui = engine._gui_plan = ParallelGui(turn, inventory(REQUEST), True, True)
        catalog = tools("task_wait")
        _, calls, _ = await _next_decision(engine, catalog, 1)
        assert [c["function"]["name"] for c in calls] == ["computer_discover"]*2 + ["task"]*2
        assert all(not c["function"]["arguments"]["wait"] for c in calls[2:])
        engine.agent._call_llm.assert_not_awaited()
        for purpose in ("turn_budget_boundary", "tool_budget_boundary"):
            engine.agent.messages.append(Message(role="user", id=purpose, content="budget",
                                                 metadata={"internal": True, "purpose": purpose}))
            assert gui.current()
        engine.agent.messages.append(Message(role="user", id="other", content="只读网页就好"))
        assert await _next_decision(engine, catalog, 2) == ("new", None, None)
        assert gui.closed and not gui.pending and cleanup.await_count == 2
        assert planner.await_count == engine.agent._call_llm.await_count == 1
    asyncio.run(scenario())


@pytest.mark.parametrize("change", ["target", "budget", "permission_at_checkpoint"])
def test_invalid_wave_cannot_dispatch_or_leave_an_earlier_web_worker_running(monkeypatch, change):
    from tcode_agent.harness.turn import gui_batch

    monkeypatch.setattr(gui_batch.sources, "check_request", lambda *a, **kw: (None, None))
    monkeypatch.setattr("tcode_agent.harness.gui_parallel.finalize_computer_task", AsyncMock())

    async def scenario():
        turn = make_turn()
        turn.tool_count = turn.iteration = 2
        gui = ParallelGui(turn, inventory(REQUEST), True, True)
        gui.dispatch = AsyncMock()
        gui.needed.add("task_wait")
        route = bound()[2]
        page = TurnPage(route.program, _program(route.program), parent_id="session", turn_id=turn.turn_id)
        page.job = asyncio.create_task(asyncio.Event().wait())
        gui.lanes = {1: native_lane(), route.index: Lane(route, page=page)}
        catalog = tools("task_wait")
        _, raw, _ = await gui.propose(catalog)
        assert len(raw) == 1 and raw[0]["function"]["name"] == "computer_element_action"
        call = ToolCall(raw[0]["function"]["name"], raw[0]["id"], raw[0]["function"]["arguments"])
        batch = Obj(turn=turn, step=Obj(tools=catalog), assistant=Obj(id="asst", tool_calls=[call]))
        states = []

        async def checkpoint(*, state, **kw):
            states.append(state)
            assert kw["pending_tool_calls"] == [call]
            turn.engine.agent._is_tool_enabled_for_agent = lambda name: name != "task"

        turn.engine.agent._current_time = lambda: 0
        turn.engine._persist_turn_state = checkpoint
        turn.engine._append_skipped_tool_result = lambda c, **kw: kw["boundary_kind"]
        interrupted = []
        turn.engine._has_tool_result_for_call = lambda uid: False
        turn.engine._append_interrupted_tool_result = lambda c, **kw: interrupted.append(c)
        if change == "target":
            call.arguments["element_id"] = "other"
        if change == "budget":
            turn.max_tools = turn.tool_count
        try:
            if change == "permission_at_checkpoint":
                with pytest.raises(asyncio.CancelledError):
                    await gui_batch.run_wave(batch, gui)
                assert states == ["executing_tool", "interrupted"] and interrupted == [call]
            else:
                assert await gui_batch.run_wave(batch, gui) == ["gui_scope"]
                assert not states and turn.tool_count == 2
                assert gui.lanes[route.index].failure and page.job.cancelled()
        finally:
            await gui.close()
        gui.dispatch.assert_not_awaited()
        assert page.job.cancelled() and not gui.pending
    asyncio.run(scenario())


def test_parallel_wave_checkpoints_before_work_and_reports_in_request_order(monkeypatch):
    from tcode_agent.harness.turn import gui_batch

    async def scenario():
        turn = make_turn()
        turn.user.content = f"请帮我看看 {A} 和 {B} 的页面标题。"
        turn.iteration, turn.tool_count = 1, 0
        turn.pending = AsyncMock(return_value=[])
        turn.engine.agent._current_time = lambda: 1
        turn.engine._should_end_turn_for_tool_result = lambda *_: False
        gui = ParallelGui(turn, inventory(turn.user.content), False, True)
        catalog = tools()
        _, raw, _ = await gui.propose(catalog)
        calls = [ToolCall(c["function"]["name"], c["id"], c["function"]["arguments"]) for c in raw]
        assert len(calls) == 2
        batch = Obj(turn=turn, step=Obj(tools=catalog, browser_route=""),
                    assistant=Obj(id="asst", tool_calls=calls))
        second = asyncio.Event()
        events = []

        async def persist(**kw):
            assert kw["state"] == "executing_tool" and kw["pending_tool_calls"] == calls
            assert turn.tool_count == 2
            events.append("saved")

        async def dispatch(batch, call, *, checkpointed):
            assert checkpointed and events[0] == "saved"
            index = calls.index(call)
            if not index:
                await second.wait()
            else:
                second.set()
            events.append(f"returned-{index}")
            return ToolResult("r", "", metadata={"subagent": "browser", "outcome_status": "completed",
                "child_outcome_status": "completed", "verified_browser_answer": f"标题{index}"}), None

        async def commit(batch, i, call, result, intercepted, origin):
            assert call == calls[i]
            assert result.metadata["gui_lane"] == {"index": i+1, "width": 2, "kind": "web"}
            events.append(f"committed-{i}")
            return Obj(call=call, result=result, message=i, method_stop=False, recovery_boundary=False,
                       allow_preparation=False)

        turn.engine._persist_turn_state = persist
        monkeypatch.setattr(gui_batch.sources, "check_request", lambda *a, **kw: (None, None))
        monkeypatch.setattr(gui_batch, "_dispatch", dispatch)
        monkeypatch.setattr(gui_batch, "commit", commit)
        assert await asyncio.wait_for(gui_batch.run_wave(batch, gui), 1) == [0, 1]
        assert events == ["saved", "returned-1", "returned-0", "committed-0", "committed-1"]
        report, more, _ = await gui.propose(catalog)
        assert not more and not gui.incomplete and report.index("标题0") < report.index("标题1")
        await gui.close()
    asyncio.run(scenario())
