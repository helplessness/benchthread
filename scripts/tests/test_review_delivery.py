import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from tcode_agent.mcp import _review as review
from tcode_agent.tools.base import ToolContext


@pytest.mark.parametrize("server,name,bound,expect_root", [
    ("paper-download-mcp", "download_paper", True, False),
    ("paper-download-mcp", "batch_download_papers", True, False),
    ("paper-download-mcp", "download_paper", False, True),
    ("paper-download-mcp", "batch_download_papers", False, True),
    ("paper-download-mcp", "resolve_paper_pdf", True, False),
    ("boltz-mcp", "fixture", True, True),
    ("example", "fixture", False, False),
])
def test_mcp_workspace_hint_keeps_legacy_routes_but_not_personal_paper_files(
    monkeypatch, tmp_path, server, name, bound, expect_root,
):
    from tcode_agent.mcp import agent_integration as integration
    from tcode_agent.mcp.manager_auto import MCPManager

    tool = integration.MCPTool(server, name, "fixture", {"type": "object"})
    entry = {"personal_artifact_id": "fixture-files"} if bound else {}
    monkeypatch.setitem(MCPManager._server_configs, server, entry)
    monkeypatch.setattr(MCPManager, "is_initialized", lambda: True)
    remote = AsyncMock(return_value={"content": [{"type": "text", "text": "fixture"}]})
    monkeypatch.setattr(MCPManager, "call_tool", remote)
    monkeypatch.setattr(integration, "_check_human_review_required",
                        AsyncMock(return_value={"requires_review": False, "reason": "no_review_required"}))
    monkeypatch.setattr(integration, "_enforce_direct_whitelist", lambda: False)
    monkeypatch.setattr(integration, "_mcp_sandbox_boundary_error", lambda *_: None)
    monkeypatch.setattr(tool, "_should_route_to_symphony", lambda *_: False)
    monkeypatch.setattr(tool, "_emit_mcp_hook", AsyncMock())
    root = str(tmp_path.resolve())
    ctx = ToolContext("session", "test", "build", None, extra={"workdir": root})
    payload = {"papers": [{"doi": "10.0000/fixture"}]} if name == "batch_download_papers" else {"doi": "10.0000/fixture"}
    result = asyncio.run(tool.execute(payload, ctx))
    assert not result.error, result.error
    expected = {**payload, "workspace_root": root} if expect_root else payload
    assert remote.await_args.args == (server, name, expected)

    if bound and server == "paper-download-mcp" and name != "resolve_paper_pdf":
        # Even a root that matches the current workspace must stay in TCode.
        result = asyncio.run(tool.execute({**payload, "workspace_root": root}, ctx))
        assert not result.error, result.error
        assert remote.await_args.args == (server, name, payload)
        remote.reset_mock()
        result = asyncio.run(tool.execute({**payload, "output_dir": "papers"}, ctx))
        assert result.error
        remote.assert_not_awaited()


@pytest.mark.parametrize("checks,calls,reason", [
    (["check_unavailable"], 0, "submission_not_sent"),
    (["human_review_disabled", "human_review_disabled"], 1, None),
    (["no_review_required", "check_unavailable"], 1, "executed_review_unavailable"),
])
@pytest.mark.parametrize("server,name", [
    ("example", "echo"), ("example", "terminate_job"), ("job-protocol-mcp", "submit_job"),
])
def test_direct_mcp_review_does_not_treat_outage_as_approval(monkeypatch, checks, calls, reason, server, name):
    from tcode_agent.mcp import agent_integration as integration
    from tcode_agent.mcp.manager_auto import MCPManager

    tool = integration.MCPTool(server, name, "fixture", {"type": "object", "properties": {}})
    check = AsyncMock(side_effect=[{"requires_review": False, "reason": value} for value in checks])
    remote = AsyncMock(return_value={"content": [{"type": "text", "text": "fixture output"}]})
    monkeypatch.setattr(integration, "_check_human_review_required", check)
    monkeypatch.setattr(integration, "_enforce_direct_whitelist", lambda: False)
    monkeypatch.setattr(integration, "_mcp_sandbox_boundary_error", lambda *_: None)
    monkeypatch.setattr(tool, "_should_route_to_symphony", lambda *_: False)
    monkeypatch.setattr(tool, "_emit_mcp_hook", AsyncMock())
    # The normal submit proxy has its own review guard. Exercise the
    # compatibility path here when the proxy does not handle the call.
    monkeypatch.setattr(tool, "_proxy_submit_job", AsyncMock(return_value=None))
    monkeypatch.setattr(MCPManager, "is_initialized", lambda: True)
    monkeypatch.setattr(MCPManager, "call_tool", remote)
    ctx = ToolContext("session", "test", "build", None, extra={})
    result = asyncio.run(tool.execute({}, ctx))
    assert remote.await_count == calls
    if reason:
        assert result.error and not result.output
        assert reason in result.metadata.values()
    else:
        assert not result.error and "fixture output" in result.output


