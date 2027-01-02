"""Public commentary through the real turn loop without a network or subscription."""
import asyncio
from dataclasses import replace
from types import SimpleNamespace as Row
from unittest.mock import AsyncMock

from test_memory_agent import Draft
from test_memory_runtime import work as work
from tcode_agent.agent import Agent, BuiltinAgents
from tcode_agent.presentation.action_commentary import action_update, topic_text
from tcode_agent.providers.base import ChatResponse
from tcode_agent.providers.openai import OpenAIProvider
from tcode_agent.providers.openai_responses import ResponsesStreamState, response_to_chat_response
from tcode_agent.server.workflow_presenter import workflow_commentary_updates
from tcode_agent.session.manager import SessionManager


def call(name, key, **arguments):
    return {"id": key, "type": "function", "function": {"name": name, "arguments": arguments}}


def search(key):
    return call("capability_catalog", key, action="search", kinds=["tools"], query=key)


class Decisions(Draft):
    supports_topic_tool = True

    def __init__(self, *steps):
        super().__init__()
        self.steps = iter(steps)

    async def chat(self, messages, tools=None, **kwargs):
        self.requests.append((list(messages), [t.name for t in tools or []]))
        text, calls = next(self.steps)
        if text and (emit := kwargs.get("on_text_delta")):
            await emit(text)
        return ChatResponse(text, tool_calls=calls, reasoning_content="private-test",
                            finish_reason="tool_calls" if calls else "stop")


async def run(work, model, *, workflow=False, allowed=("capability_catalog",)):
    original = await SessionManager.get("session")
    owner = {k: getattr(original, k) for k in ("tenant_id", "user_id", "workspace_id")}
    session = await SessionManager.create(workdir=work, agent_name="build", **owner)
    info = replace(BuiltinAgents.BUILD, temperature=0, steps=10,
                   permission={"*": "deny", **dict.fromkeys(allowed, "allow")},
                   tool_scopes=(allowed,))
    agent = Agent(info, model, session.id, work, existing_session=session)
    if not workflow:
        # The desktop socket binds every direct message to its original text.
        agent._next_computer_task_text = "看看这里有哪些可用工具"
    events, rows = [], []
    agent._frontend_stream = not workflow
    agent._agent_event_emitter = events.append
    if workflow:
        agent._active_tool_trace_context = {"workflow_run_id": "r", "workflow_stage_id": "s",
                                            "workflow_template_key": "fixture"}
    try:
        async for item in agent.run_stream("看看这里有哪些可用工具"):
            rows.append(item)
    finally:
        await agent.close(close_shared_mcp=False)
    return rows, events


def test_public_notes_cannot_present_private_data_or_execution_receipts():
    from tcode_agent.presentation.public_progress import public_updates

    for raw in ("任务已受理：exec-12345678", "Bearer confidential", "读取 /Users/demo/private",
                r"读取 C:\Users\sample\private", r"读取D:\data\private", "密码：example", "详情 https://example.invalid/internal",
                '收到 {"private":"draft"}'):
        assert topic_text({"summary": raw}) == ""
        assert action_update([], [], prose=raw, structured="") == ("", {})
        assert action_update([], [], prose="", structured=raw) == ("", {})
        assert not public_updates(dict(finding=raw, epistemic_status="reported", source_refs=["one"]))
        text, metadata = action_update([], [Row(tool_name="read")], prose=raw, structured="")
        assert text and raw not in text and metadata["action_source"] == "fallback"

    failed = Row(tool_name="execute_code", error="Bearer confidential", arguments={"path": "/Users/private"})
    rows = [Row(role="assistant", metadata={}, presentation="commentary", content="检查中。"),
            Row(role="tool", metadata={}, presentation="", tool_calls=[failed])]
    for tool, phrase in (("execute_code", "命令执行失败"), ("read", "核对原始材料"), ("inspect_file", "核对原始材料")):
        text, metadata = action_update(rows, [Row(tool_name=tool)], prose="", structured="")
        assert phrase in text and "confidential" not in text and "/Users" not in text and tool not in text
        assert metadata == {"action_stage": "retry", "action_source": "fallback"}


