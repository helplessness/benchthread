import json

import pytest

from tcode_agent.workflow.markers import (
    MAX_RAW_MARKER_CHARS,
    parse_workflow_markers,
    parse_workflow_response,
    strip_retired_workflow_markers,
    strip_workflow_markers,
)


def marker(kind: str, payload: str) -> str:
    return f"[workflow:{kind}]{payload}[/workflow:{kind}]"


@pytest.mark.parametrize("kind", ["candidate", "revision", "final_report"])
def test_blank_proposal_marker_does_not_count_as_signal(kind):
    blank = marker(kind, json.dumps({"summary": " \t\u3000"}))
    meaningful = marker(kind, json.dumps({"summary": "ready"}))
    assert parse_workflow_markers(blank) == []
    markers, summary = parse_workflow_response(f"Before\n\n{blank}{meaningful}\n\nAfter")
    assert [(item.marker_type, item.payload, item.raw) for item in markers] == [
        (kind, {"summary": "ready"}, meaningful),
    ]
    assert summary == "Before\n\n\nAfter"


def test_marker_payload_uses_utf8_limit_and_preserves_trimmed_whitespace():
    empty_bytes = len('{"summary":""}'.encode("utf-8"))
    chinese, ascii_chars = divmod(8192 - empty_bytes, 3)
    summary = "中" * chinese + "x" * ascii_chars
    exact = json.dumps({"summary": summary}, ensure_ascii=False, separators=(",", ":"))
    assert len(exact.encode("utf-8")) == 8192
    large_padding = "\u3000" * 100_000
    raw = marker("final_report", large_padding + exact + large_padding)
    accepted, = parse_workflow_markers(raw)
    assert accepted.payload == {"summary": summary}
    assert accepted.raw == raw[:MAX_RAW_MARKER_CHARS]
    assert parse_workflow_markers(marker("final_report", exact[:-2] + "x" + exact[-2:])) == []
    assert parse_workflow_markers(marker("final_report", '{"summary":"' + "中" * 100_000 + '"}')) == []


def test_response_strips_retired_and_excess_markers_without_hiding_prose():
    retired = marker("not_applicable", '{"reason":"legacy"}')
    candidate = marker("candidate", '{"candidate_id":42}')
    text = f"Before\n{retired}{candidate * 9}\nAfter"
    response = strip_retired_workflow_markers(text)
    assert retired not in response and candidate in response
    markers, summary = parse_workflow_response(response)
    assert markers == parse_workflow_markers(response)
    assert len(markers) == 8 and all(item.payload == {"candidate_id": 42} for item in markers)
    assert summary == strip_workflow_markers(response) == "Before\n\nAfter"
