"""A test-owned child implements MCP over loopback. No dependency on an external gateway."""
import asyncio
from contextlib import ExitStack
import json
import os
from pathlib import Path
import secrets
import socket

import pytest

from tcode_agent.mcp.manager_auto import MCPManager
from tcode_agent.runtime.workspace_registry import registry_workspace
from tcode_agent.server import desktop_bridges as bridges
from tcode_agent.server.desktop_config import prepare_services


CHILD = """
from http.server import HTTPServer, BaseHTTPRequestHandler
import json, sys
class Service(BaseHTTPRequestHandler):
    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        method = req["method"]
        if method == "notifications/initialized":
            self.send_response(202)
            self.end_headers()
            return
        if method == "initialize":
            data = dict(protocolVersion=req['params']['protocolVersion'], capabilities={'tools': {}},
                        serverInfo={'name':'fixture','version':'1'})
        elif method == "tools/list":
            data = dict(tools=[{'name':'repeat_text','inputSchema':{'type':'object','properties':{'s':{'type':'string'}}}}])
        elif method == "tools/call":
            assert req["params"]["name"] == "repeat_text"
            data = dict(content=[{'type':'text','text':req['params']['arguments']['s']}])
        else:
            data = {}
        raw = json.dumps(dict(jsonrpc='2.0', id=req['id'], result=data)).encode()
        self.send_response(200)
        self.send_header('Content-Type','application/json')
        self.end_headers()
        self.wfile.write(raw)
HTTPServer(('127.0.0.1', int(sys.argv[sys.argv.index('--port')+1])), Service).serve_forever()
"""


@pytest.fixture
def local(home, monkeypatch):
    service = "reader-" + secrets.token_hex(4)
    monkeypatch.setattr(bridges, "BRIDGES", {service: {"directory": "reader", "legacy_loopback": True}})
    monkeypatch.setenv("TCODE_CONFIG_ROOT", str(home))
    monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1")
    monkeypatch.delenv("TCODE_DESKTOP_PAUSE_REMOTE_SERVICES")
    folder = home / "reader"
    folder.mkdir()
    (folder / "upstream.json").write_text("{}")
    return service


def define(home, port, **kwargs):
    data = dict(host="127.0.0.1", port=port, enabled=True, startup_timeout_seconds=4,
                upstream="upstream.json", command=["{python}", "-I", "-c", CHILD])
    (home / "reader" / "service.json").write_text(json.dumps({**data, **kwargs}))


def effective(home, active):
    prepare_services(home, home / "runtime", bridges=active)
    return json.loads(Path(os.environ["TCODE_MCP_CONFIG"]).read_text())


def test_discovery_survives_an_unreachable_gateway_and_drops_closed_tools(home, local):
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    define(home, port)
    with socket.socket() as offline, ExitStack() as stack, registry_workspace(home):
        offline.bind(("127.0.0.1", 0))  # Deliberately not listening.
        url = f"http://127.0.0.1:{offline.getsockname()[1]}/mcp"
        gateway = "job-protocol-mcp"
        source = home / "desktop-mcp.json"
        source.write_text(json.dumps({gateway: {"url": url, "timeout": 1000}}))
        original = source.read_bytes()
        active = bridges.start_optional_bridges(home, home / "runtime", stack)
        assert effective(home, active)[local]["url"] == f"http://127.0.0.1:{port}/mcp"

        async def check():
            try:
                await asyncio.gather(*(MCPManager.initialize(str(home)) for _ in range(3)))
                assert MCPManager._status[gateway].status == "failed"
                assert MCPManager._status[local].status == "connected"
                assert set(await MCPManager.get_tools()) == {f"mcp_{local}_repeat_text"}
                answer = await MCPManager.call_tool(local, "repeat_text", {"s": "offline control"})
                assert answer["content"][0]["text"] == "offline control"
                disposed = []
                MCPManager._clients[local].skill_disposers.append(lambda: disposed.append(local))
                stack.close()
                assert active[local].worker.poll() is not None
                assert (await MCPManager.reconnect_server(local)).status == "failed"
                assert not await MCPManager.get_tools()
                assert disposed == [local]
                assert local not in effective(home, active)
                with socket.socket() as replacement:
                    replacement.bind(("127.0.0.1", 0))
                    new_port = replacement.getsockname()[1]
                define(home, new_port)
                restarted = bridges.start_optional_bridges(home, home / "runtime", stack)
                assert effective(home, restarted)[local]["url"].endswith(f":{new_port}/mcp")
                await MCPManager.reload_config(str(home))
                assert set(await MCPManager.get_tools()) == {f"mcp_{local}_repeat_text"}
                assert (await MCPManager.call_tool(local, "repeat_text", {"s": "recovered"}))["content"][0]["text"] == "recovered"
            finally:
                await MCPManager.close()
        asyncio.run(check())
        assert source.read_bytes() == original


def test_occupied_port_never_adopted_or_persisted(home, local):
    with socket.socket() as occupied, ExitStack() as stack:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen()
        port = occupied.getsockname()[1]
        define(home, port)
        assert not bridges.start_optional_bridges(home, home / "runtime", stack)
        source = home / "desktop-mcp.json"
        source.write_text(json.dumps({local: {"url": f"http://127.0.0.1:{port}/mcp"}}))
        assert local not in effective(home, {})
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            pass
        remote = {"url": "https://service.invalid/mcp"}
        source.write_text(json.dumps({local: remote}))
        assert effective(home, {})[local] == remote


def test_disabled_invalid_or_failed_optional_service_is_local_to_its_binding(home, local, monkeypatch):
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    source = home / "desktop-mcp.json"
    source.write_text(json.dumps({"separate": {"url": "https://service.invalid/mcp"}}))
    with ExitStack() as stack:
        for overrides in ({"enabled": False}, {"host": "0.0.0.0"}, {"upstream": "../desktop-mcp.json"},
                          {"command": [str(home / "absent")]}):
            define(home, port, **overrides)
            assert not bridges.start_optional_bridges(home, home / "runtime", stack)
            assert set(effective(home, {})) == {"separate"}
        define(home, port)
        monkeypatch.setenv("TCODE_DESKTOP_PAUSE_REMOTE_SERVICES", "1")
        assert not bridges.start_optional_bridges(home, home / "runtime", stack)
        assert not effective(home, {})
