import asyncio
import base64
import io
import json
import subprocess
import sys

import pytest

from tcode_agent.tools.base import ToolContext
from tcode_agent.tools.builtin.grep import GrepTool
from tcode_agent.tools.sandbox_file_io import _WORKER


@pytest.mark.parametrize("sandbox", [False, True])
@pytest.mark.parametrize("mode", ["normal", "truncated", "limit", "missing"])
def test_grep_preserves_output_and_counts_with_bounded_matching(tmp_path, monkeypatch, sandbox, mode):
    root = tmp_path.resolve()
    target = root / "sample.txt"
    pattern = "你好"
    if mode == "normal":
        text = "other\r\n你好" + "\u2003" * (2 * 65536) + "\r\n你好尾巴"
    elif mode == "truncated":
        text = "x" * 65535 + pattern + "x" * 140000 + "\r\n你好尾巴"
    elif mode == "limit":
        text = "你好\n" * 1100
    else:
        text = "你\r\n好" + "\u2003" * (2 * 65536)
    target.write_bytes(text.encode("utf-8"))
    expected_lines = [f"{target}:{number}: {line.rstrip()}" for number, line in
                      enumerate(io.StringIO(text, newline=None), 1) if pattern in line][:1000]
    expected_output = "\n".join(expected_lines)
    truncated = len(expected_lines) == 1000 or len(expected_output) > 128000

    if sandbox:
        payload = {"operation": "grep", "path": "/workspace/sample.txt", "pattern": pattern}
        env = {"TALL_WORKSPACE": str(root), "TCODE_FILE_IO_REQUEST": base64.b64encode(json.dumps(payload).encode()).decode()}
        worker = subprocess.run([sys.executable, "-I", "-c", _WORKER], env=env, text=True,
                                encoding="utf-8", capture_output=True, check=True, timeout=10)
        report = json.loads(worker.stdout)
    else:
        monkeypatch.setattr("tcode_agent.runtime.sandbox.base.file_isolation_enabled", lambda: False)
        context = ToolContext("session", "message", "build", None, extra={"workdir": str(root)})
        result = asyncio.run(GrepTool().execute({"path": target.name, "pattern": pattern}, context))
        report = {**result.metadata, "output": result.output, "error": result.error}

    assert not report.get("error")
    assert report["count"] == len(expected_lines)
    assert report["scanned_files"] == 1
    assert report["truncated"] is truncated
    assert report["complete"] == (not truncated)
    if expected_output:
        assert report["output"] == expected_output[:128000]
    else:
        assert report["output"].startswith("No literal substring matches.")


def test_sandbox_grep_fits_the_transport_after_json_encoding(tmp_path):
    root = tmp_path.resolve()
    target = root / "sample.txt"
    match = 'needle\0😀"\t' * 100
    target.write_text(match + "\nneedle second\n", encoding="utf-8")
    payload = {"operation": "grep", "path": "/workspace/sample.txt", "pattern": "needle"}
    limit = 1024
    env = {
        "TALL_WORKSPACE": str(root),
        "TCODE_FILE_IO_REQUEST": base64.b64encode(json.dumps(payload).encode()).decode(),
        "TCODE_FILE_IO_RESPONSE_BYTES": str(limit),
    }
    worker = subprocess.run([sys.executable, "-I", "-c", _WORKER], env=env,
                            capture_output=True, check=True, timeout=10)
    assert len(worker.stdout) <= limit
    report = json.loads(worker.stdout)
    original = f"{target}:1: {match.rstrip()}\n{target}:2: needle second"
    assert report["count"] == 2 and report["truncated"] and not report["complete"]
    assert original.startswith(report["output"])
    next_char = original[len(report["output"])]
    next_size = len(json.dumps(next_char, ensure_ascii=False).encode()) - 2
    assert len(worker.stdout) + next_size > limit
