import os
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.parametrize("name", ["artifact-server", "sandbox-runner"])
def test_service_lifecycle_owns_its_child(tmp_path, name):
    root = Path(__file__).resolve().parents[2]
    entry = root / "scripts" / f"start_{name.replace('-', '_')}.sh"
    child_log = tmp_path / "child.pid"
    python = tmp_path / "fake-python"
    python.write_text(f"#!{sys.executable}\n" + """\
import os
from pathlib import Path
import signal
import sys

if sys.argv[1] == '-c':
    if len(sys.argv) > 3 and sys.argv[3].endswith('/health'):
        visible = Path(os.environ['CHILD_LOG']).is_file()
        sys.exit(not (visible and os.environ.get('READY') == '1'))
    sys.exit(0)
if os.environ.get('CHILD_EXIT'):
    sys.exit(int(os.environ['CHILD_EXIT']))
Path(os.environ['CHILD_LOG']).write_text(str(os.getpid()))
signal.pause()
""")
    python.chmod(0o700)
    sleep = tmp_path / "sleep"
    sleep.write_text("#!/bin/sh\n/bin/sleep 0.03\n")
    sleep.chmod(0o700)
    environment = {
        'PATH': f"{tmp_path}:{os.environ['PATH']}", 'PYTHON_BIN': str(python),
        'TCODE_ENV_FILE': str(tmp_path / 'service.env'),
        'TCODE_SANDBOX_RUNNER_SERVICE_LOG_DIR': str(tmp_path),
        'TCODE_SANDBOX_RUNNER_SERVICE_PID_DIR': str(tmp_path),
        'TCODE_SANDBOX_RUNNER_HOST': '::1',
        'LOG_DIR': str(tmp_path), 'PID_DIR': str(tmp_path), 'CHILD_LOG': str(child_log),
    }
    (tmp_path / 'service.env').touch()
    pid_file = tmp_path / f'{name}.pid'

    def run(*args, **overrides):
        return subprocess.run(
            ['/bin/bash', str(entry), *args], cwd=root, env={**environment, **overrides},
            capture_output=True, text=True, timeout=10,
        )

    assert run('start', CHILD_EXIT='7').returncode == 7
    assert not pid_file.exists()
    try:
        started = run('start', '-d', READY='1')
        assert started.returncode == 0, started.stderr
        pid = pid_file.read_text().strip()
        assert child_log.read_text() == pid
        assert '[up]' in run('status').stdout
        assert '[skip]' in run('start', '-d').stdout
        assert pid_file.read_text().strip() == pid
    finally:
        run('stop')
    assert not pid_file.exists()
    assert '[down]' in run('status').stdout

    child_log.unlink(missing_ok=True)
    try:
        failed = run('start', '-d')
        assert failed.returncode == 1 and 'failed to become ready' in failed.stderr
        assert not pid_file.exists()
        with pytest.raises(ProcessLookupError):
            os.kill(int(child_log.read_text()), 0)
    finally:
        if pid_file.exists():
            run('stop')


def test_tmcp_stop_leaves_retired_service_pid_files_alone(tmp_path):
    root = Path(__file__).resolve().parents[2]
    env_file = tmp_path / "service.env"
    env_file.touch()
    current = tmp_path / "paper-search.pid"
    retired = tmp_path / "paper-arxiv.pid"
    current.write_text("2147483647")
    retired.write_text("2147483647")
    result = subprocess.run(
        ["/bin/bash", str(root / "scripts/start_tmcp_mcp.sh"), "stop", "paper-search"],
        cwd=tmp_path,
        env={
            "PATH": os.environ["PATH"],
            "PYTHON_BIN": sys.executable,
            "TCODE_ENV_FILE": str(env_file),
            "TCODE_WORKDIR": str(tmp_path),
            "TMCP_BROKER_SECRET": "locally-isolated-fixture-value",
            "LOG_DIR": str(tmp_path),
            "PID_DIR": str(tmp_path),
        },
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert not current.exists()
    assert retired.read_text() == "2147483647"
