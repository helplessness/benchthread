"""Focused tests of task-bound wakeups. No real provider, input or desktop."""
import asyncio
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock

import pytest

from tcode_agent.harness import window_replan
from tcode_agent.harness.model.invocation import _next_decision

TARGET = "target_" + "a" * 32
VIEW = {"target_ref": TARGET, "observation_ref": "obs_" + "b" * 32}
AUDIT = {"operation":"observe", "status":"completed_known", "task_id":"task", "epoch":1,
         "generation":1, "timing":{"perception":{"frames":2}}}
INTENT = {"task_id":"task", "turn_id":"turn-1", "text":"切换并检查测试文档"}
TOOLS = [Obj(name="computer_observe", provider_id="tcode.builtin")]


def engine_for_view():
    evidence = {"computer":dict(VIEW), "computer_audit":dict(AUDIT)}
    call = Obj(metadata={"computer_observation":evidence}, arguments={}, tool_name="computer_element_action")
    agent = Obj(session_id="task", _computer_task_intent=dict(INTENT), _abort_event=asyncio.Event(),
                messages=[Obj(role="tool",tool_calls=[call])], _generate_id=lambda:"new-read",
                _is_tool_enabled_for_agent=lambda _:True)
    loop = Obj(disabled=False, close=AsyncMock(), deferred_catalog=False)
    return Obj(agent=agent, _computer_loop=loop, _browser_loop=None, _browser_shortcut=None)


@pytest.mark.parametrize("outcome", ["changed", "revoked"])
def test_live_change_discards_delayed_plan_and_never_writes(monkeypatch, outcome):
    async def run():
        engine = engine_for_view()
        started, drained = asyncio.Event(), asyncio.Event()

        async def decide(tools):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                drained.set()

        async def signal(task, view, mode, ms):
            assert task == "task" and view == VIEW and mode == "plan" and ms <= 3000
            await started.wait()
            return outcome

        engine._computer_loop.decide = decide
        monkeypatch.setattr(window_replan, "computer_broker_client", lambda:Obj(window_signal=signal))
        text, calls, _ = await asyncio.wait_for(_next_decision(engine, TOOLS, 1), 1)
        assert drained.is_set()
        engine._computer_loop.close.assert_awaited_once()
        if outcome == "changed":
            assert not text and len(calls) == 1
            assert calls[0]["function"] == {"name":"computer_observe", "arguments":{
                "operation":"observe", "target_ref":TARGET, "require_image":False}}
        else:
            assert calls is None and text

    asyncio.run(run())
