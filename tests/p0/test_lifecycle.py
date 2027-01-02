"""P0-8/12 use actual entry points and published lifecycle callbacks."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import time
from collections import Counter
from contextlib import closing

import pytest

from scripts.dshlib import smoke


_DELAY_PROJECTION = """
from pathlib import Path
import time
from tcode_agent.server.launcher import main
from tcode_agent.session.manager import SessionManager
original = SessionManager._load_from_disk
def block():
    entered=Path.home()/'entered'
    if not entered.exists():
        entered.touch()
        for _ in range(400):
            if (entered.parent/'release').exists():
                break
            time.sleep(.05)
        else:
            raise TimeoutError('projection barrier')
    return original()
SessionManager._load_from_disk=staticmethod(block)
main()
"""


@pytest.mark.skipif(os.name == "nt", reason="POSIX process group and signals")
def test_slow_cold_open_and_first_send_on_existing_and_new_sessions(station, monkeypatch):
    requests = Counter()
    real = smoke.SmokeRequestHandler._handle_openai

    def count(self, payload):
        last = payload["messages"][-1]
        # The read-only workflow selector can make its own model request.
        kind = "turn" if last.get("content") == "执行 DSH-002 WebSocket smoke" else "selector"
        requests[kind] += 1
        return real(self, payload)

    monkeypatch.setattr(smoke.SmokeRequestHandler, "_handle_openai", count)
    stub = smoke.StubServices()
    with closing(stub):
        stub.start()
        setup = smoke._prepare_environment(station, stub)
        first, _ = smoke._server_websocket_plugin_scenario(setup, stub, 120)
        assert first["plugin_loaded"] and first["session_persisted"] and first["llm_calls"] == sum(requests.values())
        assert requests["turn"] == 1 and requests["selector"] <= 1
        env = smoke._base_env(setup)
        env.update(TCODE_WORKDIR=str(setup.server_root), TCODE_MCP_CONFIG=str(setup.empty_mcp_config))
        port = smoke._reserve_loopback_port()
        base = f"http://127.0.0.1:{port}"
        with (station / "process.log").open("w") as output:
            proc = subprocess.Popen(
                [sys.executable, "-B", "-c", _DELAY_PROJECTION, "--port", str(port),
                 "--host", "127.0.0.1", "--workdir", str(setup.server_root)],
                cwd=smoke.PROJECT_ROOT, env=env, stdout=output, stderr=output, start_new_session=True,
            )
            try:
                for _ in range(2400):
                    if (station / "home/entered").exists() or proc.poll() is not None:
                        break
                    time.sleep(.05)
                assert (station / "home/entered").exists(), (station / "process.log").read_text()[-800:]
                # Uvicorn cannot accept list, GET or chat before the startup barrier.
                with socket.socket() as probe:
                    assert probe.connect_ex(("127.0.0.1", port)) != 0
                assert stub.state.openai_calls == first["llm_calls"]
                (station / "home/release").touch()
                health = smoke._wait_for_health(proc, base, 20)
                assert health["maintenance"]["dispatch_epoch"] == 2
                old = "dsh-002-websocket-smoke"
                assert old in json.dumps(smoke._json_request(base + "/api/sessions", timeout=5))
                before = smoke._json_request(base + "/api/sessions/" + old, timeout=5)
                assert before["messages"][-1]["content"] == smoke.SMOKE_RESPONSE
                assert stub.state.openai_calls == first["llm_calls"]
                for index, sid in enumerate([old, "fresh"]):
                    previous = requests.copy()
                    result = asyncio.run(smoke._websocket_turn(base, sid, 25, request_id=f"cold-{index}"))
                    assert result["terminal_message"] and requests["turn"] == 2 + index
                    assert requests["selector"] - previous["selector"] <= 1
                    data = smoke._json_request(base + "/api/sessions/" + sid, timeout=5)
                    assert sum(m.get("content") == smoke.SMOKE_RESPONSE for m in data["messages"]) == 2 - index
                print("projection_ready=1 early_connect=0 old_read_llm=0 first_old=1 first_new=1", dict(requests))
            finally:
                smoke._stop_process_group(proc, timeout=12)
        assert proc.returncode in (0, 143)
