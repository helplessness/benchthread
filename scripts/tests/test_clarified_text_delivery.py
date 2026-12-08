import pytest

from tcode_agent.guard.final_answer_guard import check_thin_trace
from tcode_agent.task.outcome_contract import OutcomeConstraint, OutcomeContract
from tcode_agent.task.outcome_planner import OutcomeContractPlanner
from tcode_agent.tools.capabilities import _CAPABILITY_MAP
from tcode_agent.types import Message, ToolCall, ToolState


def contract(*, execute=False):
    return OutcomeContractPlanner._compile_agent_decision(
        "整理活动统计", minimum_level="V1",
        decision={"requires_tool_evidence": execute, "success_criteria": ["只交付所选口径的统计"]},
    ).contract


def receipt(name="question", *, error=None, **meta):
    return Message(role="tool", content="工具回执", tool_calls=[ToolCall(
        tool_name=name, arguments={}, call_id=name, error=error,
        state=ToolState.ERROR if error else ToolState.COMPLETED, metadata=meta,
    )])


choice = {"type": "single_choice", "answer": "2", "selected_option": "只算读者"}


@pytest.mark.parametrize("answer", [
    choice, {"type": "custom", "answer": "只算读者"},
    {"type": "multiple_choice", "selected_options": ["读者"]},
    {"type": "batch_questions", "items": [{"id": "scope", **choice}]},
])
def test_clarified_chat_reply_is_left_to_semantic_grading(answer):
    assert check_thin_trace([receipt(**answer)], _CAPABILITY_MAP, contract=contract()) == (False, None)


@pytest.mark.parametrize("answer", [
    {**choice, "auto_confirmed": True}, {**choice, "skipped": True},
    {"type": "question_waiting", "waiting_for_user": True},
    {"type": "single_choice", "answer": "99", "selected_option": None},
    {"type": "custom", "answer": " "},
    {"type": "batch_questions", "answer": "{}", "items": []},
])
def test_unanswered_or_inferred_choice_cannot_suppress_warning(answer):
    assert check_thin_trace([receipt(**answer)], _CAPABILITY_MAP, contract=contract())[0]


@pytest.mark.parametrize(("execute", "verification", "blocked"), [
    (False, "semantic", False), (False, "artifact", True), (True, "semantic", True),
])
def test_format_constraint_is_not_execution_evidence(execute, verification, blocked):
    task = contract(execute=execute)
    task.constraints = [OutcomeConstraint(rule="只交付一句话", verification=verification)]
    assert check_thin_trace([receipt(**choice)], _CAPABILITY_MAP, contract=task)[0] is blocked


def test_clarification_is_not_execution_or_artifact_evidence():
    answered = [receipt(**choice)]
    assert check_thin_trace(answered, _CAPABILITY_MAP, contract=contract(execute=True))[0]
    assert check_thin_trace(answered, _CAPABILITY_MAP)[0]
    artifact = contract()
    artifact.success_criteria[0].expected_artifacts = [{"path": "report.txt"}]
    assert check_thin_trace(answered, _CAPABILITY_MAP, contract=artifact)[0]
    assert check_thin_trace(answered + [receipt("write", error="disk full")],
                            _CAPABILITY_MAP, contract=contract())[0]


def test_unclassified_fallback_is_unverified_not_a_claim_that_no_work_was_done():
    import asyncio
    from types import SimpleNamespace
    from tcode_agent.guard.outcome_guard import validate_outcome, public_outcome_projection
    from tcode_agent.harness.engine import AgentHarnessEngine
    from tcode_agent.runtime.evidence_ledger import EvidenceLedger

    fallback = OutcomeContract.compile("整理活动统计")
    trace = [receipt(**choice)]
    answer = Message(role="assistant", content="共有20名读者。")
    engine = SimpleNamespace(agent=SimpleNamespace(messages=trace, _output_format=None, _last_outcome_validation={}))
    asyncio.run(AgentHarnessEngine._check_final_answer_guards(
        engine, answer, turn_start_index=0, turn_id="t", user_message_id="u", iteration=1, contract=fallback))
    result = asyncio.run(validate_outcome(answer.content, fallback, EvidenceLedger.from_messages(trace),
                                          provider=None, verification_mode="standard"))
    confidence = result.confidence
    AgentHarnessEngine._merge_delivery_findings(engine, answer, result)
    final = public_outcome_projection(engine.agent._last_outcome_validation)
    assert final["verification_status"] == "UNVERIFIED" and final["confidence"] == confidence
    assert final["issues"] == [] and not result.failed_criteria
    assert all(f["status"] == "unverified" for f in final["findings"])


def test_unclassified_complex_request_is_not_assumed_to_be_text_only():
    fallback = OutcomeContractPlanner._compile_agent_decision(
        "检查服务的实际状态", minimum_level="V2", decision={},
    ).contract
    assert check_thin_trace([receipt(**choice)], _CAPABILITY_MAP, contract=fallback)[0]
