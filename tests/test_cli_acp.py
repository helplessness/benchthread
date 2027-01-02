"""Opt-in CLI and ACP contracts. Only disposable homes, loopback fixtures and injected clients."""

import asyncio
from contextlib import asynccontextmanager
import io
import json
import os
import signal
import subprocess
import sys
import threading
import uuid
from types import SimpleNamespace

import httpx
import pytest

from scripts.dshlib import smoke
from tcode_agent.acp.server import Server
from tcode_agent.cli import _parse
from tcode_agent.cli_gateway import Gateway
from tcode_agent.cli_turn import CLIError, Turn, transcript
from tcode_agent.types import Message, ToolCall, ToolState


@pytest.fixture
def site(tmp_path):
    stub = smoke.StubServices()
    stub.start()
    try:
        paths = smoke._prepare_environment(tmp_path.resolve(), stub)
        env = smoke._base_env(paths, config_root=paths.cli_config_root)
        env.update(TCODE_WORKDIR=str(paths.cli_workspace),
                   TCODE_MCP_CONFIG=str(paths.cli_config_root / "mcp-empty.json"))
        yield SimpleNamespace(root=paths.cli_workspace, env=env, config=paths.cli_config_root,
                              state=stub.state)
    finally:
        stub.close()


def _cli(site, *args, module="tcode", stdin="", code=0):
    result = subprocess.run(
        [sys.executable, "-B", "-m", module, *args], input=stdin, text=True,
        capture_output=True, env=site.env, cwd=site.root, timeout=60,
    )
    assert result.returncode == code, (result.returncode, result.stdout, result.stderr)
    return result.stdout


def test_cli_recovery_and_idempotent_retry(site):
    assert "BenchThread" in _cli(site, "--version")
    assert "BenchThread" in _cli(site, "--version", module="tcode_agent")
    assert json.loads(_cli(site, "exec", "--json", code=2))["status"] == "invalid_request"
    assert not _cli(site, stdin=" \n", code=2)
    assert json.loads(_cli(site, "exec", "--model", "x" * 301, "--json", "test", code=2))["status"] == "invalid_request"
    frame = '{"jsonrpc":"2.0","id":0,"method":"initialize","params":{"protocolVersion":1}}'
    assert json.loads(_cli(site, "--json", stdin="\n" + frame + "\n", code=2))["code"] == "acp_required"
    assert not (site.root / ".tcode").exists()
    (site.root / ".tcode/skills/example").mkdir(parents=True)
    (site.root / ".tcode/skills/example/SKILL.md").write_text("# Example\n")
    state = site.root / ".tcode/existing-state"
    state.write_bytes(b"existing data")
    assert json.loads(_cli(site, "--list-sessions", "--json", code=6))["code"] == "approval_missing"
    assert state.read_bytes() == b"existing data"
    state.unlink()
    model = site.config / "tcode.json"
    original = model.read_bytes()
    model.write_text('{"plugins":[]}')
    args = ["exec", "--json", "-p", "hello", "--session-id", "thread-1", "--run-id", "turn-1"]
    assert json.loads(_cli(site, *args, code=1))["code"] == "model_configuration"
    model.write_bytes(original)
    assert json.loads(_cli(site, *args, "--agent", "does-not-exist", code=2))["code"] == "invalid_agent_config"
    assert json.loads(_cli(site, *args, "--resume", code=2))["code"] == "session_not_found"
    assert json.loads(_cli(site, "--list-sessions", "--json"))["sessions"] == []
    assert site.state.openai_calls == 0
    result = json.loads(_cli(site, *args))
    assert (result["status"], result["content"]) == ("completed", smoke.SMOKE_RESPONSE)
    calls = site.state.openai_calls
    assert calls > 0 and json.loads(_cli(site, *args)) == {**result, "replayed": True}
    args[3] = "different"
    assert json.loads(_cli(site, *args, code=6))["code"] == "run_id_conflict"
    assert site.state.openai_calls == calls
    chunks = _cli(site, "exec", "--resume", "--session-id", "thread-1", "--output-format",
                  "stream-json", stdin="another turn", module="tcode_agent.cli")
    events = [json.loads(line) for line in chunks.splitlines()]
    assert events[0]["type"] == "run.started" and events[-1]["type"] == "result"
    assert "".join(x["delta"] for x in events if x["type"] == "message.delta") == smoke.SMOKE_RESPONSE
    assert len({e["run_id"] for e in events}) == 1
    assert _cli(site, "--result-only", "--prompt", "plain").strip() == smoke.SMOKE_RESPONSE