def test_numeric_read_note_uses_only_public_intent_and_keeps_native_notes():
    def note(request, *, tool="read", prose=""):
        user = Row(role="user", content=request, metadata={})
        return action_update([user], [Row(tool_name=tool)], prose=prose, structured="")

    for request, phrase in (("请合计各地数字", "数值"), ("核对平均值", "数值"),
                            ("Compute the median of the entries", "values")):
        text, meta = note(request + " /Users/person/private-9.csv")
        assert phrase in text and "private" not in text and "9" not in text
        assert meta == {"action_stage": "inspect", "action_source": "fallback"}
    assert note("合计原始数据", prose="先确认统计范围。")[0] == "先确认统计范围。"
    assert note("合计原始数据", tool="write") == note("整理文件", tool="write")
    assert note("提取论文表格中的平均值") == note("提取论文表格中的数据")
    assert note("查看整合计划") == note("查看材料")
    assert note("Sum up this article") == note("Read this article")


def test_repeated_go_file_checks_produce_one_action_and_receipt_per_observation(work):
    from pathlib import Path
    from tcode_agent.providers.go import GoProvider

    (Path(work) / "handover.txt").write_text("one\ntwo\n")
    model = Decisions(
        ("", [call("update_topic", "caption", summary="先检查交接单。"),
              call("inspect_file", "first", filePath="handover.txt"),
              call("inspect_file", "duplicate", filePath="handover.txt")]),
        ("", [call("inspect_file", "again", filePath="handover.txt")]),
        ("", [call("inspect_file", "head", filePath="handover.txt", headBytes=4),
              call("inspect_file", "tail", filePath="handover.txt", tailBytes=4)]),
        ("已核对。", None),
    )
    model.coalesce_duplicate_file_reads = GoProvider.coalesce_duplicate_file_reads
    rows, _ = asyncio.run(run(work, model, allowed=("inspect_file",)))
    expected = ["first", "again", "head", "tail"]
    receipts = [c for row in rows if row.role == "tool" for c in row.tool_calls]
    assert [c.call_id for c in receipts] == expected and all(not c.error for c in receipts)
    note = next(row for row in rows if row.presentation == "commentary")
    assert note.content == "先检查交接单。" and note.metadata["action_stage"] == "inspect"
    history = model.requests[-1][0]
    assert [c["id"] for m in history for c in m.tool_calls or []] == expected
    assert [m.tool_call_id for m in history if m.role == "tool"] == expected


def test_read_coalescing_preserves_boundaries_and_untrusted_calls():
    from tcode_agent.harness.model.response import coalesce_file_reads
    from tcode_agent.providers.base import ToolDefinition

    read = ToolDefinition("read", "", {}, provider_id="tcode.builtin")
    plugin = replace(read, provider_id="plugin:other")
    first, second = [call("read", key, filePath="a", offset=1) for key in ("one", "two")]
    pair = [first, second]
    assert coalesce_file_reads(pair, [read]) == [first]
    for tools in ([], [plugin], [read, plugin]):
        assert coalesce_file_reads(pair, tools) == pair
    for batch in (
        pair + [call("write", "three", filePath="a")],
        [first, call("read", "three", filePath="a", offset=2), second],
        [first, call("read", "three", filePath="b", offset=1)],
        [first, dict(second, _tcode_argument_parse_error={"code": "invalid"})],
    ):
        assert coalesce_file_reads(batch, [read]) == batch


