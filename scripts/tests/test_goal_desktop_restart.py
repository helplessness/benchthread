"""Opt in via TCODE_RUN_DESKTOP_RESTART_E2E=1; requires the built desktop frontend."""
import asyncio
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import pytest
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

from test_managed_job_protocol import echo_server
from tcode_agent.server.desktop_models import provider


@pytest.fixture
def short_desktop_profile():
    # macOS caps Unix socket paths at 104 bytes; pytest's nested temp root
    # exceeds that for the desktop's existing computer broker.
    with TemporaryDirectory(prefix="tc-restart-", dir="/tmp" if sys.platform == "darwin" else None) as root:
        yield Path(root)


@pytest.mark.skipif(os.environ.get("TCODE_RUN_DESKTOP_RESTART_E2E") != "1",
                    reason="opt-in real Electron restart")
@pytest.mark.parametrize("scenario", ["restart", "settings"])
def test_goal_survives_real_desktop_restart(tmp_path, short_desktop_profile, monkeypatch, scenario):
    repo = Path(__file__).resolve().parents[2]
    electron = repo / "desktop/node_modules/.bin/electron"
    assert electron.is_file() and (repo / "web/dist/desktop.html").is_file(), "Build web and install desktop dependencies"
    # Backend and browser state persist across the two launches; neither comes
    # from the normal desktop account. The remote gateway owns a different root.
    profile = short_desktop_profile
    config = profile / "runtime/config"
    config.mkdir(parents=True)
    home = profile / "home"
    home.mkdir()
    (profile / "test-instance.json").write_text('{"isolated":true}')
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    objective = "重启回归：申请人工审核并运行一次 echo_text，回传后核对测试回执。"
    echo = "isolated-restart-echo"
    marker = "REMOTE-RECEIPT-ONCE"
    guidance = "恢复后检查原有回执，不申请新计算。"
    ordinary = "普通聊天隔离回归：只回复确认。"
    resumed_reply = "回显回执已读，等待确认。"
    ordinary_reply = "普通聊天已恢复。"
    observations = {"submitted": 0, "resumed": 0}
    probe_models = []
    model_errors = []
    requested = False
    activated = False

    async def model(request):
        nonlocal requested, activated
        body = await request.json()
        messages = body.get("messages", [])
        if messages == [{"role": "user", "content": "Reply OK"}]:
            probe_models.append(body['model'])
        prompt = json.dumps(messages, ensure_ascii=False)
        latest = next((str(m.get("content") or "") for m in reversed(messages) if m.get("role") == "user"), "")
        definitions = [item.get("function", {}).get("name", "") for item in body.get("tools", [])]
        answer = "等待既有任务，不再次提交。"
        call = None
        if ordinary in latest:
            answer = ordinary_reply
        elif marker in prompt and objective in prompt and guidance in prompt:
            observations["resumed"] += 1
            answer = resumed_reply
        elif objective in latest and definitions and not requested:
            tool = "mcp_job-protocol-mcp_submit_job"
            if tool not in definitions and "capability_catalog" in definitions and not activated:
                activated = True
                call = {"id": "call_discover", "type": "function", "function": {"name": "capability_catalog",
                        "arguments": json.dumps({"action": "activate", "tool_ids": [tool]})}}
            elif tool not in definitions:
                model_errors.append(f"submit_job not offered: {definitions}")
                return JSONResponse({"error": {"message": model_errors[-1]}}, status_code=400)
            else:
                requested = True
                call = {"id": "call_echo", "type": "function", "function": {"name": tool, "arguments": json.dumps(
                    {"input_config": {"target_server": "simple-demo-mcp", "target_tool": "echo_text", "text": echo}})}}
        finish = "tool_calls" if call else "stop"
        base = {"id": "chatcmpl-fixture", "created": 1, "model": "fixture"}
        if body.get("stream"):
            delta = {"role": "assistant", **({"tool_calls": [{"index": 0, **call}]} if call else {"content": answer})}
            async def frames():
                for value, reason in ((delta, None), ({}, finish)):
                    data = {**base, "object": "chat.completion.chunk", "choices": [
                        {"index": 0, "delta": value, "finish_reason": reason}]}
                    yield f"data: {json.dumps(data)}\n\n"
                yield "data: [DONE]\n\n"
            return StreamingResponse(frames(), media_type="text/event-stream")
        return JSONResponse({**base, "object": "chat.completion", "choices": [{
            "index": 0, "finish_reason": finish, "message": {"role": "assistant",
                **({"content": None, "tool_calls": [call]} if call else {"content": answer})}
        }], "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20}})

    async def probe(_):
        return JSONResponse(observations)

    async def check():
        release = asyncio.Event()
        remote_task = None
        result = None
        ids = {"job_id": "echo-job-original", "process_id": "echo-process-original"}

        def external_gateway(server, echo_text):
            # The server implements only the external Job Protocol shape used
            # by this desktop fixture. The remote task lives outside Electron.
            @server.tool
            def describe_target_tool(input: dict) -> dict:
                args = input.get("arguments", {})
                valid = (input.get("target_server"), input.get("target_tool")) == ("simple-demo-mcp", "echo_text")
                return {"ok": valid, "validation": {"valid": valid and args == {"text": echo}}}

            async def complete(text):
                nonlocal result
                await release.wait()
                result = {**await echo_text(text), "receipt": marker}

            @server.tool
            async def submit_job(input: dict) -> dict:
                nonlocal remote_task
                assert input["target_server"] == "simple-demo-mcp" and input["target_tool"] == "echo_text"
                assert input["arguments"] == {"text": echo}
                observations["submitted"] += 1
                assert remote_task is None, "duplicate execution"
                remote_task = asyncio.create_task(complete(input["arguments"]["text"]))
                return ids

            @server.tool
            def get_job_status(input: dict) -> dict:
                assert all(input[key] == value for key, value in ids.items())
                return {**ids, "status": "completed" if result is not None else "running"}

            @server.tool
            def collect_job_result(input: dict) -> dict:
                assert input["job_id"] == ids["job_id"] and result is not None
                return {**ids, "status": "completed", "validated": True, "result_type": "generic",
                        "target_result": {"structuredContent": result}}

        routes = [Route("/v1/chat/completions", model, methods=["POST"]), Route("/fixture-probe", probe)]
        async with echo_server(routes=routes, configure=external_gateway) as (endpoint, calls, _):
            base = endpoint.removesuffix("/mcp")
            service = dict(id="restart", name="Restart fixture", kind="chat", protocol="openai_compatible",
                           base_url=base + "/v1", models=["fixture", "fixture-secondary"])
            (config / "tcode.json").write_text(json.dumps({
                "model": "desktop-restart/fixture", "provider": {"desktop-restart": provider(service)},
                "desktop_model_services": {"restart": service}, "embeddings": {"enabled": False},
            }))
            (config / "mcp_agent_config.json").write_text(json.dumps({"agents": {"build": {
                "allowed_tools": ["job-protocol-mcp"], "allowed_routed_servers": ["simple-demo-mcp"],
            }}}))
            (profile / "fixture.json").write_text(json.dumps(dict(
                environment={**{key: os.environ[key] for key in ("PATH", "LANG", "TMPDIR") if key in os.environ},
                    "HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"), "XDG_CACHE_HOME": str(home / ".cache"),
                    "TCODE_DESKTOP_TEST_INSTANCE": "1", "TCODE_CONFIG_ROOT": str(config),
                    "TCODE_DESKTOP_DEV_LOCAL_SERVICES": "1", "TCODE_OUTCOME_GUARD": "0",
                    "TCODE_DESKTOP_MODEL_RESTART_KEY": "fixture-only", "TCODE_BRIDGE_POLL_SECONDS": "1",
                    "TCODE_BRIDGE_LEASE_SECONDS": "15", "TCODE_ASYNC_WATCHER_INTERVAL_SECONDS": "1",
                    "PYTHONDONTWRITEBYTECODE": "1", "NO_PROXY": "127.0.0.1,localhost"},
                probe=base + "/fixture-probe", objective=objective, input=echo, guidance=guidance, ordinary=ordinary,
                resumedReply=resumed_reply, ordinaryReply=ordinary_reply)))
            env = {key: os.environ[key] for key in ("PATH", "HOME", "TMPDIR", "LANG", "USER", "LOGNAME") if key in os.environ}
            env.update(TCODE_DESKTOP_PYTHON=sys.executable, HOME=str(home))
            async def desktop(phase):
                process = await asyncio.create_subprocess_exec(str(electron),
                    str(repo / "desktop/scripts/goal-restart-e2e.cjs"), phase, str(profile),
                    env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
                try:
                    output, _ = await asyncio.wait_for(process.communicate(), timeout=125)
                finally:
                    if process.returncode is None:
                        process.terminate()
                        try:
                            await asyncio.wait_for(process.wait(), timeout=12)
                        except TimeoutError:
                            process.kill()
                            await process.wait()
                log = profile / "logs/backend.log"
                if process.returncode:
                    backend_log = log.read_text() if log.exists() else ""
                    (tmp_path / f"{phase}-desktop-backend.log").write_text(backend_log)
                    raise AssertionError(output.decode() + "\nmodel errors: " + repr(model_errors)
                                         + "\nDesktop backend log: " + str(tmp_path / f"{phase}-desktop-backend.log"))
                assert "PASS:" in output.decode(), output.decode()
                print(output.decode(), end="")

            target = {"simple-demo-mcp": {"url": endpoint, "invocation_mode": "async"}}
            (config / "mcp_exec_only.json").write_text(json.dumps(target))
            (config / "desktop-mcp.json").write_text(json.dumps({
                "job-protocol-mcp": {"url": endpoint},
                **target,
            }))
            original_model_config = (config / 'tcode.json').read_bytes()
            try:
                if scenario == "settings":
                    await desktop("settings")
                    assert probe_models == ['fixture-secondary']
                    assert observations == {"submitted": 0, "resumed": 0} and not calls
                    assert (config / 'tcode.json').read_bytes() == original_model_config
                    return
                await desktop("before")
                assert not probe_models
                assert (config / 'tcode.json').read_bytes() == original_model_config
                assert observations == {"submitted": 1, "resumed": 0} and calls == {} and remote_task
                release.set()
                await asyncio.wait_for(remote_task, timeout=5)
                await desktop("after")
                assert calls == {echo: 1} and observations["submitted"] == 1
            finally:
                release.set()
                if remote_task:
                    await asyncio.gather(remote_task, return_exceptions=True)

    asyncio.run(check())