@asynccontextmanager
async def _agent(site):
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-B", "-m", "tcode_agent", "acp", cwd=site.root, env=site.env,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )

    async def request(rid, method, **params):
        frame = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}
        process.stdin.write(json.dumps(frame).encode() + b"\n")
        await process.stdin.drain()
        updates = []
        async with asyncio.timeout(45):
            while line := await process.stdout.readline():
                packet = json.loads(line)
                assert packet["jsonrpc"] == "2.0"
                if packet.get("id") == rid:
                    return packet, updates
                assert packet["method"] == "session/update"
                updates.append(packet["params"]["update"])
        pytest.fail("Unexpected EOF on protocol stream")

    try:
        hello, _ = await request(0, "initialize", protocolVersion=2,
                                 clientCapabilities={"elicitation": {"form": {}}})
        assert hello["result"]["protocolVersion"] == 1
        assert hello["result"]["agentCapabilities"]["loadSession"]
        yield request
    finally:
        process.stdin.close()
        try:
            await asyncio.wait_for(process.wait(), 15)
        except TimeoutError:
            process.kill()
            await process.wait()
            raise
        assert process.returncode == 0, await process.stderr.read()


def test_acp_open_pipe_restart_and_workspace_binding(site):
    async def flow():
        opts = {"cwd": str(site.root), "mcpServers": []}
        async with _agent(site) as request:
            assert site.state.openai_calls == 0
            wrong, _ = await request(1, "session/new", cwd=str(site.root.parent), mcpServers=[])
            assert wrong["error"]["code"] == -32602
            opened, _ = await request(2, "session/new", **opts)
            sid = opened["result"]["sessionId"]
            assert site.state.openai_calls == 0
            for index in (3, 4):
                reply, updates = await request(index, "session/prompt", sessionId=sid,
                                                prompt=[{"type": "text", "text": f"turn {index}"}])
                assert reply["result"]["stopReason"] == "end_turn"
                assert "".join(u["content"]["text"] for u in updates
                               if u["sessionUpdate"] == "agent_message_chunk") == smoke.SMOKE_RESPONSE
            rows, _ = await request(5, "session/list", cwd=str(site.root))
            assert [s["sessionId"] for s in rows["result"]["sessions"]] == [sid]
            assert json.loads(await asyncio.to_thread(
                _cli, site, "--list-sessions", "--json", "--lock-timeout", "0"
            ))["sessions"][0]["session_id"] == sid
        calls = site.state.openai_calls
        async with _agent(site) as request:
            loaded, messages = await request(6, "session/load", sessionId=sid, **opts)
            assert loaded["result"] == {}
            assert [m["content"]["text"] for m in messages if m["sessionUpdate"] == "user_message_chunk"] == [
                "turn 3", "turn 4",
            ]
            await request(7, "session/close", sessionId=sid)
            resumed, messages = await request(8, "session/resume", sessionId=sid, **opts)
            assert not messages and resumed["result"] == {}
            assert site.state.openai_calls == calls
    asyncio.run(flow())


@pytest.mark.skipif(os.name == "nt", reason="POSIX process signals")
def test_graceful_signal_releases_owner(site, monkeypatch):
    ready = threading.Event()
    release = threading.Event()

    def block(_handler, _data):
        ready.set()
        release.wait(30)

    monkeypatch.setattr(smoke.SmokeRequestHandler, "_handle_openai", block)
    for number in (signal.SIGINT, signal.SIGTERM):
        ready.clear()
        release.clear()
        with subprocess.Popen([sys.executable, "-B", "-m", "tcode", "exec", "--json", "wait"],
                              cwd=site.root, env=site.env, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True) as process:
            try:
                assert ready.wait(30)
                process.send_signal(number)
                out, err = process.communicate(timeout=20)
                assert process.returncode == 128 + number, err
                assert json.loads(out)["status"] == "cancelled"
            finally:
                release.set()
                if process.poll() is None:
                    process.kill()
        assert all(row["status"] != "active" for row in json.loads(
            _cli(site, "--list-sessions", "--json", "--lock-timeout", "0")
        )["sessions"])


