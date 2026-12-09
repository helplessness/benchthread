import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from scripts.mcp_tool_job_runner import _result_outcome
from tcode_agent.atomic_storage import atomic_write_json
from tcode_agent.runtime import job_result
from tcode_agent.runtime.async_watcher import _continuation_status
from tcode_agent.server._shared import _extract_result_summary_from_job_artifacts
from tcode_agent.server.job_workspace import _hydrate_workspace_from_job_files, _resolve_workspace_artifact_entries


def test_workspace_and_tracker_share_file_projection_but_recheck_artifacts(tmp_path, monkeypatch):
    artifact = tmp_path / "report.txt"
    artifact.write_text("fixture")
    context = tmp_path / "job_context.json"
    atomic_write_json(context, {"workspace": {"execution_host": "fixture-host"}})
    result_file = tmp_path / "mcp_result.json"
    response = {"structuredContent": {"output_path": ["report.txt", "report.txt"], "details": "x" * 300_000}}
    atomic_write_json(result_file, response)
    loads = Mock(wraps=json.load)
    monkeypatch.setattr(job_result.json, "load", loads)

    workspace = _hydrate_workspace_from_job_files({"workdir": str(tmp_path)})
    assert workspace["execution_host"] == "fixture-host"
    assert workspace["artifact_entries"] == [{"path": str(artifact), "type": "file"}]
    expected = json.dumps(response["structuredContent"], ensure_ascii=False)[:500]
    assert _extract_result_summary_from_job_artifacts(tmp_path) == ("Done", expected)
    assert loads.call_count == 1

    artifact.unlink()
    assert _hydrate_workspace_from_job_files({"workdir": str(tmp_path)})["artifacts"] == []
    assert loads.call_count == 1
    atomic_write_json(result_file, {"status": "failed"})
    assert _extract_result_summary_from_job_artifacts(tmp_path)[0] == "Failed"
    assert loads.call_count == 2


def test_workspace_and_tracker_reuse_results_with_many_output_paths(tmp_path, monkeypatch):
    names = [f"output-{index}.txt" for index in range(300)]
    for name in (names[0], names[-1]):
        (tmp_path / name).touch()
    atomic_write_json(tmp_path / "mcp_result.json", {"output_paths": names})
    loads = Mock(wraps=json.load)
    monkeypatch.setattr(job_result.json, "load", loads)

    assert _extract_result_summary_from_job_artifacts(tmp_path)[0] == "Done"
    for _ in range(2):
        workspace = _hydrate_workspace_from_job_files({"workdir": str(tmp_path)})
        assert workspace["artifacts"] == [str(tmp_path / names[0]), str(tmp_path / names[-1])]
    assert loads.call_count == 1


def test_workspace_stats_each_artifact_path_once_per_read(tmp_path, monkeypatch):
    report = tmp_path / "report.txt"
    directory = tmp_path / "outputs"
    missing = tmp_path / "missing"
    report.touch()
    directory.mkdir()
    called = []
    stat = Path.stat

    def count_stat(path, *args, **kwargs):
        called.append(path)
        return stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", count_stat)
    paths = ["report.txt", str(report), "missing", "outputs"]
    assert _resolve_workspace_artifact_entries(paths, str(tmp_path), extra_paths=paths) == [
        {"path": report.as_posix(), "type": "file"},
        {"path": directory.as_posix(), "type": "directory"},
    ]
    assert called == [report, missing, directory]


def test_tracker_reuses_summary_even_when_paths_exceed_the_cache(tmp_path, monkeypatch):
    result_file = tmp_path / "mcp_result.json"
    names = [f"artifact-{index:04d}.txt" for index in range(100)]
    atomic_write_json(result_file, {"output_paths": names})
    monkeypatch.setattr(job_result, "_PROJECTION_CACHE_BYTES", 1024)
    loads = Mock(wraps=json.load)
    monkeypatch.setattr(job_result.json, "load", loads)

    first = _extract_result_summary_from_job_artifacts(tmp_path)
    assert first is not None and first[0] == "Done"
    assert _extract_result_summary_from_job_artifacts(tmp_path) == first
    assert loads.call_count == 1
    assert job_result.read_job_result(result_file).output_paths == tuple(names)
    assert _extract_result_summary_from_job_artifacts(tmp_path) == first
    assert loads.call_count == 2
    atomic_write_json(result_file, {"status": "failed", "output_paths": names})
    assert _extract_result_summary_from_job_artifacts(tmp_path)[0] == "Failed"
    assert loads.call_count == 3


def test_text_block_business_failure_agrees_across_result_readers(tmp_path):
    payload = {"content": [{"type": "text", "text": '{"success": false}'}]}
    atomic_write_json(tmp_path / "mcp_result.json", payload)
    assert _result_outcome(payload) == (False, "success=false")
    assert _continuation_status({"state": "Done"}, payload) == ("failed", "success=false")
    state, summary = _extract_result_summary_from_job_artifacts(tmp_path)
    assert state == "Failed" and "[detected_failure] success=false" in summary


def test_log_text_remains_an_ordinary_result_and_tracker_cancellation_wins(tmp_path):
    payload = {"content": [{"type": "text", "text": "debug: status=failed was the previous attempt"}]}
    atomic_write_json(tmp_path / "mcp_result.json", payload)
    assert _result_outcome(payload) == (True, "")
    assert _extract_result_summary_from_job_artifacts(tmp_path)[0] == "Done"
    assert _continuation_status({"state": "Cancelled"}, payload)[0] == "cancelled"


@pytest.mark.parametrize(("message", "expected"), [
    ("中" * 220 + "\u2003" * 8192 + "\r\nnext", "中" * 220),
    (" \r\n" + "中" * 217 + "\r" * 8192 + "文" * 4 + "\r\nnext", "中" * 217 + "..."),
    ("\u2003" * 8192 + "JSON parse failed\r\nnext", "submit_job.input JSON 解析失败（常见于命令引号/转义问题）"),
    ("missing required argument\r\nnext", "参数缺失（请检查 input_config 与必填字段）"),
    ("ModuleNotFoundError\r\nnext", "运行环境缺少依赖或 PYTHONPATH 配置异常"),
    ("x" * 217 + "ModuleNotFoundError", "x" * 217 + "..."),
    ("\u2003\r\n", "fallback"),
])
def test_tracker_error_summary_preserves_excerpt_and_suggestions(tmp_path, message, expected):
    atomic_write_json(tmp_path / "mcp_result.json", {
        "isError": True,
        "structuredContent": {"error": {"message": message}},
        "content": [{"type": "text", "text": "fallback\r\nnext"}],
    })
    assert _extract_result_summary_from_job_artifacts(tmp_path) == ("Failed", expected)
