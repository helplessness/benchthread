"""Tool names in data and documentation are not claims of execution."""
import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tcode_agent.guard import check_hallucinated_tool_refs, public_outcome_projection
from tcode_agent.guard.outcome_guard import OutcomeValidationResult
from tcode_agent.types import Message, ToolCall, ToolState

TOOLS = {"task", "read", "write", "edit", "browser", "intelligent_page", "websearch", "webfetch", "canvas"}


def receipt(name, *, state=ToolState.COMPLETED, action=None, **metadata):
    args = {"action": action} if action else {}
    return Message("tool", "result", [ToolCall(name, "id", args, state=state, metadata=metadata)])


@pytest.mark.parametrize("text", [
    '{"worse":["task"],"added":["browser","read"],"removed":["write"]}',
    '这里的 `task` 是一条测试记录，和 `read`、`write` 一样是字段值。',
    'task,passed,run\nread,8,9\nwrite,2,3',
    '编辑 src/task.ts 后，给 tcode_agent/tools/builtin/task.py 加了测试。',
    'You can read the task, edit comments and write a report in a browser.',
    'Run the task again, then use websearch or webfetch.',
    'The task completed. The browser tab is active.',
    '下一步建议调用 `task` 和 `webfetch`。需要时我可以使用 browser。',
    '要不要调用 task 工具？如果调用 websearch 后仍失败，请检查代理。',
    '我没有调用 `task`、read 或 browser，本轮并未使用 websearch。',
    'I did not actually call task, read or websearch. The browser was not used.',
    '如果你看到“我已调用 task”，请先检查一下。',
    '上轮我已调用 task，本次只整理上次 websearch 返回的结果。',
    'I used the browser in the previous turn. No tools were used this time.',
    '上一轮的日志里写着 task 返回了 3 条记录。',
    '示例：我已经调用了 task。',
    '```text\n我已调用 task。\n```\n这只是一段示例。',
    '> 我已调用 task\n这是用户提供的原文。',
    '`task` 工具用于分配子任务，`read` 用来读取文件。',
    'I used task.json for the test. I read the task description.',
    '已使用 task_id 字段和 task-runner，不需要调用工具。',
    '我已读取 /work/task.txt。表格中的 task 列为 0。',
    '完成了任务，标记为 task done。',
    '没有实际调用过 webfetch，所以无法确认。',
    '`task` 尚未运行。`browser` 没有被调用。',
    'I have never used the task tool.',
])
def test_tool_words_in_data_instructions_history_and_negations_are_quiet(text):
    assert check_hallucinated_tool_refs(text, [], TOOLS) is None


@pytest.mark.parametrize(("text", "names"), [
    ('我刚刚调用了 `task`。', {'task'}),
    ('本轮使用了 **websearch** 工具。', {'websearch'}),
    ('我已通过 webfetch 查到原文。', {'webfetch'}),
    ('已执行 read 工具，随后我调用了 write。', {"read", "write"}),
    ('我已调用了 task 和 websearch，未使用 browser。', {"task", "websearch"}),
    ('未调用 task，但我确实调用了 webfetch。', {'webfetch'}),
    ('上次我调用了 task。这次我使用了 browser。', {'browser'}),
    ('task 工具返回了三项结果。', {'task'}),
    ('根据 websearch 返回的结果，数值为 3。', {'websearch'}),
    ('I invoked `TASK` and webfetch.', {'task', 'webfetch'}),
    ('I have used the browser tool.', {'browser'}),
    ('The websearch tool was called in this turn.', {'websearch'}),
    ('webfetch returned two matches.', {'webfetch'}),
    ('```js\ntask()\n```\nI used the websearch tool.', {'websearch'}),
])
def test_actual_claims_without_receipts_are_still_reported(text, names):
    msg = check_hallucinated_tool_refs(text, [], TOOLS)
    assert msg and '本轮' in msg and '记录' in msg and '凭空' not in msg
    assert {key for key in TOOLS if key in msg} == names


def test_completed_and_nested_receipts_preserve_tool_action_boundaries():
    delegated = receipt("task", tool_trace=[{"tool_name": "browser"}], tools_used=["read"])
    assert check_hallucinated_tool_refs("我调用了 task、browser 和 read。", [delegated], TOOLS) is None
    actions = [receipt("intelligent_page", action="read"), receipt("canvas", action="edit")]
    assert check_hallucinated_tool_refs("我使用了 intelligent_page read，已用 edit 修改当前画布。", actions, TOOLS) is None
    assert "read" in check_hallucinated_tool_refs("我调用了 read 工具。", actions, TOOLS)
    assert check_hallucinated_tool_refs("已调用 read。", [receipt("read", state=ToolState.ERROR)], TOOLS) is None
    assert check_hallucinated_tool_refs("已调用 read。", [], TOOLS, min_name_len=5) is None


@pytest.mark.parametrize("call", [receipt("task", execution_skipped=True), receipt("task", synthetic=True),
                                  receipt("task", state=ToolState.SKIPPED), receipt("task", permission_denied=True)])
def test_skipped_or_synthetic_receipts_are_not_a_call(call):
    assert check_hallucinated_tool_refs("已调用 task。", [call], TOOLS)


@pytest.mark.parametrize("structured", [False, True])
@pytest.mark.parametrize("claim", [False, True])
def test_warnings_only_reach_verification_and_events(monkeypatch, claim, structured):
    from tcode_agent.harness.engine import AgentHarnessEngine

    monkeypatch.setenv("TCODE_FINAL_ANSWER_GUARD", "true")
    monkeypatch.setenv("TCODE_HALLUCINATION_MIN_TOOL_NAME_LEN", "4")
    content = '我调用了 task，已完成。' if claim else '{"worse": ["task"], "equal": ["read"]}'
    msg = Message("assistant", content, metadata={"preserved": True})
    # A call in an older turn cannot vouch for a new execution claim.
    agent = SimpleNamespace(messages=[receipt("task"), Message("user", "请核对表格"), receipt("read"), msg],
                            _output_format={"type": "json_schema"} if structured else None, _last_outcome_validation={})
    engine = SimpleNamespace(agent=agent, _append_session_event=Mock())
    result = asyncio.run(AgentHarnessEngine._check_final_answer_guards(
        engine, msg, turn_start_index=1, turn_id="t", user_message_id="u", iteration=2))
    assert result is None and msg.content == content and msg.metadata["preserved"]
    validation = OutcomeValidationResult(verdict="pass", advisory=True, verification_status="VERIFIED", confidence=.94)
    AgentHarnessEngine._merge_delivery_findings(engine, msg, validation)
    assert validation.verification_status == "VERIFIED" and validation.confidence == .94
    if not claim:
        engine._append_session_event.assert_not_called()
        assert not validation.warnings
        return
    engine._append_session_event.assert_called_once()
    assert engine._append_session_event.call_args.args == ("turn.hallucinated_tool_warning",)
    warning = engine._append_session_event.call_args.kwargs["payload"]["warning"]
    assert "task" in warning and validation.warnings == [warning]
    finding, = public_outcome_projection(agent._last_outcome_validation)["findings"]
    assert finding["status"] == "unverified" and warning == finding["reason"]
