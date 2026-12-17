"""Replay tool decisions through the real prompt, turn and public-event paths."""
import asyncio
import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from tcode_agent.agent.agent import Agent
from tcode_agent.guard.outcome_guard import OutcomeValidationResult
from tcode_agent.harness.prompt_builder import AgentPromptBuilder
from tcode_agent.providers.base import ChatMessage, ChatResponse, ToolDefinition
from tcode_agent.session.manager import SessionManager
from tcode_agent.types import AgentInfo, Message, ToolCall, ToolResult, ToolState


@pytest.fixture
def agent(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for key in ("TCODE_WORKDIR", "TCODE_CONFIG_ROOT"):
        monkeypatch.setenv(key, str(tmp_path))
    monkeypatch.setattr(SessionManager, "_sessions", {})
    monkeypatch.setattr(SessionManager, "_lock", None)
    session = asyncio.run(SessionManager.create(workdir=str(tmp_path), agent_name="build"))
    provider = SimpleNamespace(name="fixture", supports_text_delta_stream=True)
    actor = Agent(AgentInfo(name="build", steps=16), provider, session.id, str(tmp_path))
    actor._frontend_stream = True
    monkeypatch.setattr(actor._engine, "_validate_outcome_candidate",
                        AsyncMock(return_value=OutcomeValidationResult("pass")))
    return actor


def replay(agent, monkeypatch, steps, final):
    """Only the provider and tool responses are scripted. No file or network tools run."""
    requests, events = [], []
    agent.set_agent_event_emitter(events.append)
    tools = [ToolDefinition(name, "", {}, provider_id="tcode.builtin")
             for name in dict.fromkeys(step[1] for step in steps)]
    monkeypatch.setattr(agent._engine, "_safe_get_tool_definitions", AsyncMock(return_value=tools))

    async def model(*, messages, on_text_delta, **kwargs):
        index = len(requests)
        requests.append(messages)
        calls = None
        text = final
        if index < len(steps):
            text, name, args, _ = steps[index]
            calls = [{"id": f"c{index}", "function": {"name": name, "arguments": args}}]
        if text:
            await on_text_delta(text[:3])
            await on_text_delta(text[3:])
        return ChatResponse(content=text, tool_calls=calls, finish_reason="tool_calls" if calls else "stop")

    async def execute(call):
        result = steps[int(call.call_id[1:])][3]
        call.state = ToolState.ERROR if result.error else ToolState.COMPLETED
        call.output, call.error, call.metadata = result.output, result.error, result.metadata
        return result

    monkeypatch.setattr(agent._prompt_builder, "_provider_chat", model)
    monkeypatch.setattr(agent, "_execute_tool", execute)

    async def run():
        return [msg async for msg in agent._engine.run_stream("核对文档中表格的列和数值。")]

    messages = asyncio.run(run())
    assert len(requests) == len(steps) + 1
    assert messages[-1].content == final and not messages[-1].presentation
    assert [m.tool_calls[0].call_id for m in messages if m.role == "tool"] == [
        f"c{i}" for i in range(len(steps))]
    return requests, messages, [event for event in events if event["kind"] == "model_output"]


@pytest.mark.parametrize("workflow", [False, True])
def test_progress_between_silent_calls_and_evidence_boundaries(agent, monkeypatch, workflow):
    if workflow:
        agent._active_tool_trace_context = {"workflow_run_id": "fixture"}
    start = "提取的文字可能错列，先对照原页，避免把数字归到错误的列。"
    change = "原来的转换方式缺少组件，改用本机已有的方式保留页面布局。"
    located = "原路径没有找到文档，已定位到上传目录，可以重新导出页面。"
    limit = "页面已经导出，但还没看到图里的列名。先核对可读取的题录。"
    final = "题录一致，表格列和数值尚未核对。"
    exports = [{"path": f"out/{i}.png"} for i in range(3)]
    steps = [
        (start, "exec", {"command": "parameters"}, ToolResult("", "parameter list")),
        ("", "exec", {"command": "probe"}, ToolResult("", "version")),
        ("", "read", {"filePath": "notes"}, ToolResult("", "page references")),
        ("", "skill_run", {}, ToolResult("", "", error="ModuleNotFoundError: helper")),
        (change, "exec", {"command": "probe2"}, ToolResult("", "ModuleNotFoundError resolved")),
        ("", "exec", {"command": "export"}, ToolResult("", "", error="FileNotFoundError: input")),
        (located, "exec", {"command": "export2"}, ToolResult("", "images", {"published_outputs": exports})),
        (limit, "exec", {"command": "title"}, ToolResult("", "matching title")),
    ]
    requests, messages, events = replay(agent, monkeypatch, steps, final)
    prose = [start, change, located, limit]
    assert [m.content for m in messages if m.presentation == "commentary"] == prose
    assert [m.content for m in messages if m.role == "assistant" and m.tool_calls] == [s[0] for s in steps]
    completed = [e for e in events if e["status"] == "completed"]
    assert [e["content"] for e in completed] == [*prose, final]
    assert [e["presentation"] for e in completed] == ["commentary"] * len(prose) + ["final"]
    for event in completed:
        assert "".join(e["delta"] for e in events if e["status"] == "streaming"
                       and e["message_id"] == event["message_id"]) == event["content"]
    assert "最近 3 条工具结果" in requests[3][0].content
    assert "最近有操作未完成" in requests[4][0].content
    assert "最近有操作未完成" not in requests[5][0].content
    assert "最近有操作未完成" in requests[6][0].content
    assert "FileNotFoundError" not in requests[6][0].content
    assert any(m.role == "tool" and "FileNotFoundError" in m.content for m in requests[6])
    for prompt in requests[7:]:
        assert any(m.tool_call_id == "c6" and "没有附带可见图像" in m.content for m in prompt)
    assert [m.content for m in requests[-1] if m.role == "assistant"] == [s[0] for s in steps]
    assert next(m for m in messages if m.role == "tool" and m.tool_calls[0].call_id == "c6").content == "images"


@pytest.mark.parametrize("count,vision,expected", [
    (1, True, ""), (2, True, ""), (3, True, "附带的图像少于导出的图片"),
    (1, False, "没有附带可见图像"),
])
def test_image_boundary_tracks_actual_input(tmp_path, monkeypatch, count, vision, expected):
    pixel = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jgckAAAAASUVORK5CYII=")
    paths = [tmp_path / f"page-{i}.png" for i in range(count)]
    for path in paths:
        path.write_bytes(pixel)
    call = ToolCall("exec", "export", {}, state=ToolState.COMPLETED, metadata={
        "published_outputs": [{"path": path.name} for path in paths],
        "model_images": [{"path": str(path)} for path in paths],
    })
    builder = AgentPromptBuilder(SimpleNamespace(workdir=str(tmp_path)))
    monkeypatch.setattr(builder, "_configured_image_input_support", lambda: vision)
    output = Message("tool", "exported", [call])
    receipt = builder._tool_chat_message_for_prompt(output, tool_call_id=call.call_id)
    request = ChatMessage("assistant", "", tool_calls=[{"id": call.call_id, "function": {"name": "exec"}}])
    sent, _, _ = builder._assemble_tool_image_input([request, receipt], [receipt])
    assert sum(len(m.images or []) for m in sent) == (min(count, 2) if vision else 0)
    if expected:
        assert expected in receipt.content
    else:
        assert receipt.content == "exported"
    assert output.content == "exported"


def test_public_receipt_does_not_replay_the_action_or_change_the_tool_chain(agent, monkeypatch):
    steps = [
        ("先确认是否已有结果，避免重复生成。", "glob", {"pattern": "report.csv"}, ToolResult("", "", {"count": 0})),
        ("", "glob", {"pattern": "report.csv"}, ToolResult("", "", {"count": 0})),
    ]
    requests, messages, events = replay(agent, monkeypatch, steps, "当前范围内没有找到报告。")
    commentary = [m for m in messages if m.presentation == "commentary"]
    assert len(commentary) == 2
    assert commentary[0].content == steps[0][0]
    assert "report.csv" in commentary[1].content
    assert commentary[1].metadata["public_commentary"][0]["source_refs"] == ["c0"]
    assert [m.id for m in commentary] == [
        event["message_id"] for event in events if event["presentation"] == "commentary"]
    assert "已向用户展示" in requests[1][0].content
    assert [m.content for m in requests[-1] if m.role == "assistant"] == [steps[0][0], ""]


def test_handoff_still_reports_actual_status_without_inventing_an_action(agent, monkeypatch):
    engine = agent._engine
    monkeypatch.setattr(engine, "_persist_turn_state", AsyncMock())
    agent.messages = [Message("user", "先停下，改查另一个文件。", metadata={"guidance_handoff": {
        "previous_tool": {"outcome": "stop_unconfirmed"}, "skipped_tool_count": 1,
    }})]
    msg = asyncio.run(engine._record_assistant_response(
        response_content=" ", tool_calls=[{"id": "new", "function": {"name": "read", "arguments": {}}}],
        model_response=ChatResponse(content=""), stream_message_id="m", streamed=False,
        turn_id="t", user_message_id="u", iteration=2,
    ))
    assert msg.presentation == "commentary" and "还没确认" in msg.content
    assert "旧计划" in msg.content and "读取相关文件" not in msg.content
    assert msg.tool_calls[0].call_id == "new"


def test_context_respects_user_boundaries_and_output_contracts():
    failed = ToolCall("exec", "a", {}, state=ToolState.ERROR, error="private diagnostic")
    messages = [
        Message("user", "上一次请求"),
        Message("assistant", "先比较两份记录。", [failed], presentation="commentary"),
        Message("tool", "private diagnostic", [failed]),
        Message("user", "internal", metadata={"internal": True, "purpose": "tool_budget_boundary"}),
    ]
    agent = SimpleNamespace(messages=messages)
    builder = AgentPromptBuilder(agent)
    tools = [ToolDefinition("read", "", {})]
    section = builder._assemble_public_action_commentary_section
    assert "最近有操作未完成" in section("", tools)
    assert "private diagnostic" not in section("", tools)
    messages.insert(2, Message("assistant", "发现已展示", presentation="commentary",
                               metadata={"public_commentary": [{"topic": "first"}]}))
    hint = builder._commentary_continuation()
    assert "已向用户展示" in hint and "最近有操作未完成" in hint
    assert section("prefix", []) == "prefix"
    agent._output_format = {"type": "json_schema"}
    assert section("prefix", tools) == "prefix"
    agent._output_format = None
    messages.append(Message("user", "改做新的工作", metadata={"guidance_handoff": {"changed": True}}))
    assert not builder._commentary_continuation()
    messages[-1] = Message("user", "下一轮")
    assert not builder._commentary_continuation()
    call = ToolCall("read", "r", {}, state=ToolState.COMPLETED)
    messages.append(Message("tool", "preload", [call]))
    assert not builder._commentary_continuation()
    messages.extend([Message("assistant", "", [call]), Message("tool", "record", [call])])
    assert "首批操作没有附带说明" in builder._commentary_continuation()


def test_budget_pressure_keeps_only_public_anchor_and_current_evidence():
    from tcode_agent.context.builder import ModelContextBuilder, _message_chars

    call = ToolCall("exec", "a", {"command": "large argument " * 200}, state=ToolState.COMPLETED)
    user = Message("user", "对比两组记录", id="u")
    start = Message("assistant", "先对照日期范围。", [call], id="s", presentation="commentary",
                    metadata={"reasoning_content": "opaque", "reasoning_blocks": [{"type": "private"}]})
    later = ToolCall("read", "b", {}, state=ToolState.COMPLETED)
    history = [user, start, Message("tool", "data" * 800, [call], id="out"),
               Message("assistant", "", [later], id="b"), Message("tool", "newest", [later], id="end")]
    builder = ModelContextBuilder()
    selected = builder._fit_budget(history, target_tokens=500)
    assert sum(map(_message_chars, selected)) <= 2000
    assert selected[0].content == user.content and selected[-1].content == "newest"
    anchor, = [m for m in selected if m.id == start.id]
    assert anchor.role == "assistant" and start.content in anchor.content
    assert not anchor.tool_calls and not anchor.metadata
    assert start.tool_calls and start.metadata["reasoning_content"] == "opaque"
    assert builder._fit_budget(history, target_tokens=4000) == history


def test_workflow_only_shows_current_progress_once(monkeypatch):
    from tcode_agent.server.workflow_api import _workflow_run_reply, _workflow_status_message_id
    from tcode_agent.workflow.models import WorkflowRun, WorkflowStageTemplate, WorkflowTemplate

    template = WorkflowTemplate("example", "Example", "test", stages=[
        WorkflowStageTemplate("compare", "比对", "generalist", "agent")])
    run = WorkflowRun.from_template(run_id="run", template=template, session_id="session")
    stage = run.stage_states[0]
    run.current_stage_id, stage.status, stage.attempt = stage.stage_id, "running", 1
    stage.metadata["narration"] = {"goal": "核对两份记录"}
    saved = Message("assistant", "", id=_workflow_status_message_id(run))
    monkeypatch.setattr(SessionManager, "get", AsyncMock(return_value=SimpleNamespace(messages=[saved])))
    text = "两份记录的日期范围不同，先统一口径。"
    update = {"topic": "model-commentary:a", "text": text, "source": "model_commentary"}
    assert "核对两份记录" in asyncio.run(_workflow_run_reply(run))[0]
    body, saved.metadata = asyncio.run(_workflow_run_reply(run, progress_updates=[update]))
    assert body.count(text) == 1 and "正在核对" not in body
    body, meta = asyncio.run(_workflow_run_reply(run, progress_updates=[{**update, "topic": "model-commentary:b"}]))
    assert not meta["_progress_changed"] and body.count(text) == 1
    body, _ = asyncio.run(_workflow_run_reply(run, transient_update="已安排重试。"))
    assert text in body and "已安排重试。" in body
    stage.status = "waiting_external_job"
    body, _ = asyncio.run(_workflow_run_reply(run))
    assert "正在等待外部任务" in body and text in body
    stage.status = "running"
    stage.attempt = 2
    body, meta = asyncio.run(_workflow_run_reply(run, progress_updates=[update]))
    assert meta["_progress_changed"] and "已取代" in body
    assert [entry["attempt"] for entry in meta["workflow_commentary"]] == [1, 2]


def test_workflow_lease_renewal_does_not_publish_another_update(monkeypatch):
    from tcode_agent.server import workflow_api

    renew = Mock(side_effect=[True, True, False])
    send = AsyncMock()
    monkeypatch.setattr(workflow_api, "asyncio", SimpleNamespace(sleep=AsyncMock()))
    monkeypatch.setattr(workflow_api.WorkflowRunManager, "refresh_stage_running_lease", renew)
    monkeypatch.setattr(workflow_api, "_send_workflow_assistant_message", send)
    monkeypatch.setattr(workflow_api.WorkflowRunManager, "get", Mock(return_value=SimpleNamespace(stage_states=[])))
    asyncio.run(workflow_api._workflow_stage_running_lease_heartbeat(
        run_id="run", stage_id="compare", lease_id="test", ttl_seconds=180, workdir="fixture"))
    assert renew.call_count == 3
    send.assert_not_awaited()
