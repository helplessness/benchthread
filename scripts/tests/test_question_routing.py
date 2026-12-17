from types import SimpleNamespace

import pytest

from tcode_agent.context.tool_router import ToolDefinitionRouter


def routed(names, goal, budget=8000):
    tools = [SimpleNamespace(name=name) for name in names.split()]
    result = ToolDefinitionRouter(enabled=True, minimum_tools=1, budget_tokens=budget).route(
        tools, messages=[], goal=goal)
    return [tool.name for tool in result.tools], result.reason


@pytest.mark.parametrize("goal", ["帮我查文献，比较这两个结构", "修改这个 Python 文件", "打开浏览器搜索文献"])
def test_execution_keeps_admitted_question_even_under_budget_pressure(goal):
    assert "question" in routed("read question grep inspect_file websearch", goal, 1)[0]
    assert "question" not in routed("read grep inspect_file websearch", goal)[0]


def test_question_does_not_enable_tools_for_text_or_hide_unknown_catalog():
    assert not routed("read question grep", "不要调用任何工具，解释这句话")[0]
    names, reason = routed("thirdparty_x question", "修改这个 Python 文件")
    assert names == ["thirdparty_x", "question"] and reason == "no_safe_match_keeps_full_catalog"


@pytest.mark.parametrize("goal", [
    "改写两种标题，先让我在 A 和 B 之间选一个，我确认后再给完整稿",
    "先问我准备采用哪种语气，我回答后再润色",
    "Rewrite for a different audience, but wait for my choice before drafting.",
])
def test_text_deliverable_keeps_only_admitted_question_for_user_owned_choice(goal):
    router = ToolDefinitionRouter(enabled=True, minimum_tools=12, budget_tokens=1)
    assert not router.should_skip_catalog(messages=[], goal=goal)
    tools = [SimpleNamespace(name=name) for name in ["read", "question", "exec"]]
    result = router.route(tools, messages=[], goal=goal)
    assert [tool.name for tool in result.tools] == ["question"]
    assert not router.route(tools[:1], messages=[], goal=goal).tools


@pytest.mark.parametrize("goal", [
    "改写一段标题，不用等我确认",
    "请润色这句：我们明天开始。",
    "不要调用任何工具，先让我在 A 和 B 之间选一个",
    "Rewrite this, don't wait for my choice.",
])
def test_plain_or_explicitly_tool_free_chat_keeps_fast_path(goal):
    assert ToolDefinitionRouter(enabled=True).should_skip_catalog(messages=[], goal=goal)
    assert not routed("read question exec", goal)[0]


@pytest.mark.parametrize("model", ["gpt-5", "claude", "gemini", "deepseek"])
def test_material_choices_policy_is_in_each_assembled_prompt(model, monkeypatch):
    from tcode_agent.agent.agent import Agent
    agent = object.__new__(Agent)
    agent.provider = SimpleNamespace(model=model)
    agent._execution_profile = agent._active_structure_context = None
    monkeypatch.setattr(agent, "_build_skill_recommendation_prompt", lambda: "")
    prompt = agent._get_system_prompt()
    assert prompt.count("先从已有对话、附件和获准读取的资料查明事实") == 1
    assert "提问不代替人工审核或结果验收" in prompt
    assert "不依赖该步骤的已授权工作，就继续做" in prompt
    assert "在执行依赖它的步骤前用可用的 `question` 问清楚" in prompt
    assert "用可观察结果核实阻碍是否解除" in prompt
    assert "先取得选择，再只交付所选分支" in prompt
    assert "不要把“请回复 A 或 B”写成最终答复" in prompt
    assert "普通聊天、比较备选、已委托你决定或已给出选择时，不为此弹卡" in prompt
    assert "只有有明确依据时才标推荐" in prompt


def test_independent_choices_return_in_one_question_card():
    import asyncio
    import json
    from tcode_agent.tools.base import ToolContext
    from tcode_agent.tools.builtin.question import QuestionTool

    cards = []
    def answer(card):
        cards.append(card)
        return json.dumps({"baseline": "上一季度", "audience": "运营团队"})

    questions = [{"id": "baseline", "question": "以哪个时期为对照？", "type": "single",
                  "options": ["上个月", "上一季度"], "recommended_option": "上个月"},
                 {"id": "audience", "question": "结论是给谁看的？", "recommended_option": "运营团队"}]
    ctx = ToolContext("session", "msg", "agent", None, extra={"__question_ask__": answer})
    result = asyncio.run(QuestionTool().execute({"questions": questions}, ctx))
    assert len(cards) == 1 and cards[0]["type"] == "batch"
    assert cards[0]["questions"][0]["recommended_option"] == "上个月"
    assert "recommended_option" not in cards[0]["questions"][1]
    assert result.metadata["answers"] == {"baseline": "上一季度", "audience": "运营团队"}


