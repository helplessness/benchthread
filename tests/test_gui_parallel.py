"""Main-turn planning, native evidence and ownership. No network or real GUI."""
import asyncio
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock
from uuid import uuid4

from tcode_agent.harness.gui_parallel import ParallelGui
from tcode_agent.harness.gui_plan import bind_plan, inventory
from tcode_agent.providers.base import ToolDefinition
from tcode_agent.types import Message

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
