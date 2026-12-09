import json
from contextlib import ExitStack, nullcontext
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from tcode_agent.server import desktop_launcher, launcher


@pytest.fixture(autouse=True)
def isolate_launcher_environment():
    # Launchers configure their process directly, including previously unset keys.
    with patch.dict(os.environ):
        yield


def test_shell_env_loader_preserves_caller_flags_and_fails_on_source_error(tmp_path):
    root = tmp_path / "project"
    config = root / ".tcode-local"
    config.mkdir(parents=True)
    (config / "local.env").write_text('TCODE_FIXTURE_EXPORTED=yes\nPYTHON_BIN="/missing/fixture/python"\n')
    (config / "failed.env").write_text("return 7\n")
    loader = Path(__file__).resolve().parents[2] / "scripts" / "load_tcode_env.sh"
    script = r'''
source "$1"
set -a
load_tcode_env "$2" || exit 10
[[ "$-" == *a* ]] || exit 11
[ "$TCODE_FIXTURE_EXPORTED" = yes ] || exit 12
[ "$PYTHON_BIN" = "$(command -v python3)" ] || exit 13
set +a
export TCODE_ENV_FILE=.tcode-local/failed.env
if load_tcode_env "$2"; then exit 14; else [ "$?" = 7 ] || exit 15; fi
[[ "$-" != *a* ]] || exit 16
'''
    subprocess.run(["bash", "-c", script, "bash", str(loader), str(root)], check=True,
                   env={"PATH": os.environ["PATH"]}, capture_output=True, text=True)


