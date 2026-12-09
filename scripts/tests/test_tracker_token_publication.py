import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from tcode_agent.runtime.tracker_token import ensure_tracker_token, read_tracker_token


def test_concurrent_tracker_starts_use_one_published_token(tmp_path):
    token_path = tmp_path / "tracker.token"
    environment = {
        **os.environ,
        "TCODE_TRACKER_API_TOKEN": "",
        "TCODE_TRACKER_API_TOKEN_FILE": str(token_path),
    }
    command = [sys.executable, "-m", "tcode_agent.runtime.tracker_token", "ensure"]
    workers = [
        subprocess.Popen(
            command, env=environment, cwd=Path(__file__).resolve().parents[2],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        for _ in range(6)
    ]
    tokens = []
    try:
        for worker in workers:
            output, _ = worker.communicate(timeout=20)
            assert worker.returncode == 0
            tokens.append(output)
    finally:
        for worker in workers:
            if worker.poll() is None:
                worker.kill()
                worker.communicate()
    assert len(set(tokens)) == 1
    assert token_path.read_bytes() == tokens[0]
    if os.name == "posix":
        assert stat.S_IMODE(token_path.stat().st_mode) == 0o600


def test_tracker_token_rejects_a_link_to_another_file(tmp_path):
    target = tmp_path / "existing"
    target.write_text("fixture\n")
    token_path = tmp_path / "tracker.token"
    try:
        token_path.symlink_to(target)
    except (NotImplementedError, OSError):
        pytest.skip("filesystem does not permit symlinks")
    environment = {"TCODE_TRACKER_API_TOKEN_FILE": str(token_path)}
    with pytest.raises(RuntimeError, match="regular file"):
        read_tracker_token(environment)
    with pytest.raises(RuntimeError, match="regular file"):
        ensure_tracker_token({**environment, "TCODE_TRACKER_API_TOKEN": "new-fixture"})
    assert token_path.is_symlink()
    assert target.read_text() == "fixture\n"
