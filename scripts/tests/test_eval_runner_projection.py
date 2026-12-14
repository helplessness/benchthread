from scripts.tcode_agent_eval_runner import _collect_artifact_paths, _flatten_tool_calls


def test_eval_projection_keeps_origin_and_final_result_on_one_call():
    messages = [{
        "id": "assistant-1",
        "role": "assistant",
        "tool_calls": [{"call_id": "call-1", "tool_name": "fixture", "arguments": {"value": "echo"}}],
    }, {
        "id": "tool-1",
        "role": "tool",
        "tool_calls": [{"call_id": "call-1", "state": "completed", "metadata": {
            "artifacts": [{"host_path": "output.json", "title": "Report"}],
            "related": {"artifact_path": "output.json", "output_path": "log.txt"},
        }}],
    }]
    calls = _flatten_tool_calls(messages)
    [call] = calls
    assert call["message_id"] == "assistant-1" and call["message_role"] == "assistant"
    assert call["arguments"] == {"value": "echo"} and call["state"] == "completed"
    assert _collect_artifact_paths(calls) == ["output.json", "log.txt"]
    assert "message_id" not in messages[0]["tool_calls"][0]


def test_interruption_grader_only_accepts_partial_host_receipt_for_final_delivery():
    from evals.graders.evidence_trace import grade_interrupted_delivery
    from scripts.tcode_agent_eval_runner import _message_to_dict
    from tcode_agent.types import Message

    content = "预算耗尽，以上仅为部分结果。"
    task = {"metrics": ["interrupted_delivery"], "expected_interruption_reason": "turn_budget", "expected_unexecuted": 1}
    message = Message(role="assistant", content=content)
    assert grade_interrupted_delivery(task, [_message_to_dict(message)], content) == {"interrupted_delivery": 0}

    message.metadata.update(private_data="not in projection",
                            partial_delivery={"reason": "turn_budget", "stage": "结果整理", "unexecuted": 1})
    message.verification = {"verification_status": "PARTIAL"}
    projected = _message_to_dict(message)
    assert "private_data" not in repr(projected)
    assert grade_interrupted_delivery(task, [projected], content) == {"interrupted_delivery": 1}
    assert grade_interrupted_delivery(task, [projected, {"role": "assistant", "content": content}], content) == {
        "interrupted_delivery": 0,
    }
    assert grade_interrupted_delivery(task, [{**projected, "verification_status": "VERIFIED"}], content) == {
        "interrupted_delivery": 0,
    }