def test_unclassified_deltas_hide_private_tool_notes_but_keep_final_answer(work):
    answer = "结果保存在 /tmp/example/report.txt。"

    class Split(Decisions):
        async def chat(self, messages, tools=None, **kwargs):
            emit = kwargs.pop("on_text_delta")
            reply = await super().chat(messages, tools, **kwargs)
            for chunk in (reply.content[:5], reply.content[5:8], reply.content[8:]):
                await emit(chunk)
            return reply

    rows, events = asyncio.run(run(work, Split(("读取 /Users/demo/private.txt", [search("one")]),
                                              (answer, None))))
    assert "private.txt" not in str(events)
    assert all("private.txt" not in (row.content or "") for row in rows)
    assert rows[-1].content == answer
    assert any(e.get("content") == answer and e.get("presentation") == "final" for e in events)


def test_shared_silent_batches_topic_and_streamed_prose(work, monkeypatch):
    from tcode_agent.tools.builtin.capability_catalog import CapabilityCatalogTool

    execute = CapabilityCatalogTool.execute
    finding = "目录中有两种读取方式。"

    async def with_fact(self, args, context):
        result = await execute(self, args, context)
        if args.get("query") in ("six", "seven"):
            result.metadata.update(ok=True, public_progress={
                "finding": finding, "epistemic_status": "reported", "source_refs": ["$call"]})
        return result

    monkeypatch.setattr(CapabilityCatalogTool, "execute", with_fact)

    async def exercise(workflow):
        note = "先核对检索范围。"
        native = "已有清单，还得确认哪些能直接用。"
        model = Decisions(
            ("", [call("update_topic", "unsafe", summary="Authorization: Bearer secret"), search("one")]),
            ("", [search("two"), search("three")]),
            ("", [search("four"), search("five")]),
            ("", [call("update_topic", "topic", summary=note), search("six")]),
            (native, [call("update_topic", "ignored", summary="不要重复。"), search("seven")]),
            ("检查完毕。", None),
        )
        rows, events = await run(work, model, workflow=workflow)
        assert len(model.requests) == 6 and model.requests[0][1].count("update_topic") == 1
        tools = [c.tool_name for row in rows if row.role == "tool" for c in row.tool_calls]
        assert tools == ["capability_catalog"] * 7
        assert rows[-1].content == "检查完毕。" and not workflow_commentary_updates(rows[-1])
        notes = [row for row in rows if row.presentation == "commentary"]
        assert [row.metadata.get("action_source") for row in notes] == ["fallback", "topic", None, "native"]
        assert notes[2].metadata["public_commentary"][0]["source_refs"] == ["six"]
        texts = [row.content for row in notes]
        assert texts[1:] == [note, finding, native] and rows.index(notes[0]) < next(
            i for i, row in enumerate(rows) if row.role == "tool")
        assert [u["text"] for row in rows for u in workflow_commentary_updates(row)] == texts
        assert [e["content"] for e in events if e.get("kind") == "model_output"
                and e.get("presentation") == "commentary" and e["status"] == "completed"] == texts
        assert "private-test" not in str(events) and "Bearer secret" not in str(events)
        if not workflow:
            assert any(e.get("delta") == native for e in events)
        assert not any(texts[0] in (m.content or "") or finding in (m.content or "")
                       for m in model.requests[-1][0] if m.role == "assistant")
        assert not any(c["function"]["name"] == "update_topic" for m in model.requests[-1][0] for c in m.tool_calls or [])
        return texts

    assert asyncio.run(exercise(False)) == asyncio.run(exercise(True))


