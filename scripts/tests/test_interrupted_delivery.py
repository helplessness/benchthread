import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from tcode_agent.agent.agent import Agent
from tcode_agent.providers.base import ChatResponse, ModelOutputBudgetError, ProviderConnectionError
from tcode_agent.session.manager import SessionManager
from tcode_agent.session.events import SessionEventStore
from tcode_agent.types import AgentInfo, ToolResult, ToolState


SUBMIT = "mcp_job-protocol-mcp_submit_job"


@pytest.mark.parametrize("case, reason", [
    ("connection", "model_connection"), ("timeout", "model_timeout"),
    ("first_call", "model_connection"), ("queued", "model_connection"), ("followup", "model_connection"),
    ("turn_limit", "turn_budget"), ("tool_limit", "tool_budget"), ("queued_budget", "tool_budget"),
    ("cutoff", "model_output_budget"), ("cutoff_tool", "model_output_budget"),
    ("raw_cutoff_tool", "model_output_budget"),
])
def test_interrupted_turn_keeps_current_receipts_without_replay(monkeypatch, tmp_path, case, reason):
    monkeypatch.chdir(tmp_path)
    for key in ("WORKDIR", "CONFIG_ROOT"):
        monkeypatch.setenv("TCODE_" + key, str(tmp_path))
    monkeypatch.setattr(SessionManager, "_sessions", {})
    monkeypatch.setattr(SessionManager, "_lock", None)
    (tmp_path / "data.txt").write_text("Confirmed observation: 42 seconds.")
    saw_model, executed = [], []

    def call(name, key, **args):
        return {"id": key, "function": {"name": name, "arguments": args}}

    async def scenario():
        session = await SessionManager.create(workdir=str(tmp_path), agent_name="build")
        agent = Agent(AgentInfo(name="build", steps=1 if case == "turn_limit" else 4,
                                options={"max_tool_calls_per_turn": 1 if case in {"tool_limit", "queued_budget"} else 10}),
                      NS(name="fixture"), session.id, str(tmp_path))
        engine = agent._engine
        defs = [NS(name="read", provider_id="tcode.builtin")]
        monkeypatch.setattr(engine, "_safe_get_tool_definitions", AsyncMock(return_value=defs))
        def judge_once(content, *, contract, **kwargs):
            from tcode_agent.guard.outcome_guard import OutcomeValidationResult
            contract.max_repair_attempts = 1
            return OutcomeValidationResult("partial", evidence_gap="两组记录的测试条件是否一致")

        judge = AsyncMock(side_effect=judge_once if case == "followup" else
                          AssertionError("no model verification after interruption"))
        monkeypatch.setattr(engine, "_validate_outcome_candidate", judge)
        actual_execute = engine._execute_turn_tool

        async def execute(tool_call, **kwargs):
            executed.append(tool_call.tool_name)
            if tool_call.tool_name != SUBMIT:
                return await actual_execute(tool_call, **kwargs)
            meta = {"identifier": "LOCAL-test-123", "identifier_kind": "local_acceptance_id",
                    "accepted_async": True, "tracker": "sqlite", "status": "queued"}
            tool_call.state, tool_call.metadata = ToolState.COMPLETED, meta
            return ToolResult("Queued", "Receipt body is not a computation result", metadata=meta)

        async def model(tools, **kwargs):
            saw_model.append(kwargs["iteration"])
            if case == "first_call" or len(saw_model) == 2 and case in {"connection", "queued"}:
                raise ProviderConnectionError("upstream reset; password=DO-NOT-PRINT")
            if len(saw_model) == 2 and case == "timeout":
                raise TimeoutError()
            if len(saw_model) == 2 and case == "cutoff":
                response = ChatResponse(content="Incomplete analysis", finish_reason="partial_output_budget")
                return (response.content, None, response), []
            if len(saw_model) == 2 and case == "cutoff_tool":
                raise ModelOutputBudgetError("unfinished submit")
            if len(saw_model) == 2 and case == "raw_cutoff_tool":
                response = ChatResponse(content="Do not show me as a finished result", finish_reason="length")
                return (response.content, [call(SUBMIT, "cutoff")], response), []
            if case == "followup" and len(saw_model) == 2:
                response = ChatResponse(content="Candidate answer.")
                return (response.content, None, response), []
            if case == "followup" and len(saw_model) == 3:
                raise ProviderConnectionError()
            calls = ([call(SUBMIT, "one", target_server="demo", target_tool="echo")]
                     if case in {"queued", "queued_budget"} else [call("read", "one", filePath="data.txt")])
            if case == "tool_limit":
                calls += [call("read", "two", filePath="data.txt"), call(SUBMIT, "three")]
            if case == "queued_budget":
                calls += [call("read", "two", filePath="data.txt"), call("read", "three", filePath="data.txt")]
            return ("", calls, ChatResponse(content="")), []

        monkeypatch.setattr(engine, "_execute_turn_tool", execute)
        monkeypatch.setattr(engine, "_call_llm_with_guidance_race", model)
        await engine.run("Read the available data and report the result.")
        saved = await SessionManager.get(session.id)
        turn = saved.metadata["last_turn"]
        final = next(m for m in saved.messages if m.id == turn["final_message_id"])
        assert turn["state"] == ("failed" if case == "first_call" else "partial")
        # Canonical log (what a fresh process replays), not just the in-memory session.
        replay = SessionEventStore.project(session.id)["session"]
        assert replay["metadata"]["last_turn"]["final_message_id"] == final.id
        assert next(m["content"] for m in replay["messages"] if m["id"] == final.id) == final.content
        assert saved.metadata.get("active_turn") is None
        assert final.metadata["partial_delivery"]["reason"] == reason
        assert final.verification["verification_status"] == (
            "UNVERIFIED" if case == "first_call" else "PARTIAL")
        from evals.graders.evidence_trace import grade_interrupted_delivery
        from scripts.tcode_agent_eval_runner import _message_to_dict
        criteria = {"metrics": ["interrupted_delivery"], "expected_interruption_reason": reason}
        projected_messages = [_message_to_dict(message) for message in saved.messages]
        assert grade_interrupted_delivery(criteria, projected_messages, final.content) == {"interrupted_delivery": 1}
        assert "未完成" in final.content and "DO-NOT-PRINT" not in final.content
        assert judge.await_count == (1 if case == "followup" else 0)
        expected_model_calls = 1 if case in {"first_call", "turn_limit", "tool_limit", "queued_budget"} else 2
        assert len(saw_model) == (3 if case == "followup" else expected_model_calls)
        assert executed == ([] if case == "first_call" else [SUBMIT] if case in {"queued", "queued_budget"} else ["read"])
        if case in {"queued", "queued_budget"}:
            assert "已受理、结果仍待回传" in final.content
            assert "LOCAL-test" not in final.content and "not a computation result" not in final.content
        elif case != "first_call":
            assert "Confirmed observation: 42 seconds." in final.content
        if case in {"tool_limit", "queued_budget"}:
            assert "2 个已请求的操作未执行" in final.content
            assert all(c.state != ToolState.PENDING for m in saved.messages for c in m.tool_calls)
        if case == "cutoff":
            assert "草稿（未核验" in final.content and "Incomplete analysis" in final.content
        if case == "raw_cutoff_tool":
            assert "Do not show me" not in final.content and "1 个已请求的操作未执行" in final.content
        if case == "followup":
            assert "证据补查" in final.content and "两组记录的测试条件是否一致" in final.content

    asyncio.run(scenario())