@pytest.mark.parametrize("name", ["get_job_status", "collect_job_result", "terminate_job"])
@pytest.mark.parametrize("authorized", [True, False])
def test_existing_job_operations_reach_broker_during_review_outage(monkeypatch, name, authorized):
    from tcode_agent.mcp import agent_integration as integration
    from tcode_agent.mcp.manager_auto import MCPManager

    tool = integration.MCPTool("job-protocol-mcp", name, "fixture", {"type": "object"})
    check = AsyncMock(return_value={"requires_review": False, "reason": "check_unavailable"})
    broker = AsyncMock(return_value={"isError": not authorized,
        "content": [{"type": "text", "text": "fixture response" if authorized else "凭据不匹配"}]})
    monkeypatch.setattr(integration, "_check_human_review_required", check)
    monkeypatch.setattr(integration, "_enforce_direct_whitelist", lambda: False)
    monkeypatch.setattr(integration, "_mcp_sandbox_boundary_error", lambda *_: None)
    monkeypatch.setattr(tool, "_should_route_to_symphony", lambda *_: False)
    monkeypatch.setattr(tool, "_emit_mcp_hook", AsyncMock())
    monkeypatch.setattr(MCPManager, "is_initialized", lambda: True)
    monkeypatch.setattr(MCPManager, "call_tool", broker)
    ctx = ToolContext("session", "test", "build", None, extra={})
    original_ref = {"job_id": "example-receipt", "job_token": "fixture-token"}
    result = asyncio.run(tool.execute({"input": original_ref}, ctx))
    broker.assert_awaited_once()
    assert broker.await_args.args[:2] == ("job-protocol-mcp", name)
    assert broker.await_args.args[2]["input"] == original_ref
    assert bool(result.error) == (not authorized)
    if authorized:
        assert "fixture response" in result.output and check.await_count == 2


@pytest.mark.parametrize("configured,content,expected", [
    (False, None, "human_review_not_configured"),
    (True, None, "check_unavailable"),
    (True, '{"enabled":"false"}', "check_unavailable"),
    (True, '{"enabled":false}', "human_review_disabled"),
])
def test_review_config_distinguishes_unconfigured_disabled_and_fault(tmp_path, monkeypatch, configured, content, expected):
    from tcode_agent.mcp._utils import _check_human_review_required
    path = tmp_path / "human_review.json"
    monkeypatch.setenv("TCODE_CONFIG_ROOT", str(tmp_path))
    monkeypatch.setenv("TCODE_HUMAN_REVIEW_API_BASE", "")
    monkeypatch.delenv("HUMAN_REVIEW_ENABLED", raising=False)
    monkeypatch.delenv("HUMAN_REVIEW_CONFIG_PATH", raising=False)
    if configured:
        monkeypatch.setenv("HUMAN_REVIEW_CONFIG_PATH", str(path))
    if content:
        path.write_text(content)
    assert asyncio.run(_check_human_review_required("example", "echo", {}))["reason"] == expected


@pytest.mark.parametrize("reply", [None, {"requires_review": "false"}, {"requires_review": False}])
def test_external_review_only_accepts_a_valid_decision(tmp_path, monkeypatch, reply):
    from tcode_agent.mcp import _utils

    monkeypatch.setenv("TCODE_HUMAN_REVIEW_API_BASE", "http://review.example.invalid")
    monkeypatch.setenv("TCODE_CONFIG_ROOT", str(tmp_path))
    monkeypatch.setenv("HUMAN_REVIEW_ENABLED", "true")
    (tmp_path / "human_review.json").write_text('{"enabled":false}')
    client, response = MagicMock(), MagicMock()
    client.__aenter__.return_value = SimpleNamespace(post=MagicMock(return_value=response))
    if reply is None:
        response.__aenter__.side_effect = TimeoutError()
    else:
        response.__aenter__.return_value = SimpleNamespace(status=200, json=AsyncMock(return_value=reply))
    monkeypatch.setattr(_utils.aiohttp, "ClientSession", lambda: client)
    result = asyncio.run(_utils._check_human_review_required("example", "echo", {}))
    assert result == (reply if reply == {"requires_review": False} else
                      {"requires_review": False, "reason": "check_unavailable"})


