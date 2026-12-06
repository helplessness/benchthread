"""Opt-in live check of the exact Bash entry point on loopback port 10198."""
import asyncio
import hashlib
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import HTTPException
import httpx
import pytest

from tcode_agent.server import mcp_config_api as api


@pytest.mark.skipif(os.environ.get("TCODE_GNINA_BASH_SMOKE") != "1", reason="opt-in fixed port 10198")
def test_gnina_bash_start_issue_and_desktop_bind(tmp_path, monkeypatch):
    project = Path(__file__).resolve().parents[2]
    with socket.socket() as probe:
        # Fail without touching the listener if the requested test port is already occupied.
        probe.bind(("127.0.0.1", 10198))
    tmp = tmp_path.resolve()
    config = tmp / "mcp_host.env"
    config.touch()
    env = {
        "PATH": os.environ["PATH"], "HOME": str(tmp), "PYTHON_BIN": sys.executable,
        "TCODE_ENV_FILE": str(config), "PID_DIR": str(tmp / "pids"), "LOG_DIR": str(tmp / "logs"),
        "TCODE_WORKDIR": str(tmp / "runtime"), "TMCP_ARTIFACT_RUN_ROOT": str(tmp / "runs"),
        "TMCP_BROKER_SECRET_FILE": str(tmp / "broker-must-not-exist"),
    }

    def bash(action, *args):
        return subprocess.run(
            ["bash", str(project / "scripts/start_tmcp_mcp.sh"), action, "gnina-test", *args],
            env=env, capture_output=True, text=True, timeout=20,
        )

    base = "http://127.0.0.1:10198"
    try:
        started = bash("start")
        assert started.returncode == 0, started.stdout + started.stderr
        with httpx.Client(trust_env=False, timeout=1) as http:
            for _ in range(80):
                try:
                    assert http.get(base + "/artifact/health").status_code == 401
                    break
                except httpx.TransportError:
                    time.sleep(.1)
            else:
                pytest.fail((tmp / "logs/gnina-test.log").read_text())
            assert not Path(env["TMCP_BROKER_SECRET_FILE"]).exists()
            assert not (tmp / "pids/gnina.pid").exists()
            keys = [bash("issue-token", user) for user in ("alice", "bob")]
            tokens = {}
            for user, key in zip(("alice", "bob"), keys, strict=True):
                assert key.returncode == 0, key.stderr
                token = key.stdout.strip()
                assert re.fullmatch(r"[A-Za-z0-9_-]{43}", token)
                tokens[user] = {"Authorization": "Bearer " + token}

            monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1")
            monkeypatch.setenv("TCODE_DESKTOP_DEV_LOCAL_SERVICES", "1")
            monkeypatch.setenv("TCODE_DESKTOP_PAUSE_REMOTE_SERVICES", "0")
            monkeypatch.setenv("TCODE_DESKTOP_MCP_CONFIG", str(tmp / "desktop.json"))
            monkeypatch.setenv("TMCP_ARTIFACT_SERVICES", "{}")
            monkeypatch.delenv("TCODE_MCP_CONFIG", raising=False)
            monkeypatch.setattr(api, "_require_admin", lambda _: None)
            monkeypatch.setattr(api, "require_current_user", lambda _: SimpleNamespace(tenant_id="test", user_id="alice"))
            monkeypatch.setattr(api, "_reload", AsyncMock())
            req = SimpleNamespace(json=AsyncMock(return_value={
                "url": base + "/mcp", "headers": {"Authorization": "Bearer invalid"},
                "personal_artifact": True, "create_only": True,
            }))
            with pytest.raises(HTTPException):
                asyncio.run(api._put_mcp_config("personal-gnina", req))
            assert not (tmp / "desktop.json").exists()
            req.json.return_value["headers"] = tokens["alice"]
            saved = asyncio.run(api._put_mcp_config("personal-gnina", req))
            assert saved["saved"] and saved["server"]["personal_artifact"]
            assert tokens["alice"]["Authorization"] not in str(saved)
            assert asyncio.run(api.test_mcp_service("personal-gnina", req))["tools"] > 0

            fixture = os.environ.get("GNINA_TEST_LIGAND")
            payload = Path(fixture).read_bytes() if fixture else b"Gnina file transport test\n"
            uploaded = http.post(base + "/artifact/api/v1/artifacts", headers=tokens["alice"],
                                 files={"file": ("fixture.sdf", payload)}).raise_for_status().json()
            route = base + "/artifact/api/v1/artifacts/" + uploaded["artifact_id"] + "/content"
            actual = http.get(route, headers=tokens["alice"]).raise_for_status().content
            assert hashlib.sha256(actual).digest() == hashlib.sha256(payload).digest()
            assert http.get(route, headers=tokens["bob"]).status_code == 404
    finally:
        bash("stop")