def test_local_profile_is_explicit_and_loopback_only(monkeypatch, tmp_path):
    import importlib

    app = importlib.import_module("tcode_agent.server.app")
    monkeypatch.setattr(app, "run_server", Mock())
    monkeypatch.setattr(app, "create_static_dir", Mock())
    load = Mock()
    monkeypatch.setattr(launcher, "_load_env_file", load)
    for key in ("TCODE_WORKDIR", "TCODE_CONFIG_ROOT", "TCODE_ENV_FILE", "TCODE_AUTH_REQUIRED",
                "TCODE_ENTERPRISE_MODE", "TCODE_SANDBOX_ENABLED", "TCODE_SANDBOX_REQUIRE_RUNNER",
                "TCODE_ASYNC_WATCHER_ENABLED", "TCODE_RESEARCH_ENABLED"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("TCODE_ENV_FILE", "deployment.env")
    monkeypatch.setattr(sys, "argv", ["tcode-server", "--workdir", str(tmp_path)])
    launcher.main()
    load.assert_called_once_with("deployment.env")
    load.reset_mock()
    monkeypatch.setattr(sys, "argv", ["tcode-server", "--local", "--workdir", str(tmp_path)])
    launcher.main()
    load.assert_not_called()
    assert os.environ["TCODE_ENV_FILE"] == os.devnull
    assert os.environ["TCODE_ASYNC_WATCHER_ENABLED"] == "0"
    assert os.environ["TCODE_SANDBOX_ENABLED"] == "false"
    monkeypatch.setattr(sys, "argv", ["tcode-server", "--local", "--host", "0.0.0.0"])
    with pytest.raises(SystemExit):
        launcher.main()


@pytest.mark.parametrize(("local", "has_local_config", "explicit", "expected"), [
    (True, True, False, ".tcode-local"),
    (True, True, True, "explicit"),
    (True, False, False, "runtime"),
    (False, True, False, ".tcode-local"),
])
def test_local_config_root_discovery(monkeypatch, tmp_path, local, has_local_config, explicit, expected):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(launcher, "source_root", tmp_path / "installed-package")
    monkeypatch.setattr(launcher, "_configure_job_protocol", Mock(return_value=False))
    monkeypatch.setattr(launcher, "_configure_local_web", Mock())
    monkeypatch.setattr(launcher, "_load_env_file", Mock())
    monkeypatch.setattr(launcher, "_run", Mock())
    for name in ("runtime", "explicit"):
        (tmp_path / name).mkdir()
    if has_local_config:
        (tmp_path / ".tcode-local").mkdir()
        (tmp_path / ".tcode-local/tcode.json").write_text("{}")
    monkeypatch.setenv("TCODE_WORKDIR", str(tmp_path / "runtime"))
    monkeypatch.setenv("TCODE_CONFIG_ROOT", str(tmp_path / "explicit"))
    if not explicit:
        monkeypatch.delenv("TCODE_CONFIG_ROOT")
    monkeypatch.setattr(sys, "argv", ["tcode-server"] + (["--local"] if local else []))

    launcher.main()

    assert os.environ["TCODE_CONFIG_ROOT"] == str(tmp_path / expected)
    assert os.environ["TCODE_WORKDIR"] == str(tmp_path / "runtime")


def test_web_reuses_legacy_bridge_gateway(monkeypatch, tmp_path):
    from tcode_agent.runtime.bridge_worker import _resolve_bridge_mcp_config
    from tcode_agent.server import managed_job_protocol as managed

    primary = tmp_path / "mcp.json"
    primary.write_text(json.dumps({"echo-mcp": {"invocation_mode": "async"}}))
    legacy = tmp_path / "config/mcp_job_protocol_only.json"
    legacy.parent.mkdir()
    broker = {"url": "http://127.0.0.1:10121/mcp", "headers": {"X-Synthetic": "test"}}
    legacy.write_text(json.dumps({"job-protocol-mcp": broker}))
    monkeypatch.setenv("TCODE_WORKDIR", str(tmp_path))
    monkeypatch.setenv("TCODE_CONFIG_ROOT", str(tmp_path))
    monkeypatch.setenv("TCODE_MCP_CONFIG", str(primary))
    monkeypatch.setenv("TCODE_BRIDGE_MCP_CONFIG", "")
    monkeypatch.delenv("TCODE_INTERNAL_EXTERNAL_JOB_PROTOCOL", raising=False)
    monkeypatch.setenv("TCODE_MANAGED_JOB_PROTOCOL", "1")
    start = Mock(side_effect=AssertionError("external broker must win"))
    monkeypatch.setattr(managed, "managed_job_protocol", start)
    args = SimpleNamespace(local=False, host="127.0.0.1", port=8080, reload=False)
    with ExitStack() as stack:
        launcher._configure_job_protocol(stack, args, str(tmp_path))
        assert managed.effective_config({})["job-protocol-mcp"] == broker
        assert _resolve_bridge_mcp_config() == str(legacy)
    start.assert_not_called()


@pytest.mark.parametrize("config,expected", [
    (None, False),
    ({}, False),
    ({"job-protocol-mcp": {"url": "https://jobs.example.org/mcp"}}, False),
    ({"job-protocol-mcp": {"url": "http://localhost:10121/mcp"}}, False),
    ({"$desktop": {"managed_job_protocol": True}}, True),
    ({"echo-mcp": {"invocation_mode": "async", "url": "http://127.0.0.1:12345/mcp"}}, True),
    ({"$desktop": {"managed_job_protocol": True}, "job-protocol-mcp": {"url": "https://jobs.example.org/mcp"}}, False),
])
def test_desktop_only_starts_configured_managed_gateway(monkeypatch, tmp_path, config, expected):
    path = tmp_path / "desktop-mcp.json"
    monkeypatch.setenv("TCODE_DESKTOP_MCP_CONFIG", str(path))
    monkeypatch.delenv("TCODE_DESKTOP_PAUSE_REMOTE_SERVICES", raising=False)
    monkeypatch.delenv("TCODE_DESKTOP_MANAGED_JOB_PROTOCOL", raising=False)
    monkeypatch.delenv("TCODE_MANAGED_JOB_PROTOCOL", raising=False)
    monkeypatch.delenv("TCODE_PLUGIN_JOB_PROTOCOL_URL", raising=False)
    if config is not None:
        path.write_text(json.dumps(config))
    from tcode_agent.server import managed_job_protocol
    start = Mock(return_value=nullcontext("http://127.0.0.1:10121/mcp"))
    monkeypatch.setattr(managed_job_protocol, "managed_job_protocol", start)
    with ExitStack() as stack:
        result = desktop_launcher.start_optional_job_protocol(tmp_path, tmp_path, stack)
    assert bool(result) is expected
    assert start.call_count == int(expected)




def test_missing_artifact_has_configuration_hint(monkeypatch):
    from tcode_agent.artifact_services import artifact_service

    for key in ("TMCP_ARTIFACT_SERVICES", "TMCP_ARTIFACT_TARGET_SERVICES", "TMCP_ARTIFACT_SERVICE_ID"):
        monkeypatch.delenv(key, raising=False)
    with pytest.raises(ValueError, match="file transfer is not configured"):
        artifact_service()
