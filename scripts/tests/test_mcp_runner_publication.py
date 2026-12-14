import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
WORKER = """
import asyncio
import json
import sys
from pathlib import Path
from scripts import mcp_tool_job_runner as runner

directory, name, state = sys.argv[1:]
root = Path(directory)
original_lock = runner.lock_file

def observed_lock(handle, **options):
    try:
        original_lock(handle, **options)
    except BlockingIOError:
        (root / (name + ".waiting")).touch()
        raise

async def echo(*args):
    (root / (name + ".called")).touch()
    while not (root / "release").exists():
        await asyncio.sleep(0.01)
    return {"structuredContent": {"status": state}}

async def close():
    pass

runner.lock_file = observed_lock
runner.ensure_executor_mcp_env = lambda server: None
runner._run = echo
runner.MCPManager.close = close
sys.argv = [
    "runner", "--server", "fixture", "--tool", "echo",
    "--args-json", "{}", "--output-file", str(root / "result.json"),
]
raise SystemExit(runner.main())
"""


@pytest.mark.parametrize("state", ["completed", "failed", "interrupted"])
def test_concurrent_runners_reuse_only_the_final_published_result(tmp_path, state):
    workers = []

    def start(name):
        process = subprocess.Popen(
            [sys.executable, "-c", WORKER, str(tmp_path), name, state],
            cwd=ROOT,
            env={**os.environ, "MCP_TOOL_RUNNER_DUP_WAIT_SECONDS": "20"},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        workers.append(process)
        return process

    def wait_for(marker, process):
        deadline = time.monotonic() + 15
        while not (tmp_path / marker).exists():
            assert process.poll() is None, process.communicate()
            assert time.monotonic() < deadline, marker
            time.sleep(0.01)

    try:
        first = start("first")
        wait_for("first.called", first)
        os.utime(tmp_path / "result.json.runner.lock", (1, 1))
        duplicate = start("duplicate")
        wait_for("duplicate.waiting", duplicate)
        assert not (tmp_path / "result.json").exists()
        if state == "interrupted":
            first.kill()
        else:
            (tmp_path / "release").touch()
        first.communicate(timeout=15)
        output, _ = duplicate.communicate(timeout=15)
        assert not (tmp_path / "duplicate.called").exists()
        if state == "interrupted":
            assert duplicate.returncode == 1 and "remote outcome not confirmed" in output
            assert not (tmp_path / "result.json").exists()
            return

        receipt = json.loads(output.splitlines()[-1])
        result = json.loads((tmp_path / "result.json").read_text())
        expected_code = 0 if state == "completed" else 1
        assert first.returncode == duplicate.returncode == expected_code
        assert receipt["deduped"] and receipt["ok"] == (state == "completed")
        assert result["structuredContent"]["status"] == state
        assert result["runner_meta"]["pid"] == first.pid
    finally:
        for process in workers:
            if process.poll() is None:
                process.kill()
                process.communicate()


def test_mcp_runner_preserves_legacy_ownership_without_a_result(tmp_path):
    legacy_lock = tmp_path / "result.json.lock"
    legacy_lock.write_text("pid=1 ts=0\n")
    result = subprocess.run(
        [sys.executable, "-c", WORKER, str(tmp_path), "upgrade", "completed"],
        cwd=ROOT, capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 1 and "legacy runner lock present" in result.stdout
    assert legacy_lock.read_text() == "pid=1 ts=0\n"
    assert not (tmp_path / "upgrade.called").exists()
