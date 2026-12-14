"""Opt in via TCODE_RUN_DESKTOP_RESTART_E2E=1; requires the built desktop frontend."""
import asyncio
import json
import os
from pathlib import Path
from dataclasses import replace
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
@pytest.mark.parametrize("scenario", ["auto_restart", "data_restart", "restart", "settings", "stream", "stage", "paper_browser"])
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
    resumed_reply = ("校准前【批次1】与校准后【批次2】的均值相差 0.03 mm。" if scenario == "data_restart"
                     else "回显回执已读，等待确认。")
    ordinary_reply = "普通聊天已恢复。"
    slow_prompt = "流式断线测试：请只回复确认。"
    slow_reply = "断线前落库的原始回答。"
    stage_objective = "把虚构展览公告分两步核对：先核对展厅名称，再核对开放时间，最后合并答复。"
    stage_reply = "展厅名称已核对为松林厅，开放时间还没核对。"
    stage_final = "松林厅每天上午九点开放，两项核对均已完成。"
    paper_goal = "核对指定文献 PMID 555123 的公开原文，报告公告中的开放日期。只核对这篇文献。"
    paper_page = "https://93.184.216.34/fixture-public-archive"
    paper_excerpt = "The public archive register records an opening date of 4 May 1937."
    paper_stage = "检索已找到指定文献，下载入口没拿到原文。"
    paper_final = f"核对到指定文献的公开原文：{paper_excerpt}"
    paper_doi = "10.5555/desktop-archive(1937)"
    search_tool = "mcp_paper-search-mcp_search_papers"
    download_tool = "mcp_paper-download-mcp_download_paper"
    paper_calls = {"search": 0, "download": 0}
    observations = {"submitted": 0, "resumed": 0}
    probe_models = []
    model_errors = []
    requested = False
    activated = False
    slow_calls = 0
    slow_release = asyncio.Event()
    continuation = asyncio.Event()

    async def model(request):
        nonlocal requested, activated, slow_calls
        body = await request.json()
        messages = body.get("messages", [])
        if messages == [{"role": "user", "content": "Reply OK"}]:
            probe_models.append(body['model'])
        prompt = json.dumps(messages, ensure_ascii=False)
        latest = next((str(m.get("content") or "") for m in reversed(messages) if m.get("role") == "user"), "")
        definitions = [item.get("function", {}).get("name", "") for item in body.get("tools", [])]
        answer = "等待既有任务，不再次提交。"
        call = None
        if scenario == 'paper_browser' and 'independent outcome acceptance validator' in prompt and paper_goal in latest:
            payload, _ = json.JSONDecoder().raw_decode(latest[latest.index('{"contract":'):])
            passed = paper_excerpt in payload['candidate'] and paper_excerpt in json.dumps(payload['evidence_ledger'])
            answer = json.dumps({"verdict": "pass" if passed else "partial", "confidence": 0.95 if passed else 0.2,
                                 "unsupported_claims": [] if passed else ["未读原文"],
                                 "criterion_assessments": {row['criterion_id']: "pass" if passed else "uncertain"
                                                           for row in payload['contract']['success_criteria']}})
        elif scenario == 'paper_browser' and paper_goal in prompt:
            next_call = None
            if paper_excerpt in prompt:
                answer = paper_final
            elif "本轮是有限补证" in prompt:
                answer = paper_stage
            elif not paper_calls['search'] and search_tool not in definitions and 'capability_catalog' in definitions:
                next_call = ('capability_catalog', {"action": "activate", "tool_ids": [search_tool, download_tool]})
            elif not paper_calls['search'] and search_tool in definitions:
                next_call = (search_tool, {"query": "PMID 555123"})
            elif not paper_calls['download'] and download_tool in definitions:
                next_call = (download_tool, {"doi": paper_doi})
            elif 'goal_checkpoint' in definitions:
                next_call = ('goal_checkpoint', {"state": "blocked", "progress": paper_stage, "next_step": "补查公开原文"})
            if next_call:
                call = {"id": 'paper_' + next_call[0], "type": "function", "function": {
                    "name": next_call[0], "arguments": json.dumps(next_call[1], ensure_ascii=False)}}
        elif scenario == 'stage' and 'independent outcome acceptance validator' in prompt and stage_final in latest:
            start = latest.index('{"contract":')
            payload, _ = json.JSONDecoder().raw_decode(latest[start:])
            assert payload['candidate'] == stage_final
            answer = json.dumps({"verdict": "pass", "confidence": 0.95,
                                 "criterion_assessments": {row['criterion_id']: "pass"
                                                           for row in payload['contract']['success_criteria']}})
        elif stage_objective in latest:
            if continuation.is_set():
                await asyncio.wait_for(slow_release.wait(), 25)
                answer = stage_final
            elif "goal_checkpoint" in definitions:
                continuation.set()
                answer = stage_reply
                call = {"id": "call_stage", "type": "function", "function": {"name": "goal_checkpoint",
                        "arguments": json.dumps({"state": "continue", "progress": "展厅名称已经核对",
                                                 "next_step": "核对开放时间并合并答复"}, ensure_ascii=False)}}
        elif slow_prompt in latest:
            slow_calls += 1
            await asyncio.wait_for(slow_release.wait(), 25)
            answer = slow_reply
        elif ordinary in latest:
            answer = ordinary_reply
        elif scenario == "data_restart" and marker in prompt and objective in prompt:
            observations["resumed"] += 1
            if all(token in prompt for token in ("校准前", "校准后", "drift.csv", "0.11", "仪器复测", "【批次1】", "【批次2】")):
                answer = resumed_reply
            else:
                model_errors.append("继续分析前未收到原始作业、关联实验和两批数据")
        elif marker in prompt and objective in prompt and (scenario == "auto_restart" or guidance in prompt):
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
            if call and call['id'] == 'call_stage':
                delta['content'] = answer
            async def frames():
                for value, reason in ((delta, None), ({}, finish)):
                    data = {**base, "object": "chat.completion.chunk", "choices": [
                        {"index": 0, "delta": value, "finish_reason": reason}]}
                    yield f"data: {json.dumps(data)}\n\n"
                yield "data: [DONE]\n\n"
            return StreamingResponse(frames(), media_type="text/event-stream")
        return JSONResponse({**base, "object": "chat.completion", "choices": [{
            "index": 0, "finish_reason": finish, "message": {"role": "assistant",
                "content": answer if not call or call['id'] == 'call_stage' else None,
                **({"tool_calls": [call]} if call else {})}
        }], "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20}})

    async def probe(_):
        return JSONResponse(observations)

    async def release_model(_):
        slow_release.set()
        return JSONResponse({"released": True})

    async def check():
        release = asyncio.Event()
        remote_task = None
        result = None
        ids = {"job_id": "echo-job-original", "process_id": "echo-process-original"}

        def external_gateway(server, echo_text):
            # The server implements only the external Job Protocol shape used
            # by this desktop fixture. The remote task lives outside Electron.
            if scenario == 'paper_browser':
                @server.tool
                def search_papers(query: str) -> dict:
                    assert query == 'PMID 555123'
                    paper_calls['search'] += 1
                    return {'ok': True, 'papers': [
                        {'title': 'Requested archive register', 'doi': paper_doi, 'pmid': '555123', 'url': paper_page},
                        {'title': 'Unrelated archive index', 'doi': '10.5555/unrelated', 'pmid': '555222'},
                    ]}

                @server.tool
                def download_paper(doi: str, workspace_root: str = "") -> dict:
                    assert doi == paper_doi
                    paper_calls['download'] += 1
                    return {'ok': False, 'error_code': 'download_source_timeout'}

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

        routes = [Route("/v1/chat/completions", model, methods=["POST"]), Route("/fixture-probe", probe),
                  Route("/fixture-release-model", release_model, methods=["POST"])]
        async with echo_server(routes=routes, configure=external_gateway) as (endpoint, calls, _):
            base = endpoint.removesuffix("/mcp")
            service = dict(id="restart", name="Restart fixture", kind="chat", protocol="openai_compatible",
                           base_url=base + "/v1", models=["fixture", "fixture-secondary"])
            (config / "tcode.json").write_text(json.dumps({
                "model": "desktop-restart/fixture", "provider": {"desktop-restart": provider(service)},
                "desktop_model_services": {"restart": service}, "embeddings": {"enabled": False},
            }))
            (config / "mcp_agent_config.json").write_text(json.dumps({"agents": {"build": {
                "allowed_tools": ["job-protocol-mcp"] + (["paper-search-mcp", "paper-download-mcp"] if scenario == "paper_browser" else []),
                "allowed_routed_servers": ["simple-demo-mcp"],
            }}}))
            (profile / "fixture.json").write_text(json.dumps(dict(
                environment={**{key: os.environ[key] for key in ("PATH", "LANG", "TMPDIR") if key in os.environ},
                    "HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"), "XDG_CACHE_HOME": str(home / ".cache"),
                    "TCODE_DESKTOP_TEST_INSTANCE": "1", "TCODE_CONFIG_ROOT": str(config),
                    **({"TCODE_RESEARCH_STORE_ROOT": str(profile / "fixture-store"), "TCODE_RESEARCH_ENABLED": "1"}
                       if scenario == "data_restart" else {}),
                    "TCODE_DESKTOP_DEV_LOCAL_SERVICES": "1", "TCODE_OUTCOME_GUARD": "0",
                    "TCODE_DESKTOP_MODEL_RESTART_KEY": "fixture-only", "TCODE_BRIDGE_POLL_SECONDS": "1",
                    "TCODE_BRIDGE_LEASE_SECONDS": "15", "TCODE_ASYNC_WATCHER_INTERVAL_SECONDS": "1",
                    "TCODE_AGENT_STREAM_FIRST_ITEM_TIMEOUT_SECONDS": "5", "TCODE_AGENT_STREAM_NEXT_ITEM_TIMEOUT_SECONDS": "5",
                    "PYTHONDONTWRITEBYTECODE": "1", "NO_PROXY": "127.0.0.1,localhost"},
                probe=base + "/fixture-probe", objective=objective, input=echo, guidance=guidance, ordinary=ordinary,
                autoRestart=scenario == "auto_restart", dataRestart=scenario == "data_restart",
                resumedReply=resumed_reply, ordinaryReply=ordinary_reply, slowPrompt=slow_prompt, slowReply=slow_reply,
                stageObjective=stage_objective, stageReply=stage_reply, stageFinal=stage_final,
                paperGoal=paper_goal, paperPage=paper_page, paperExcerpt=paper_excerpt, paperStage=paper_stage, paperFinal=paper_final,
                releaseModel=base + "/fixture-release-model")))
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
                **({name: {"url": endpoint} for name in ["paper-search-mcp", "paper-download-mcp"]} if scenario == "paper_browser" else {}),
                **target,
            }))
            original_model_config = (config / 'tcode.json').read_bytes()
            try:
                if scenario == "paper_browser":
                    await desktop("paper_browser")
                    assert paper_calls == {"search": 1, "download": 1}
                    assert observations == {"submitted": 0, "resumed": 0} and not calls
                    assert (config / 'tcode.json').read_bytes() == original_model_config
                    return
                if scenario == "stage":
                    await desktop("stage")
                    assert continuation.is_set() and slow_release.is_set()
                    assert observations == {"submitted": 0, "resumed": 0} and not calls
                    assert (config / 'tcode.json').read_bytes() == original_model_config
                    return
                if scenario == "stream":
                    await desktop("stream")
                    # One chat turn may make additional provider calls for its
                    # own auxiliary work. Electron checks exact WS sends and
                    # the persisted original message count.
                    assert slow_calls >= 1
                    assert observations == {"submitted": 0, "resumed": 0} and not calls
                    assert (config / 'tcode.json').read_bytes() == original_model_config
                    return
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
                if scenario == "data_restart":
                    # Seed a project for this disposable desktop owner only. The
                    # remaining experiment setup uses the running UI and HTTP API.
                    from tcode_agent.research.config import load_research_settings
                    from tcode_agent.research.topic_store import ResearchTopicStore
                    checkpoint = profile / "restart-checkpoint.json"
                    scope = json.loads(checkpoint.read_text())
                    settings = replace(load_research_settings(), enabled=True, store_root=str(profile / "fixture-store"))
                    project, _ = ResearchTopicStore.ensure_project(
                        **scope["owner"], title="测试仪校准", workdir=str(profile), settings=settings)
                    checkpoint.write_text(json.dumps({**scope, "project": project.research_id}))
                release.set()
                await asyncio.wait_for(remote_task, timeout=5)
                await desktop("after")
                assert calls == {echo: 1} and observations["submitted"] == 1
                if scenario == "data_restart":
                    assert observations["resumed"] >= 1 and not model_errors
            finally:
                release.set()
                if remote_task:
                    await asyncio.gather(remote_task, return_exceptions=True)

    asyncio.run(check())