def test_workflow_parent_receives_one_durable_note_not_the_worker_draft(work, monkeypatch):
    from tcode_agent.server import _shared, workflow_api
    from tcode_agent.workflow.models import WorkflowRun, WorkflowStageState

    async def exercise():
        parent = await SessionManager.get("session")
        owner = {k: getattr(parent, k) for k in ("tenant_id", "user_id", "workspace_id")}
        child = await SessionManager.create(workdir=work, parent_id=parent.id, agent_name="build", **owner)
        stage = WorkflowStageState("s", "核对", "build", "agent", status="running", attempt=1)
        wf = WorkflowRun("r", "fixture", parent.id, "running", "s", stage_states=[stage], metadata=owner)
        note = "先核对可用范围，免得漏掉已有资料。"
        draft = '{"worker_private":"stage_output"}'
        model = Decisions(("", [call("update_topic", "notice", summary=note)]),
                          ("", [search("one")]), (draft, None))
        agent = Agent(BuiltinAgents.BUILD, model, child.id, work, existing_session=child)
        monkeypatch.setattr(_shared, "_get_or_create_subagent_runtime_agent", AsyncMock(return_value=(agent, {})))
        sent = AsyncMock(return_value=True)
        monkeypatch.setattr(_shared.ServerState, "send_session_event", sent)
        mid = workflow_api._workflow_status_message_id(wf)

        async def publish(row):
            updates = workflow_commentary_updates(row)
            await workflow_api._send_workflow_assistant_message(wf, "", message_id=mid, progress_updates=updates)
            await workflow_api._send_workflow_assistant_message(wf, "", message_id=mid, progress_updates=updates)

        try:
            result = await _shared._run_subagent_turn_background(
                child.id, parent.id, "看看这里有哪些可用工具", owner_kwargs=owner, integrate_to_parent=False,
                allowed_tools=["capability_catalog"], public_commentary_handler=publish,
                trace_context={"workflow_run_id": "r", "workflow_stage_id": "s", "workflow_template_key": "fixture"})
        finally:
            await agent.close(close_shared_mcp=False)
        assert result.get("response") == draft, result.get("error")
        assert "worker_private" not in str(sent.await_args_list)
        assert ["update_topic" in names for _, names in model.requests] == [True, False, False]
        updates = [entry.args[1] for entry in sent.await_args_list if entry.args[1].get("message_id") == mid]
        assert len(updates) == 1 and updates[0]["presentation"] == "workflow_narration"
        saved = await SessionManager.get(parent.id, **owner)
        row, = [m for m in saved.messages if m.id == mid]
        assert row.content == updates[0]["content"] and row.content.count(note) == 1
        assert "worker_private" not in row.content and "private-test" not in row.content
        restored, _ = await workflow_api._workflow_run_reply(wf)
        assert restored == row.content
    asyncio.run(exercise())


def test_explicit_provider_phase_precedes_answer_without_becoming_part_of_it(work):
    note, answer = "两份记录的范围不同，先对照日期。", "日期相差一天。"
    early = Row(type="message", phase="commentary", content=[Row(type="output_text", text=note)])
    final = Row(type="message", phase="final_answer", content=[Row(type="output_text", text=answer)])
    whole = Row(output=[early, final], status="completed", output_text=note + answer)

    class Phases(Draft):
        supports_commentary_events = True

        async def chat(self, messages, tools=None, **kwargs):
            if "on_text_delta" not in kwargs:
                return response_to_chat_response(whole)

            async def stream():
                state = ResponsesStreamState()
                for event in (
                    Row(type="response.output_item.added", item=early, output_index=0),
                    Row(type="response.output_text.delta", delta=note, output_index=0),
                    Row(type="response.output_item.done", item=early, output_index=0),
                    Row(type="response.reasoning_summary_text.delta", delta="private-test"),
                    Row(type="response.output_text.delta", delta=answer, output_index=1),
                    Row(type="response.completed", response=whole),
                ):
                    for part in state.feed(event):
                        yield part

            return await OpenAIProvider._accumulate_stream(self, stream(), kwargs["on_text_delta"],
                                                          kwargs["on_public_commentary"])
    for workflow in (False, True):
        rows, events = asyncio.run(run(work, Phases(), workflow=workflow))
        comment, result = [row for row in rows if row.role == "assistant"]
        assert comment.content == note and comment.presentation == "commentary"
        assert result.content == answer and result.id != comment.id
        assert "private-test" not in str(events)
        if not workflow:
            output = [e for e in events if e.get("kind") == "model_output"]
            assert output[0]["content"] == note and output[0]["message_id"] == comment.id
            assert output[1]["delta"] == answer and output[1]["message_id"] == result.id
