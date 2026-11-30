import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from tcode_agent.mcp import _review as review
from tcode_agent.tools.base import ToolContext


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
