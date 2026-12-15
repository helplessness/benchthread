import json
from dataclasses import replace
from pathlib import Path

import pytest

from evals.graders.evidence_trace import grade_evidence_trace
from tcode_agent.learning.manager import LearningManager as Learning
from tcode_agent.learning.manager import ReflectionEntry
from tcode_agent.learning.observations import observe
from tcode_agent.types import Message, ToolCall, ToolState


def tool(name, call_id, *, state=ToolState.COMPLETED, metadata=None, args=None, error=None):
    call = ToolCall(name, call_id, args or {}, state=state, error=error, metadata=metadata or {})
    return Message("tool", "secret fixture", [call])


@pytest.mark.parametrize("metadata", [
    {"synthetic": True}, {"execution_skipped": True}, {"semantic_disposition": "superseded_neutral"},
    {"accepted_async": True}, {"status": "running"}, {"status": "submission_unknown"},
    {"human_review_required": True}, {"permission_denied": True}, {"exitCode": 1}, {"isError": True}, {"returncode": 12},
    {"raw_mcp_result": {"isError": True}}, {"structuredContent": {"ok": False}},
    {"sandbox_status": "timed_out"}, {"status": "awaiting_input"},
])
def test_successful_outcome_does_not_recommend_unsuccessful_steps(metadata):
    first = tool("glob", "q", metadata=metadata)
    request = Message("assistant", "", first.tool_calls)
    assert Learning._collect_toolchain([request, first, tool("read", "r")]) == ["read"]


def test_real_recovery_order_and_retries_are_distinct_from_the_request():
    first = tool("glob", "x", state=ToolState.ERROR, args={"pattern": "private"}, error="secret")
    messages = [
        Message("assistant", "", first.tool_calls),
        first, tool("glob", "ignored", state=ToolState.SKIPPED),
        tool("read", "y"), tool("glob", "z", args={"pattern": "private"}),
        tool("mcp_job-protocol-mcp_submit_job", "j"),
        tool("goal_checkpoint", "g"),
    ]
    trace = observe(messages)
    assert [e["state"] for e in trace["events"]] == ["error", "skipped", "completed", "completed", "deferred"]
    assert trace["events"][3]["repeat"]
    assert "secret" not in repr(trace) and "private" not in repr(trace)
    assert Learning._collect_toolchain(messages) == ["read", "glob"]
    assert Learning._collect_toolchain(messages[:4]) == ["read"]


def test_drafts_need_the_same_successful_path_and_owner():
    base = ReflectionEntry(
        id="one", fingerprint="", created_at="", updated_at="", expires_at="", source_kind="turn_complete",
        scope_kind="global", scope_key="global", session_id="s", agent_name="build", task_type="coding",
        goal="read", success=True, confidence=0.9, learning_status="success", toolchain=["glob", "read"],
        verification_ref={"owner": {"user_id": "me"}},
    )
    entries = [base, replace(base, id="two", toolchain=["read", "glob"]),
               replace(base, id="three", verification_ref={"owner": {"user_id": "them"}})]
    assert Learning._skill_draft_bucket(entry=base, reflections=entries) == [base]
    assert len(Learning._prune_expired(entries, max_per_scope=1)) == 2
    assert not Learning._skill_draft_bucket(entry=base, reflections=[replace(base, source_kind="compaction_flush")])


def test_changed_read_or_successful_recovery_is_not_a_loop():
    from tcode_agent.learning.observations import unchanged_repeat
    first, second = tool("read", "1"), tool("read", "2")
    assert unchanged_repeat(observe([first, second])["events"])
    second.tool_calls[0].output = "new data"
    assert not unchanged_repeat(observe([first, second])["events"])
    first.tool_calls[0].state = ToolState.ERROR
    first.tool_calls[0].output = "new data"
    assert not unchanged_repeat(observe([first, second])["events"])


def test_opposite_claim_with_correct_receipt_fails_the_labelled_case():
    dataset = Path(__file__).resolve().parents[2] / "evals/datasets/source_receipts_smoke.jsonl"
    task = json.loads(dataset.read_text(encoding="utf-8").splitlines()[0])
    answer, calls = task["fixture_output"], task["fixture_tool_calls"]
    assert grade_evidence_trace(task, answer, calls)["annotated_claim_match"] == 1
    for wrong in (answer.replace("条件不同", "条件相同"), "无法证实。" + answer):
        assert grade_evidence_trace(task, wrong, calls) == {
            "annotated_claim_match": 0, "source_receipt_accuracy": 1,
        }
    calls[0]["metadata"]["structuredContent"]["paper"]["abstract"] = "unrelated"
    assert grade_evidence_trace(task, answer, calls)["annotated_claim_match"] == 0
