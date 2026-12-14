import asyncio
import json
from types import SimpleNamespace

import pytest

from tcode_agent.runtime.output_budget import bounded_json_size, project_json
from tcode_agent.tools.base import ToolContext
from tcode_agent.tools.builtin.research_read import ResearchReadTool


@pytest.mark.parametrize("compact", [False, True])
def test_json_projection_matches_standard_encoding_at_chunk_boundaries(compact):
    data = {"nested": (None, True, {3: [1.25, -9, False], None: '中文\n😀\x00\t"\\' * 1800})}
    expected = json.dumps(data, ensure_ascii=False, separators=(",", ":") if compact else None)
    for limit in (0, 1, 16, 4095, 4096, 4097, len(expected) - 1, len(expected), len(expected) + 10):
        assert project_json(data, max_chars=limit, compact=compact) == (expected[:limit], len(expected) > limit)


def test_json_projection_never_passes_an_oversized_leaf_to_encoder(monkeypatch):
    encode = json.JSONEncoder.encode

    def check_size(encoder, value):
        if isinstance(value, str):
            assert len(value) <= 4096
        return encode(encoder, value)

    monkeypatch.setattr(json.JSONEncoder, "encode", check_size)
    assert project_json({"body": "x" * 200_000}, max_chars=500) == ('{"body": "' + 'x' * 490, True)


def test_json_byte_budget_counts_exact_utf8_and_rejects_invalid_json():
    value = {"示例": [True, '中文\n😀\x00\t"\\' * 900, {20: 1, 1: None}]}
    encoded_size = len(json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False).encode())
    assert bounded_json_size(value, max_bytes=encoded_size) == encoded_size
    assert bounded_json_size(value, max_bytes=encoded_size - 1) is None
    for invalid, exception in (({"value": float("nan")}, ValueError),
                               ({1: "number", "key": "text"}, TypeError)):
        with pytest.raises(exception):
            bounded_json_size(invalid, max_bytes=encoded_size)


def test_research_read_preserves_overflow_envelope_and_grounding(monkeypatch):
    result = {
        "schema": "fixture.schema",
        "source_digest": "sha256:fixture",
        "index": {"status": "ready"},
        "conflict_gate": {"count": 1, "items": ["excluded detail"]},
        "hits": [None, *({"object_id": f"item-{i}", "chunk_id": f"chunk-{i}", "line_start": i,
                          "logical_path": "report.md", "content": "x" * 4000} for i in range(30))],
    }
    service = SimpleNamespace(search_pack=lambda *args, **kwargs: result)
    monkeypatch.setattr(ResearchReadTool, "_service", staticmethod(lambda context: service))
    context = ToolContext("session", "message", "build", None)
    outcome = asyncio.run(ResearchReadTool().execute({"action": "search_asset", "asset_id": "asset", "query": "fixture"}, context))
    assert not outcome.error and outcome.truncated
    payload = json.loads(outcome.output)
    assert payload["reason"] == "result_exceeds_tool_budget"
    assert payload["source_schema"] == "fixture.schema" and payload["source_digest"] == "sha256:fixture"
    assert payload["conflict_gate"] == {"count": 1} and "cursor" in payload["message"]
    sources = outcome.metadata["research_grounding"]["sources"]
    assert [source["object_id"] for source in sources] == [f"item-{i}" for i in range(24)]
    assert sources[-1]["logical_path"] == "report.md" and sources[-1]["line_start"] == 23


def test_research_read_caps_oversized_fallback_metadata():
    large = "😀" * 40_000
    result = {"schema": "fixture.schema", "source_digest": "sha256:fixture", "checkpoint_quality": {"notes": large}}
    output, truncated = ResearchReadTool._bounded_output(result)
    assert truncated and len(output) <= 32_000
    payload = json.loads(output)
    assert payload["source_digest"] == "sha256:fixture" and payload["checkpoint_quality"] == {}
