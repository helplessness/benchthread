import asyncio
import os
from dataclasses import replace
from pathlib import Path

import pytest

from tcode_agent.runtime.sandbox.base import SandboxJob, load_sandbox_config
from tcode_agent.runtime.sandbox.docker_gvisor import DockerGvisorRuntime
from tcode_agent.server._shared import _extract_result_summary_from_job_artifacts


def test_failed_job_summary_reads_only_a_bounded_log_suffix(tmp_path, monkeypatch):
    exit_file = tmp_path / "job.exitcode"
    exit_file.write_text("17\n")
    log_file = tmp_path / "job.log"
    with log_file.open("wb") as handle:
        handle.seek(128 * 1024 * 1024)
        handle.write("\r\n求解失败\r\n \r\n".encode())
    open_path = Path.open
    read_sizes = []

    class CountedLog:
        def __init__(self, handle):
            self.handle = handle

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.handle.close()

        def seek(self, *args):
            return self.handle.seek(*args)

        def read(self, size):
            read_sizes.append(size)
            return self.handle.read(size)

    def track_log_reads(path, *args, **kwargs):
        handle = open_path(path, *args, **kwargs)
        return CountedLog(handle) if path == log_file else handle

    monkeypatch.setattr(Path, "open", track_log_reads)
    state, summary = _extract_result_summary_from_job_artifacts(tmp_path)
    assert state == "Failed"
    assert summary.endswith("求解失败")
    assert read_sizes == [64 * 1024]

    with open_path(log_file, "ab") as handle:
        handle.write(b"\n" * 20)
    assert "最后日志" not in _extract_result_summary_from_job_artifacts(tmp_path)[1]

    exit_file.write_text("0\n")
    assert _extract_result_summary_from_job_artifacts(tmp_path)[0] == "Done"
    exit_file.write_text("1" * 129)
    assert _extract_result_summary_from_job_artifacts(tmp_path) is None


@pytest.mark.skipif(os.name != "posix", reason="gVisor job control uses POSIX descriptors")
def test_persistent_and_finalized_sandbox_logs_share_cutoff(tmp_path):
    workspace = tmp_path / "workspace"
    job_id = "sbx_123"
    job_dir = workspace / ".tcode-runtime" / "jobs" / job_id
    job_dir.mkdir(parents=True)
    runtime = DockerGvisorRuntime(
        replace(
            load_sandbox_config(),
            workspace_root=tmp_path,
            workspace_snapshots=False,
            job_log_root=str(tmp_path / "logs"),
            runtime_state_file=str(tmp_path / "runtimes.sqlite"),
            job_output_response_max_bytes=128,
        )
    )
    persistent = SandboxJob(
        job_id,
        "",
        "",
        "",
        metadata={"persistent_runtime": True, "persistent_host_workspace": str(workspace)},
    )
    finalized = SandboxJob(job_id, "", "", "", metadata={"workspace_finalized": True})
    expected = "求解失败"
    for log_file, job, marker in (
        (job_dir / "output.log", persistent, "[job output tail truncated]"),
        (runtime.job_log_root / f"{job_id}.log", finalized, "[log tail truncated]"),
    ):
        log_file.write_bytes(b"first\n" * 50 + f"check\r\n{expected}".encode())
        assert asyncio.run(runtime.job_output(job, lines=2)) == f"check\n{expected}"
        log_file.write_bytes(b"x" * 500 + expected.encode())
        assert asyncio.run(runtime.job_output(job, lines=1)) == (
            f"{marker}\n" + "x" * (128 - len(expected.encode())) + expected
        )