def test_acp_permissions_forms_and_cancellation(tmp_path):
    private = uuid.uuid4().hex

    class Backend:
        async def run(self, turn, text, handler):
            if text == "ask":
                answer = await turn.ask(handler, {"question": "Choose", "type": "single",
                                                  "known_context": private, "metadata": {"id": private},
                                                  "options": ["alpha", "beta"]})
                assert answer == "2"
            else:
                turn.event("tool.started", tool="read", tool_call_id="call")
                allowed = await turn.permit(handler, "read", {"path": "example", "apiKey": private})
                turn.event("tool.result", tool="read", tool_call_id="call",
                           status="completed" if allowed else "failed")
            return turn.finish()

    async def flow():
        output = io.StringIO()
        server = Server(_parse(["acp", "--workdir", str(tmp_path)]), output, Backend())
        server.opened.add("sid")
        server.initialized = server.forms = True
        for i, (text, reply, expected) in enumerate([
            ("ask", {"action": "accept", "content": {"answer0": "beta"}}, "end_turn"),
            ("read", {"outcome": {"outcome": "selected", "optionId": "allow-once"}}, "end_turn"),
            ("read", {"outcome": {"outcome": "selected", "optionId": "reject-once"}}, "refusal"),
            ("read", {"outcome": {"outcome": "selected", "optionId": "unexpected"}}, "refusal"),
            ("read", None, "cancelled"),
        ]):
            server.receive({"jsonrpc": "2.0", "id": i, "method": "session/prompt",
                            "params": {"sessionId": "sid", "prompt": [{"type": "text", "text": text}]}})
            await asyncio.sleep(0)
            packet = json.loads(output.getvalue().splitlines()[-1])
            assert packet["method"] == ("elicitation/create" if text == "ask" else "session/request_permission")
            assert private not in output.getvalue()
            if reply is None:
                server.receive({"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": "sid"}})
            else:
                server.receive({"jsonrpc": "2.0", "id": packet["id"], "result": reply})
            await asyncio.wait_for(server.active["sid"], 2)
            final = json.loads(output.getvalue().splitlines()[-1])
            assert final["id"] == i and final["result"]["stopReason"] == expected
            assert not server.pending and not server.active
        events = []
        waiting = Turn("s", "r", emit=events.append)
        assert await waiting.ask(None, {"question": "choose", "known_context": private,
                                        "metadata": {"value": private}, "default_answer": private}) == ""
        assert waiting.finish()["exit_code"] == 3
        assert private not in json.dumps([*events, waiting.finish()])
    asyncio.run(flow())