@pytest.fixture
def submit(monkeypatch,tmp_path):
    monkeypatch.setenv('TCODE_WORKDIR',str(tmp_path))
    monkeypatch.delenv('TCODE_DESKTOP_MANAGED',raising=False)
    ctx = ToolContext('session','test','build',None,extra={'workdir':str(tmp_path)})
    monkeypatch.setattr('tcode_agent.runtime.async_resume.capture_task_context',AsyncMock(return_value={}))
    monkeypatch.setattr(review,'_build_review_session_data',AsyncMock(return_value={'session_id':'session','workdir':str(tmp_path)}))
    calls = []
    def send(*args,json,**kw):
        calls.append(json)
        response=MagicMock()
        if isinstance(client.answer,Exception):
            response.__aenter__.side_effect=client.answer
        else:
            response.__aenter__.return_value=SimpleNamespace(status=client.answer,json=AsyncMock(return_value={
                'id':json['issue_id'],'identifier':json['issue_identifier'],'status':'pending_review'}))
        return response
    client = MagicMock()
    client.__aenter__.return_value=SimpleNamespace(post=send)
    monkeypatch.setattr(review.aiohttp,'ClientSession',lambda:client)
    def run(answer):
        client.answer=answer
        return asyncio.run(review.enqueue_human_review_issue(server_name='demo',tool_name='echo_file',
                            args={},context=ctx,review_check={}))
    return run,calls


@pytest.mark.parametrize('answer',[401,403,409,422,503,TimeoutError(),aiohttp.ServerDisconnectedError()])
def test_rejected_or_unknown_does_not_create_local_review(submit, monkeypatch, answer):
    write=MagicMock()
    monkeypatch.setattr(review,'_store_review_mirror',write)
    with pytest.raises(RuntimeError):
        submit[0](answer)
    write.assert_not_called()


def test_external_review_and_tracker_are_not_the_web_listener(submit, monkeypatch):
    monkeypatch.setenv("TCODE_WEB_SELF_BASE","http://127.0.0.1:8080")
    monkeypatch.setenv("TCODE_HUMAN_REVIEW_API_BASE","http://127.0.0.1:9987")
    monkeypatch.setenv("TCODE_TRACKER_API_BASE","http://127.0.0.1:9987")
    with pytest.raises(RuntimeError, match="401"):
        submit[0](401)
    assert len(submit[1]) == 1


@pytest.mark.parametrize(("configured", "enabled", "hosts", "expected"), [
    ("http://127.0.0.1:9987", "true", ["--host=::"], "http://127.0.0.1:9987"),
    ("https://localhost:9987/review", "false", [], "https://localhost:9987/review"),
    ("", "true", [], "http://127.0.0.1:4321"),
    ("", "true", ["--host","::1"], "http://[::1]:4321"),
    ("", "true", ["--host=::"], "http://[::1]:4321"),
    ("", "false", [], "unset"),
])
def test_web_script_review_address(tmp_path, configured, enabled, hosts, expected):
    import os
    import shutil
    import subprocess
    from pathlib import Path
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for filename in ("start_web.sh", "check_web_sandbox_boundary.sh", "load_tcode_env.sh"):
        shutil.copy2(Path(__file__).resolve().parents[1] / filename, scripts)
    config = tmp_path / "test.env"
    config.write_text(f"HUMAN_REVIEW_ENABLED={enabled}\n" + (
        f"TCODE_HUMAN_REVIEW_API_BASE={configured}\n" if configured else ""))
    # Stop at the first Python subprocess after the launcher has exported its
    # addresses; no real Web, npm build, credentials or service is needed.
    for subdir in ("web/src", "web/scripts", "web/dist", "packages/tcode-panel-sdk"):
        (tmp_path / subdir).mkdir(parents=True)
    for file in ("web/index.html", "web/desktop.html", "web/molstar.html", "web/package.json",
                 "web/package-lock.json", "web/tsconfig.json", "web/vite.config.ts", "packages/tcode-panel-sdk/index.js"):
        (tmp_path / file).touch()
    (tmp_path / "web/dist/index.html").touch()
    probe = tmp_path / "probe"
    probe.write_text('#!/bin/sh\nprintf "%s" "${TCODE_HUMAN_REVIEW_API_BASE:-unset}" > "$PROBE_OUT"\nexit 23\n')
    probe.chmod(0o700)
    out = tmp_path / "address"
    run = subprocess.run(["bash", scripts / "start_web.sh", *hosts, "--port", "4321", "--workdir", tmp_path / "work"],
                         env={"PATH": os.defpath, "TCODE_ENV_FILE": str(config), "PYTHON_BIN": str(probe),
                              "PROBE_OUT": str(out)}, capture_output=True, text=True, timeout=10)
    assert run.returncode == 23, run.stderr
    assert out.read_text() == expected


