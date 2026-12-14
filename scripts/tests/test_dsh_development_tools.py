import argparse
import json
import os
import sys
from pathlib import Path

import pytest

from scripts.dshlib import config_catalog, test_runner, transcript


def test_bounded_pytest_uses_configured_testpaths(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\ntestpaths = ["scripts/tests", "tests/test_retained.py"]\n',
        encoding="utf-8",
    )
    for name in (
        "scripts/tests/test_public.py",
        "scripts/tests/nested/other_test.py",
        "tests/test_retained.py",
        "tests/test_local.py",
    ):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()

    configured = ["scripts.tests.nested.other_test", "scripts.tests.test_public", "tests.test_retained"]
    assert test_runner._discover_test_modules(tmp_path, framework="pytest", includes=()) == configured
    assert test_runner._discover_test_modules(tmp_path, framework="pytest", includes=("tests.test_local",)) == [
        *configured[:2], "tests.test_local", configured[-1],
    ]
    assert test_runner._discover_test_modules(tmp_path, framework="unittest", includes=()) == [
        "tests.test_local", "tests.test_retained",
    ]


def test_unittest_discovery_keeps_large_test_list_separate_from_output(tmp_path):
    (tmp_path / "dsh_fixture.py").write_text(
        "import unittest\n"
        "print('x' * 20000)\n"
        "class LargeFixture(unittest.TestCase):\n"
        "    pass\n"
        "for index in range(500):\n"
        "    name = f'test_{index:04d}_with_a_long_stable_method_name'\n"
        "    setattr(LargeFixture, name, lambda self: None)\n",
        encoding="utf-8",
    )
    ids, result = test_runner._worker_test_ids("dsh_fixture", project_root=tmp_path, timeout_seconds=10)
    assert result.status == "passed"
    assert len(result.output_tail) == 16000
    assert len(ids) == 500
    assert ids[-1] == "dsh_fixture.LargeFixture.test_0499_with_a_long_stable_method_name"


def test_bounded_runner_returns_the_combined_tail_of_both_streams(tmp_path):
    script = (
        "import sys; out = sys.stdout.buffer; err = sys.stderr.buffer; "
        "out.write(b'a' * (512 * 1024)); err.write(b' ' * (512 * 1024)); "
        "out.write('完成\\r\\n'.encode()); err.write(b'\\xffdiagnostic\\r'); sys.exit(3)"
    )
    outcome = test_runner._run_process([sys.executable, "-c", script], cwd=tmp_path, timeout_seconds=10)
    assert (outcome.status, outcome.return_code) == ("failed", 3)
    assert outcome.output_tail == " " * (16_000 - len("�diagnostic\n")) + "�diagnostic\n"

    script = "import sys; print('stdout'); sys.stderr.write('  \\r\\n  ')"
    outcome = test_runner._run_process([sys.executable, "-c", script], cwd=tmp_path, timeout_seconds=10)
    assert (outcome.status, outcome.return_code, outcome.output_tail) == ("passed", 0, "stdout\n")


@pytest.mark.skipif(os.name == "nt", reason="requires POSIX process groups")
def test_bounded_runner_times_out_when_a_descendant_keeps_the_pipes_open(tmp_path):
    child = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('child ready', flush=True); time.sleep(20)"
    script = f"import subprocess, sys; subprocess.Popen([sys.executable, '-c', {child!r}]); print('parent done')"
    outcome = test_runner._run_process([sys.executable, "-c", script], cwd=tmp_path, timeout_seconds=1)
    assert (outcome.status, outcome.return_code) == ("timeout", None)
    assert "parent done\n" in outcome.output_tail and "child ready\n" in outcome.output_tail
    assert outcome.duration_seconds < 10


def test_bounded_unittest_module_filter_selects_its_methods(tmp_path, monkeypatch):
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "__init__.py").touch()
    (tests / "test_example.py").write_text(
        "import unittest\nclass Example(unittest.TestCase):\n"
        "    def test_included(self): pass\n    def test_excluded(self): self.fail()\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(test_runner, "repo_root", lambda: tmp_path)
    parser = argparse.ArgumentParser()
    test_runner.add_arguments(parser)
    report = tmp_path / "report.json"
    args = parser.parse_args([
        "--granularity", "test", "--include", "tests.test_example", "--exclude", "*.test_excluded",
        "--report", str(report),
    ])
    assert test_runner.run(args) == 0
    [record] = json.loads(report.read_text(encoding="utf-8"))["records"]
    assert record["target"] == "tests.test_example.Example.test_included"


def test_transcript_checks_actual_jsonl_bytes_and_replays_once(tmp_path, monkeypatch):
    event = {"kind": "message", "payload": "first\u2028second\u0085third"}
    case = {"schema": transcript.SCHEMA, "case_id": "unicode", "events": [event], "expected": [event]}
    path = tmp_path / "case.jsonl"
    original = transcript.render_fixture_file([case]).encode("utf-8").replace(b"\n", b"\r\n")
    path.write_bytes(original)
    read_bytes = Path.read_bytes
    reads = []

    def track_read(file):
        reads.append(file)
        return read_bytes(file)

    monkeypatch.setattr(Path, "read_bytes", track_read)
    errors, cases, events = transcript.check_fixtures(tmp_path)
    assert len(errors) == 1 and "字节格式" in errors[0]
    assert (cases, events) == (1, 1)
    assert reads == [path]
    assert transcript.update_fixtures(tmp_path) == 1
    assert transcript.check_fixtures(tmp_path) == ([], 1, 1)
    assert transcript.fixture_summary(tmp_path)["event_count"] == 1


def test_transcript_rejects_duplicate_before_writing_any_fixture(tmp_path):
    case = {"schema": transcript.SCHEMA, "case_id": "duplicate", "events": [{"kind": "message"}], "expected": []}
    contents = transcript.render_fixture_file([case]).encode("utf-8")
    first = tmp_path / "a.jsonl"
    first.write_bytes(contents)
    (tmp_path / "b.jsonl").write_bytes(contents)
    with pytest.raises(ValueError, match="case_id 重复"):
        transcript.update_fixtures(tmp_path)
    assert first.read_bytes() == contents


def test_config_catalog_redacts_write_only_fields_and_their_children():
    schema = {"properties": {
        "input": {"writeOnly": True, "default": "fixture-only"},
        "settings": {"writeOnly": True, "properties": {"value": {"default": "nested fixture"}}},
        "rows": {"items": {"writeOnly": True, "properties": {"value": {"default": "array fixture"}}}},
        "visible": {"default": "public"},
    }}
    records = {
        item["path"]: item for item in config_catalog._walk_config_keys(schema, prefix="", file="fixture", from_schema=True)
    }
    for name in ("input", "settings.value", "rows[].value"):
        assert records[name]["secret"]
        assert records[name]["default"] == "<redacted>"
    assert records["visible"]["default"] == '"public"'
