import pytest

from tcode_agent.server.session_presenter import serialize_session_summary
from tcode_agent.session.manager import Session
from tcode_agent.types import Message


@pytest.mark.parametrize(("status", "extra", "revision", "expected"), [
    ("completed", "async", 1, "completed"),
    ("blocked", "async", 1, "blocked"),
    ("completed", "ordinary", 1, None),
    ("blocked", "async", 2, None),
    ("waiting_external", "async", 1, None),
    (None, "ordinary", 1, None),
])
def test_session_summary_uses_only_the_current_terminal_goal(tmp_path, status, extra, revision, expected):
    metadata = {"last_turn": {"state": "partial", "updated_at": 10}}
    if status is not None:
        metadata["goal_mode"] = {
            "id": "g", "status": status, "objective": "核对原文", "criteria": "引用原文",
            "deadline": 90, "updated_at": 11, "rounds_used": 1, "max_rounds": 4,
            "steps_per_round": 8, "run_ids": ["round-1"], "revision": revision,
        }
    messages = [
        Message(role="user", content="核对原文"),
        Message(role="user", content="目标执行提示", metadata={
            "internal": True, "goal_id": "g", "goal_round_id": "round-1", "goal_revision": 1,
        }),
        Message(role="assistant", content="原文记录"),
    ]
    messages.append(
        Message(role="user", content="一个新的普通聊天问题") if extra == "ordinary"
        else Message(role="user", content="Async Symphony issue finished: fixture", metadata={"internal": True})
    )
    session = Session(id="s", workdir=str(tmp_path), metadata=metadata, messages=messages)
    summary = serialize_session_summary(
        session, default_workdir=str(tmp_path), session_context=None, workdir_name=lambda *_: "test",
    )
    assert summary["goal_terminal_status"] == expected
    assert summary["task_runtime"]["session_outcome_status"] == "partial"