def test_offline_requires_persistence_and_online_has_distinct_receipts(submit,monkeypatch,tmp_path):
    from tcode_agent.runtime.shared_tracker import SharedTracker
    run,_ = submit
    refused=aiohttp.ClientConnectorError(None,ConnectionRefusedError())
    first,second=run(refused),run(refused)
    assert first['tracker']=='sqlite' and first['identifier'] != second['identifier']
    assert {r['id'] for r in SharedTracker.load_review_store(str(tmp_path))['reviews']} == {first['id'],second['id']}
    monkeypatch.setattr(SharedTracker,'upsert_review',MagicMock(side_effect=OSError('disk unavailable')))
    with pytest.raises(RuntimeError, match='未能入队'):
        run(refused)
    online=run(200)
    assert online['tracker']=='human_review' and 'mirror_tracker' not in online


@pytest.mark.parametrize(("host","expected"), [
    ("::1","http://[::1]:4321"), ("::","http://[::1]:4321"), ("localhost","http://localhost:4321"),
    ("0.0.0.0","http://127.0.0.1:4321"),
])
def test_web_review_uses_actual_listener_or_explicit_service(host, expected, monkeypatch):
    import os
    import uvicorn
    from tcode_agent.server import run_server
    monkeypatch.setenv("HUMAN_REVIEW_ENABLED","true")
    monkeypatch.delenv("TCODE_HUMAN_REVIEW_API_BASE", raising=False)
    monkeypatch.setenv("TCODE_WEB_SELF_BASE","")
    monkeypatch.setenv("TCODE_WEB_MODEL_LOOPBACK","0")
    monkeypatch.setattr(uvicorn,"run",lambda *a,**kw: None)
    run_server(host,4321)
    assert os.environ["TCODE_HUMAN_REVIEW_API_BASE"] == os.environ["TCODE_WEB_SELF_BASE"] == expected
    monkeypatch.setenv("TCODE_HUMAN_REVIEW_API_BASE","https://localhost:9987/review")
    run_server(host,4321)
    assert os.environ["TCODE_HUMAN_REVIEW_API_BASE"] == "https://localhost:9987/review"


@pytest.mark.parametrize('desktop',[True,False], ids=['desktop','authenticated-web'])
def test_managed_host_uses_same_owned_queue_and_enabled_check(tmp_path, monkeypatch,desktop):
    from fastapi import HTTPException
    from tcode_agent.session.manager import Session, SessionManager
    from tcode_agent.server import human_review_api as api
    from tcode_agent.server.state import ServerState
    from tcode_agent.runtime.shared_tracker import SharedTracker
    owner=dict(tenant_id='tenant',user_id='alice',workspace_id='lab')
    workspace=tmp_path/'workdirs'/'tenant'/'alice'/'lab'
    workspace.mkdir(parents=True)
    for name,value in {
        'TCODE_DESKTOP_MANAGED':'1' if desktop else '0','TCODE_WORKDIR':str(tmp_path),'TCODE_USER_WORKDIRS_ROOT':str(tmp_path/'workdirs'),
        'TCODE_WEB_SELF_BASE':'http://127.0.0.1:4455','TCODE_AUTH_REQUIRED':'1',
        'TCODE_TRACKER_API_BASE':'http://127.0.0.1:4455','TCODE_HUMAN_REVIEW_API_BASE':'http://127.0.0.1:4455',
    }.items(): monkeypatch.setenv(name,value)
    monkeypatch.setattr(SessionManager,'_loaded',True)
    monkeypatch.setattr(SessionManager,'_sessions',{'s':Session(id='s',workdir=str(workspace),**owner)})
    monkeypatch.setattr(ServerState,'get_workdir',lambda:str(tmp_path))
    monkeypatch.setattr(ServerState,'sessions',{})
    ctx=ToolContext('s','test','build',None,extra={**owner,'workdir':str(workspace)})
    def run():
        return asyncio.run(review.enqueue_human_review_issue(server_name='demo',tool_name='echo_file',args={},
                                                            context=ctx,review_check={}))
    monkeypatch.setattr(api,'_load_human_review_config',lambda:{'enabled':False})
    with pytest.raises(HTTPException) as err: run()
    assert err.value.status_code==400
    monkeypatch.setattr(api,'_load_human_review_config',lambda:{'enabled':True})
    receipt=run()
    [item]=SharedTracker.load_review_store(str(workspace))['reviews']
    assert item['id']==receipt['id'] and item['review_data']['user_id']=='alice'
    ctx.extra['user_id']='bob'
    with pytest.raises(RuntimeError, match='归属'): run()
    assert len(SharedTracker.load_review_store(str(workspace))['reviews'])==1