@pytest.mark.parametrize(("suggested", "options", "expected"), [
    (" 青色 ", ["青色", "蓝色"], "青色"),
    (None, ["青色", "蓝色"], None),
    ("建议选青色", ["青色", "蓝色"], None),
    ("青色", ["青色", " 青色 ", "蓝色"], None),
])
def test_question_recommends_one_existing_option_without_providing_an_answer(suggested, options, expected):
    import asyncio
    from tcode_agent.protocol import question_request_event
    from tcode_agent.tools.base import ToolContext
    from tcode_agent.tools.builtin.question import QuestionTool

    def answer(payload):
        wire = question_request_event(request_id="q", session_id="session", question=payload)["question"]
        assert wire.get("recommended_option") == expected
        assert wire.get("default_answer") is None
        return "蓝色"

    ctx = ToolContext("session", "msg", "agent", None, extra={"__question_ask__": answer})
    result = asyncio.run(QuestionTool().execute({"question": "标签用哪种颜色？", "type": "single",
        "options": options, "recommended_option": suggested}, ctx))
    assert result.metadata["selected_option"] == "蓝色"


def test_required_file_can_be_provided_without_expanding_read_access(tmp_path, monkeypatch):
    import asyncio
    from shutil import copyfile
    from tcode_agent.tools.base import ToolContext
    from tcode_agent.tools.builtin.question import QuestionTool
    from tcode_agent.tools.builtin.read import ReadTool

    monkeypatch.delenv("TCODE_DESKTOP_MANAGED", raising=False)
    monkeypatch.setenv("TCODE_ISOLATION_MODE", "development")
    monkeypatch.setenv("TCODE_WORKSPACE_IO_GUARD", "1")
    monkeypatch.setenv("TCODE_WORKSPACE_IO_ALLOW_EXTERNAL_READ", "0")
    workdir = tmp_path / "project"
    workdir.mkdir()
    original = tmp_path / "报告.md"
    original.write_text("只在正文中的观测值：317", encoding="utf-8")

    def provide_file(request):
        assert request["required"] and request["type"] == "custom"
        copyfile(original, workdir / original.name)
        return original.name

    ctx = ToolContext("session", "msg", "agent", None,
                      extra={"workdir": str(workdir), "__question_ask__": provide_file})

    async def verify():
        read = ReadTool()
        denied = await read.execute({"filePath": str(original)}, ctx)
        assert denied.error and not denied.output
        response = await QuestionTool().execute({"question": "请提供报告文件名。"}, ctx)
        result = await read.execute({"filePath": response.metadata["answer"]}, ctx)
        assert not result.error and "只在正文中的观测值：317" in result.output
        assert (await read.execute({"filePath": str(original)}, ctx)).error

    asyncio.run(verify())


@pytest.mark.parametrize("ending", ["answer", "stop", "close", "optional"])
def test_native_question_lifetime(tmp_path, monkeypatch, ending):
    import asyncio
    from unittest.mock import AsyncMock
    from tcode_agent.adapters.native import TCodeNativeBackend
    from tcode_agent.runtime.agent_backend import NormalizedRunInput, RunContext
    from tcode_agent.runtime.interaction_store import InteractionConflictError, InteractionStore

    store = InteractionStore(tmp_path / "gateway.sqlite")
    clock = [1000.]
    monkeypatch.setattr("tcode_agent.runtime.interaction_store.time.time", lambda: clock[0])
    answers = []
    class Agent:
        def set_question_handler(self, handler):
            self.ask = handler

        async def run_stream(self, _):
            answers.append(await self.ask({"question": "选哪一项？", "required": ending != "optional", "timeout_seconds": 300}))
            from tcode_agent.types import Message
            yield Message(id="answer", role="assistant", content=answers[-1])

    async def verify():
        backend = TCodeNativeBackend(interaction_store=store, agent_factory=AsyncMock(return_value=(Agent(), None)))
        ctx = RunContext("t", "u", "w", str(tmp_path), "s", "r", "default", "tcode-native", "req")
        stream = backend.run(NormalizedRunInput(thread_id="s", run_id="r"), ctx)
        event = await anext(stream)
        key = event.interaction_id
        reopened = InteractionStore(store.path)
        clock[0] += 301
        if ending == "optional":
            assert reopened.get(key, owner_key="t:u")["status"] == "expired"
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(anext(stream), 2)
        else:
            assert [q["interaction_id"] for q in reopened.list_pending(owner_key="t:u", session_id="s")] == [key]
            if ending == "answer":
                reopened.resolve(key, owner_key="t:u", resolution={"answer": "乙"})
                assert (await asyncio.wait_for(anext(stream), 2)).type == "interaction.resolved"
                assert any(item.type == "message.finished" for item in [item async for item in stream])
                assert answers == ["乙"]
            else:
                if ending == "stop":
                    await backend.cancel("r", ctx)
                await stream.aclose()
                assert reopened.get(key, owner_key="t:u")["status"] == "cancelled"
                with pytest.raises(InteractionConflictError):
                    reopened.resolve(key, owner_key="t:u", resolution={"answer": "乙"})
                assert not answers
    asyncio.run(verify())