def test_gateway_scoped_history_and_run_replay(tmp_path, monkeypatch):
    from tcode_agent.server import agui_api
    from tcode_agent.session.manager import Session

    token = uuid.uuid4().hex
    monkeypatch.setenv("TCODE_AGUI_API_KEY", token)
    with pytest.raises(CLIError):
        Gateway(_parse(["acp", "--gateway", "http://example.org", "--workspace-id", "ws"]))

    def respond(request):
        assert request.headers["authorization"] == "Bearer " + token
        if request.url.path.endswith("/threads"):
            assert request.url.params["workspaceId"] == "ws" and request.url.params["check"] == "true"
            return httpx.Response(200, json={"workspaceId": "ws", "runtimeId": "tcode-native"})
        if request.url.path.endswith("/resolve"):
            assert request.url.path.endswith("/interactions/permission-1/resolve")
            assert json.loads(request.content) == {"resolution": {"decision": "deny"}}
            requests.append("denied")
            return httpx.Response(200, json={"status": "resolved"})
        if request.url.path.endswith("/cancel"):
            assert request.url.path.endswith("/runs/abort/cancel")
            assert json.loads(request.content) == {"threadId": "sid"}
            requests.append("cancel")
            return httpx.Response(200, json={"cancelled": True})
        assert request.url.path.endswith("/agents/default/run")
        body = json.loads(request.content)
        assert body["requireExistingThread"] is True and body["nativeThreadOnly"] is True
        rid = body["runId"]
        if rid == "rid":
            events = [
                {"type": "MESSAGES_SNAPSHOT", "messages": [
                    {"id": "first", "content": "the right reply", "role": "assistant"},
                    {"id": "another", "content": "unrelated later reply", "role": "assistant"},
                ]},
                {"type": "RUN_FINISHED", "threadId": "sid", "runId": rid, "result": {
                    "nativeTurn": {"messageId": "first", "permissionDenied": True},
                }},
            ]
        else:
            events = [
                {"type": "RUN_STARTED", "threadId": "sid", "runId": rid},
                {"type": "CUSTOM", "name": "tcode.interaction.requested", "value": {
                    "kind": "permission", "session_id": "sid", "run_id": rid,
                    "interaction_id": "permission-1", "payload": {"tool_name": "read"},
                }},
                {"type": "RUN_FINISHED", "threadId": "sid", "runId": rid, "result": {"status": "cancelled"}},
            ]
        return httpx.Response(200, text="".join(f"data: {json.dumps(e)}\n\n" for e in events),
                              headers={"content-type": "text/event-stream"})

    requests = []

    async def flow():
        args = _parse(["acp", "--gateway", "https://example.org", "--workspace-id", "ws"])
        client = httpx.AsyncClient
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
        async with Gateway(args) as gateway:
            await gateway.check()
            result = await gateway.run(Turn("sid", "rid"), "hello", None)
            assert result["replayed"] and result["content"] == "the right reply"
            assert result["status"] == "permission_denied" and result["exit_code"] == 4
            with pytest.raises(CLIError, match="交互不属于"):
                await gateway.resolve(Turn("sid", "rid"), None, {
                    "kind": "permission", "interaction_id": "permission-1", "run_id": "rid", "session_id": "other",
                })
            assert requests == []
            result = await gateway.run(Turn("sid", "cancelled"), "hello", None)
            assert requests == ["denied"] and result["status"] == "cancelled"
            waiting = asyncio.Event()

            async def permission(*_):
                waiting.set()
                await asyncio.Future()

            task = asyncio.create_task(gateway.run(Turn("sid", "abort"), "hello",
                                                   SimpleNamespace(permission=permission)))
            await asyncio.wait_for(waiting.wait(), 2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert requests == ["denied", "cancel"]

    asyncio.run(flow())
    session = Session(id="sid", workdir=str(tmp_path),
                      metadata={"transport": "ag-ui", "harness": {"runtime_id": "tcode-native"}})
    session.messages = [
        Message(id="u", role="user", content="visible"),
        Message(id="s", role="system", content="private context"),
        Message(id="a", role="assistant", content="private note", metadata={"internal": True}),
        Message(id="t", role="tool", content="private result",
                tool_calls=[ToolCall("read", "id", {"path": "private argument"}, state=ToolState.COMPLETED)]),
    ]
    assert agui_api._native_thread(session, tmp_path)
    assert not agui_api._native_thread(session, tmp_path.parent)
    messages = json.dumps(transcript(session))
    assert "visible" in messages and "private" not in messages
    principal = SimpleNamespace(workspace_ids={"ws"}, allowed_runtime_ids={"tcode-native"})
    run = {"workspace_id": "other", "runtime_id": "tcode-native"}
    store = SimpleNamespace(get=lambda *_: run)
    monkeypatch.setattr(agui_api, "run_coordinator", SimpleNamespace(store=store))
    assert not agui_api._can_access_run(principal, "owner", "sid", "rid")
    run.update(workspace_id="ws", runtime_id="different")
    assert not agui_api._can_access_run(principal, "owner", "sid", "rid")
    run.update(runtime_id="tcode-native")
    assert agui_api._can_access_run(principal, "owner", "sid", "rid")
