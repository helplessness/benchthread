import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from tcode_agent.harness.subtask_resume import load_subtask_continuation
from tcode_agent.session.manager import SessionManager
from tcode_agent.types import Message, ToolCall, ToolState


def test_continue_loads_only_saved_work_for_interrupted_turn(monkeypatch):
    parent = SimpleNamespace(
        id="parent", tenant_id="tenant", user_id="user", workspace_id="workspace",
        metadata={"last_turn": {"user_message_id": "original", "state": "interrupted"}},
    )
    message = Message(role="user", content="Read two pages", id="original")
    calls = [
        ToolCall(call_id="opened", tool_name="browser", arguments={"action": "open"},
                 state=ToolState.COMPLETED, output="First page title"),
        ToolCall(call_id="pending", tool_name="browser", arguments={"action": "open"},
                 state=ToolState.ERROR, error="Interrupted"),
    ]
    child = SimpleNamespace(
        id="child", agent_name="browser",
        metadata={
            "supervisor_task": True, "task_child_policy": "persistent",
            "research_parent_context": {"turn_id": "turn-original"},
            "last_turn": {"state": "interrupted"},
        },
        messages=[Message(role="assistant", content="", id="step", tool_calls=calls)],
    )
    unrelated = SimpleNamespace(id="old", metadata={
        **child.metadata, "research_parent_context": {"turn_id": "turn-other"},
    })
    lookup = AsyncMock(return_value=[unrelated, child])
    monkeypatch.setattr(SessionManager, "list", lookup)
    context = asyncio.run(load_subtask_continuation(parent, [message], "继续。"))
    assert context == {"origin": "original", "omitted": 0, "tasks": [{
        "task_id": "child", "agent": "browser", "state": "interrupted",
        "completed_work": [{"tool": "browser", "result": "First page title"}],
    }]}
    lookup.assert_awaited_once_with(
        parent_id="parent", tenant_id="tenant", user_id="user",
        workspace_id="workspace", include_archived=False,
    )
    assert asyncio.run(load_subtask_continuation(parent, [message], "Summarize this")) == {}
    retry = Message(
        role="user", content="继续", id="retry",
        metadata={"subtask_resume_origin": "original"},
    )
    parent.metadata["last_turn"] = {"user_message_id": "retry", "state": "cancelled"}
    assert asyncio.run(load_subtask_continuation(parent, [message, retry], "继续")) == context
    child.metadata["last_turn"] = {"state": "completed"}
    done = [SimpleNamespace(id=f"done-{i}", agent_name="browser", messages=[], metadata=dict(child.metadata))
            for i in range(4)]
    child.metadata["active_turn"] = {"state": "running"}
    lookup.return_value = [*done, child]
    resumed = asyncio.run(load_subtask_continuation(parent, [message, retry], "继续"))
    assert resumed["tasks"][0]["task_id"] == "child" and resumed["tasks"][0]["state"] == "running"
    assert len(resumed["tasks"]) == 4 and resumed["omitted"] == 1