def test_worker_loss_retires_only_its_required_questions(tmp_path, monkeypatch):
    from tcode_agent.runtime.agent_backend import NormalizedRunInput
    from tcode_agent.runtime.interaction_store import InteractionStore
    from tcode_agent.runtime.run_coordinator import AgentRunStore

    clock = [1000.]
    monkeypatch.setattr("tcode_agent.runtime.interaction_store.time.time", lambda: clock[0])
    runs = AgentRunStore(tmp_path / "gateway.sqlite")
    cards = InteractionStore(runs.path)
    runs.reserve(owner_key="t:u", workspace_id="w", run_input=NormalizedRunInput(thread_id="s", run_id="r"),
                 request_digest="digest", client_request_id="")
    def card(session, kind, ttl):
        return cards.create(owner_key="t:u", workspace_id="w", session_id=session, origin_run_id="r",
                            kind=kind, reason=kind, prompt="?", request={}, expires_in_seconds=ttl)["interaction_id"]
    lost, other = card("s", "question", None), card("other", "question", None)
    permission, review = card("s", "permission", 60), card("s", "review", 60)
    clock[0] += 31
    assert runs.recover_stale() == 1
    assert cards.get(lost, owner_key="t:u")["status"] == "cancelled"
    assert {c["interaction_id"] for c in cards.list_pending(owner_key="t:u")} == {other, permission, review}
    clock[0] += 30
    assert {c["interaction_id"] for c in cards.list_pending(owner_key="t:u")} == {other}


@pytest.mark.parametrize("refresh_first", [False, True])
def test_required_question_after_restart_before_lease_expires(tmp_path, monkeypatch, refresh_first):
    from tcode_agent.runtime.agent_backend import NormalizedRunInput
    from tcode_agent.runtime.interaction_store import InteractionConflictError, InteractionStore
    from tcode_agent.runtime.run_coordinator import AgentRunStore

    clock = [1000.]
    monkeypatch.setattr("time.time", lambda: clock[0])
    runs = AgentRunStore(tmp_path / "gateway.sqlite")
    cards = InteractionStore(runs.path)
    def start(session):
        runs.reserve(owner_key="t:u", workspace_id="w", run_input=NormalizedRunInput(thread_id=session, run_id="r"),
                     request_digest="digest", client_request_id="")
        assert runs.try_claim("t:u", session, "r", worker_id=session, lease_seconds=30, max_active=3) == "claimed"
        return cards.create(owner_key="t:u", workspace_id="w", session_id=session, origin_run_id="r",
                            kind="question", reason="test", prompt="?", request={}, expires_in_seconds=None)["interaction_id"]

    lost, live = start("lost"), start("live")
    clock[0] += 1
    assert AgentRunStore(runs.path).recover_stale() == 0
    reopened = InteractionStore(runs.path)
    clock[0] += 20
    assert runs.heartbeat("t:u", "live", "r", worker_id="live", lease_seconds=30)
    clock[0] += 10
    if refresh_first:
        assert [row["interaction_id"] for row in reopened.list_pending(owner_key="t:u")] == [live]
        assert reopened.get(lost, owner_key="t:u")["status"] == "cancelled"
    assert not runs.heartbeat("t:u", "lost", "r", worker_id="lost", lease_seconds=30)
    assert reopened.get(lost, owner_key="t:u")["status"] == "cancelled"
    with pytest.raises(InteractionConflictError, match="cancelled"):
        reopened.resolve(lost, owner_key="t:u", resolution={"answer": "A"})
    assert reopened.get(lost, owner_key="t:u")["status"] == "cancelled"
    assert reopened.resolve(live, owner_key="t:u", resolution={"answer": "B"})[0] == "resolved"