@pytest.mark.parametrize("after_open", [False, True])
def test_transport_preserves_typed_cause_for_the_openai_compatible_stream(after_open):
    import httpx
    import openai
    from tcode_agent.providers.base import ChatMessage
    from tcode_agent.providers.openai import OpenAIProvider

    request = httpx.Request("POST", "https://example.invalid/v1/chat/completions")
    low_level = httpx.ReadError("connection reset", request=request)

    async def exercise():
        provider = OpenAIProvider(api_key="offline-fixture", base_url="https://example.invalid/v1")

        async def stream():
            yield NS(choices=[], usage=None)
            raise low_level

        async def disconnect(*_, **__):
            if after_open:
                return stream()
            raise openai.APIConnectionError(request=request) from low_level

        provider._create_completion_with_image_fallback = disconnect
        try:
            with pytest.raises(ProviderConnectionError) as exc:
                async for _ in provider._chat_completions_chat_stream([ChatMessage("user", "test")]):
                    pass
            cause = exc.value.__cause__
            assert (cause if after_open else cause.__cause__) is low_level
        finally:
            await provider._client.close()

    asyncio.run(exercise())


def test_interruption_receipt_does_not_count_remote_failure_unknown_or_accepted_as_result():
    from tcode_agent.runtime.evidence_ledger import EvidenceLedger
    from tcode_agent.runtime.partial_delivery import interruption_summary
    from tcode_agent.types import Message, ToolCall

    def receipt(call_id, **meta):
        return Message(role="tool", content="UNVERIFIED RAW RESULT", tool_calls=[
            ToolCall(SUBMIT, call_id, {}, state=ToolState.COMPLETED, metadata=meta)])

    messages = [
        receipt("failed", accepted_async=True, identifier="one", status="failed"),
        receipt("unknown", submission_state="unknown"),
        receipt("queued", accepted_async=True, identifier="two", status="queued"),
        receipt("done", accepted_async=True, identifier="three", status="completed"),
    ]
    content, progress = interruption_summary(messages, EvidenceLedger(), reason="tool_budget", stage="执行下一步")
    assert progress and "0 个工具结果" in content and "1 个远程任务已受理" in content
    assert "有远程提交尚无法确认" in content and "没有收到可交付结果" in content
    assert "UNVERIFIED RAW RESULT" not in content


def test_native_partial_respects_owner_and_json_contract(tmp_path):
    from tcode_agent.task.outcome_contract import OutcomeContract
    from tcode_agent.tools.builtin.goal_checkpoint import goal_checkpoint_active
    from tcode_agent.runtime.async_resume import active_resume

    agent = Agent(AgentInfo(name="build"), NS(name="fixture"), "fixture", str(tmp_path))
    check = agent._engine._can_deliver_interrupted_turn
    contract = OutcomeContract.compile("Summarize this page")
    assert check(contract)
    assert not check(OutcomeContract.compile("Return JSON", output_format={"type": "json_object"}))
    for var, value in [(goal_checkpoint_active, True), (active_resume, {"identifier": "existing"})]:
        token = var.set(value)
        try:
            assert not check(contract)
        finally:
            var.reset(token)


def test_valid_answer_on_last_iteration_is_not_a_budget_failure(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    for key in ("WORKDIR", "CONFIG_ROOT"):
        monkeypatch.setenv("TCODE_" + key, str(tmp_path))
    monkeypatch.setattr(SessionManager, "_sessions", {})
    monkeypatch.setattr(SessionManager, "_lock", None)

    async def exercise():
        session = await SessionManager.create(workdir=str(tmp_path), agent_name="build")
        agent = Agent(AgentInfo(name="build", steps=1), NS(name="fixture"), session.id, str(tmp_path))
        engine = agent._engine
        monkeypatch.setattr(engine, "_safe_get_tool_definitions", AsyncMock(return_value=[]))
        monkeypatch.setattr(engine, "_call_llm_with_guidance_race", AsyncMock(return_value=(
            ("One plus one is two.", None, ChatResponse(content="One plus one is two.", finish_reason="stop")), [])))
        await engine.run("What is one plus one?")
        saved = await SessionManager.get(session.id)
        turn = saved.metadata["last_turn"]
        final = next(m for m in saved.messages if m.id == turn["final_message_id"])
        assert final.content == "One plus one is two."
        assert turn["state"] == "completed" and "partial_delivery" not in final.metadata

    asyncio.run(exercise())