def test_cold_session_summary_exposes_only_live_owned_question_ids(monkeypatch):
    import asyncio
    from tcode_agent.server import sessions_api as api
    from tcode_agent.session.manager import Session
    state = api.ServerState
    owner = dict(tenant_id="t", user_id="u", workspace_id="lab")
    session = Session(id="cold", **owner)
    monkeypatch.setattr(api, "serialize_session_summary", lambda *args, **kw: {})
    monkeypatch.setattr(state, "sessions", {"cold":owner.copy()})
    monkeypatch.setattr(state, "turn_tasks", {})
    monkeypatch.setattr(state, "question_requests", {})
    monkeypatch.setattr(state, "question_futures", {})
    monkeypatch.setattr(state, "permission_futures", {})
    monkeypatch.setattr(state, "permission_requests", {})
    async def verify():
        event = {"request_id":"p1","session_id":"cold","tool_name":"read","arguments":{"path":"example"}}
        state.turn_tasks["cold"] = asyncio.current_task()
        permission = state.create_permission_future("cold","p1",event)
        summary = api._serialize_session_summary(session)
        assert summary["chat_running"]
        assert summary["pending_permission_id"] == "p1" and "arguments" not in str(summary)
        assert state.pending_permission_request("cold") == event
        f = state.create_question_future("cold","q1",{"question":"test"})
        assert api._serialize_session_summary(session)["pending_question_ids"] == ["q1"]
        state.sessions["cold"]["user_id"] = "other"
        assert not api._serialize_session_summary(session).get("chat_running")
        assert not api._serialize_session_summary(session).get("pending_permission_id")
        assert not api._serialize_session_summary(session).get("pending_question_ids")
        state.sessions["cold"]["user_id"] = "u"
        state.turn_tasks.clear()
        assert not api._serialize_session_summary(session)["chat_running"]
        assert state.resolve_permission_future("cold","p1","once") and permission.result()=="once"
        assert not state.pending_permission_request("cold") and not api._serialize_session_summary(session)["pending_permission_id"]
        expired = state.create_permission_future("cold","p1",event)
        expired.cancel()
        assert not state.pending_permission_request("cold") and not state.resolve_permission_future("cold","p1","once")
        f.cancel()
        assert not api._serialize_session_summary(session)["pending_question_ids"]
    asyncio.run(verify())


def test_required_card_survives_optional_timeout_and_wakes_original_turn(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock
    from tcode_agent.server import _shared as api
    from tcode_agent.server.stream_activity import StreamActivityTracker
    from tcode_agent.harness.tool_executor import AgentToolExecutor

    state = api.ServerState
    monkeypatch.setattr(state, "question_requests", {})
    monkeypatch.setattr(state, "question_futures", {})
    monkeypatch.setattr(state, "send_session_event", AsyncMock(return_value=True))
    now = [0.]
    clock = StreamActivityTracker(clock=lambda: now[0])
    handler = api._build_websocket_question_handler("test-session", None, clock)
    executor = object.__new__(AgentToolExecutor)
    executor.agent = SimpleNamespace(_question_handler=handler)
    assert executor._builtin_tool_timeout_seconds("question") == 0

    async def verify():
        now[0] = 2.
        task = asyncio.create_task(handler({"question": "选择标签", "required": True,
            "type": "single", "options": ["青色", "蓝色"], "recommended_option": "青色"}))
        await asyncio.sleep(0)
        [pending] = state.pending_question_requests("test-session")
        assert pending["question"]["recommended_option"] == "青色" and not task.done()
        async def expire(future, *, timeout):
            assert future is not state.question_futures["test-session"][pending["request_id"]]
            future.cancel()
            raise asyncio.TimeoutError
        monkeypatch.setattr(asyncio, "wait_for", expire)
        assert await handler({"question": "显示格式", "required": False, "default_answer": "简洁"}) == "简洁"
        now[0] += 7200
        assert clock.idle_seconds() == 0 and clock.elapsed_seconds() == 2
        assert state.pending_question_requests("test-session") == [pending]
        state.resolve_question_group("test-session", {pending["request_id"]: "蓝色"})
        assert await task == "蓝色"
        now[0] += 3
        assert clock.idle_seconds() == 3 and clock.elapsed_seconds() == 5
        # Explicit cancellation must still remove a pending card.
        stopped = asyncio.create_task(handler({"question": "另一个选择", "required": True}))
        await asyncio.sleep(0)
        stopped.cancel()
        with pytest.raises(asyncio.CancelledError):
            await stopped
        assert not state.pending_question_requests("test-session")
    asyncio.run(verify())
