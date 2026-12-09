"""No real settings or credentials: two accounts and tenants share one desktop config."""
import asyncio
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiohttp import web
from fastapi import HTTPException
import httpx
import pytest

from tcode_agent.mcp.manager_auto import MCPManager
from tcode_agent.runtime.workspace_registry import registry_workspace
from tcode_agent.server import mcp_config_api as api
from tcode_agent.server.job_protocol import JobProtocol
from tcode_agent.server.desktop_config import personal_url
from tcode_agent.tools.builtin import artifact_import


def test_settings_distinguishes_discovery_permissions_and_execution(tmp_path, monkeypatch):
    import fastmcp
    from tcode_agent.server import managed_job_protocol
    entry = {'url': 'https://example.test/mcp', 'invocation_mode':'async'}
    monkeypatch.setattr(api, '_read', lambda: {'gnina-mcp':entry})
    monkeypatch.setattr(managed_job_protocol, 'effective_config', lambda config:config)
    monkeypatch.setenv('TCODE_INTERNAL_JOB_PROTOCOL_URL', 'http://127.0.0.1')
    monkeypatch.setenv('TCODE_DESKTOP_MANAGED', '1')
    monkeypatch.setenv('TCODE_DESKTOP_PAUSE_REMOTE_SERVICES','0')
    monkeypatch.setattr(api, '_require_admin', lambda _: None)
    monkeypatch.setattr(api, 'require_current_user', lambda _: SimpleNamespace(tenant_id='lab', user_id='alice'))
    client = AsyncMock()
    client.list_tools.return_value = ['public-tool']
    client.__aenter__.return_value = client
    monkeypatch.setattr(fastmcp, 'Client', lambda *a, **kw:client)
    def probe():
        return asyncio.run(api.test_mcp_service('gnina-mcp', object()))
    assert probe() == {'tools':1, 'check':'discovery_only'}
    client.call_tool.assert_not_awaited()
    entry.update(personal_artifact_id='files',personal_artifact_owner=['lab','alice'])
    monkeypatch.setattr(api, '_personal_artifact_id', AsyncMock(return_value='files'))
    monkeypatch.setattr(api.ServerState, 'get_workdir', lambda: tmp_path)
    monkeypatch.setattr(MCPManager, 'initialize', AsyncMock())
    gateway = AsyncMock(return_value={'ok':False, 'code':'compute_not_authorized'})
    monkeypatch.setattr(MCPManager, 'call_tool', gateway)
    with pytest.raises(HTTPException) as denied:
        probe()
    assert denied.value.status_code == 403 and '已连通' in denied.value.detail
    gateway.return_value = {'ok':True, 'tools':1, 'compute_authorized':True}
    assert probe()['compute_authorized'] is True
    assert all(c.args[:2] == ('job-protocol-mcp', 'describe_target_tool') for c in gateway.await_args_list)


def test_desktop_accepts_http_without_per_origin_configuration(monkeypatch):
    monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1")
    addresses = ["http://10.114.114.103:10098", "http://192.168.1.42:10198",
                 "http://203.0.113.3:8080", "http://gnina.example.test"]
    for address in addresses:
        assert personal_url(address + "/mcp", allow_loopback=False)
        assert personal_url(address + "/artifact", allow_loopback=False)
        assert not personal_url(address + "/mcp?token=x", allow_loopback=False)
    for address in ("http://0.0.0.0", "http://169.254.169.254", "http://127.0.0.1", "http://user:password@gnina.example.test"):
        assert not personal_url(address + "/mcp", allow_loopback=False)
    monkeypatch.delenv("TCODE_DESKTOP_MANAGED")
    assert all(not personal_url(address + "/mcp", allow_loopback=False) for address in addresses)
    assert personal_url("https://gnina.example.test/mcp", allow_loopback=False)


@pytest.mark.parametrize("base", ["http://10.114.114.103:10098", "http://gnina.example.test:8080"])
def test_http_personal_binding_and_file_read_use_the_same_origin(tmp_path, monkeypatch, base):
    owner = {"tenant_id": "lab", "user_id": "alice"}
    auth = "fixture-personal-key"
    payload = b"transferred file fixture\n"
    paths = []
    config = tmp_path / "desktop.json"
    monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1")
    monkeypatch.setenv("TCODE_DESKTOP_MCP_CONFIG", str(config))
    monkeypatch.setenv("TCODE_DESKTOP_PAUSE_REMOTE_SERVICES", "0")
    monkeypatch.setenv("TMCP_ARTIFACT_SERVICES", "{}")
    monkeypatch.delenv("TCODE_MCP_CONFIG", raising=False)
    monkeypatch.setattr(api, "_require_admin", lambda _: None)
    monkeypatch.setattr(api, "require_current_user", lambda _: SimpleNamespace(**owner))
    monkeypatch.setattr(api, "_reload", AsyncMock())
    real_async_client = httpx.AsyncClient

    def handle(request):
        assert str(request.url.copy_with(path="", query=None)).rstrip("/") == base
        paths.append(request.url.path)
        if request.url.path.endswith("/health"):
            assert request.headers["Authorization"] == "Bearer " + auth
            return httpx.Response(200, json={"service_id": "files", "auth_mode": "personal-tokens", "status": "ok"})
        assert request.headers["X-Artifact-Token"] == auth
        if request.url.path.endswith("/files/by-path"):
            return httpx.Response(200, json={"artifact_id": "art-sample", "path": "sample.txt", "size": len(payload),
                                             "sha256": hashlib.sha256(payload).hexdigest()})
        return httpx.Response(200, content=payload)

    def client(**kwargs):
        assert kwargs["trust_env"] is False
        assert kwargs["follow_redirects"] is False
        return real_async_client(transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    req = SimpleNamespace(json=AsyncMock(return_value={
        "url": base + "/mcp", "headers": {"Authorization": "Bearer " + auth}, "personal_artifact": True,
    }))
    assert asyncio.run(api._put_mcp_config("lan", req))["saved"]
    assert asyncio.run(artifact_import._download("files", "sample.txt", "art-sample", owner)) == payload
    assert paths == ["/artifact/health", "/artifact/api/v1/files/by-path", "/artifact/api/v1/artifacts/art-sample/content"]
    edited = json.loads(config.read_text())
    edited["lan"]["url"] = "http://169.254.169.254/mcp"
    config.write_text(json.dumps(edited))
    with pytest.raises(ValueError, match="invalid personal service URL"):
        asyncio.run(artifact_import._download("files", "sample.txt", "art-sample", owner))
    with pytest.raises(HTTPException) as denied:
        asyncio.run(api.test_mcp_service("lan", req))
    assert denied.value.status_code == 400
    assert len(paths) == 3


def test_connections_follow_workspace_owner(tmp_path, monkeypatch):
    config = tmp_path / 'mcp.json'
    monkeypatch.setenv('TCODE_MCP_CONFIG', str(config))
    monkeypatch.setenv('TCODE_USER_WORKDIRS_ROOT', str(tmp_path))
    monkeypatch.setenv('TCODE_DESKTOP_PAUSE_REMOTE_SERVICES', '0')
    calls = []

    async def handle(req):
        msg = await req.json()
        calls.append((req.path, req.headers.get('Authorization'), msg['method']))
        if 'id' not in msg:
            return web.Response(status=202)
        result = {'initialize': {'protocolVersion': '2025-11-25', 'capabilities': {}},
                  'tools/list': {'tools': []}, 'ping': {}}[msg['method']]
        return web.json_response({'jsonrpc': '2.0', 'id': msg['id'], 'result': result})

    async def run():
        app = web.Application()
        app.router.add_post('/{name}', handle)
        runner = web.AppRunner(app)
        await runner.setup()
        try:
            site = web.TCPSite(runner, '127.0.0.1', 0)
            await site.start()
            base = f'http://127.0.0.1:{runner.addresses[0][1]}'
            config.write_text(json.dumps({'mine': {'url': base+'/mine', 'personal_artifact_id': 'files',
                'personal_artifact_owner': ['lab','alice'], 'headers': {'Authorization':'Bearer fixture'}},
                'common': {'url':base+'/common'}}))
            owners = [('lab','alice'), ('lab','bob'), ('other','alice'), ('lab','alice')]
            try:
                for tenant, user in owners:
                    with registry_workspace(tmp_path/tenant/user/'same'):
                        calls.clear()
                        await MCPManager.initialize()
                        await MCPManager.reload_config()
                        await MCPManager.ensure_session('common')
                        if (tenant,user) == owners[0]:
                            await MCPManager.ensure_session('mine')
                            assert ('/mine','Bearer fixture','ping') in calls
                        else:
                            with pytest.raises((RuntimeError, PermissionError)):
                                await MCPManager.ensure_session('mine')
                            assert 'mine' not in MCPManager._server_configs
                            assert all(path == '/common' and token is None for path,token,_ in calls)
            finally:
                for tenant,user in set(owners):
                    with registry_workspace(tmp_path/tenant/user/'same'):
                        await MCPManager.close()
        finally:
            await runner.cleanup()
    asyncio.run(run())


def test_save_and_discover_check_original_owner_before_using_headers(tmp_path, monkeypatch):
    path = tmp_path/'desktop.json'
    entry = {'url':'https://fixture.invalid/mcp','personal_artifact_id':'files',
             'personal_artifact_owner':['lab','alice'],'headers':{'Authorization':'Bearer fixture'}}
    path.write_text(json.dumps({'mine':entry}))
    monkeypatch.setenv('TCODE_DESKTOP_MANAGED','1')
    monkeypatch.setenv('TCODE_DESKTOP_MCP_CONFIG',str(path))
    monkeypatch.delenv('TCODE_MCP_CONFIG',raising=False)
    monkeypatch.setenv('TMCP_ARTIFACT_SERVICES','{}')
    monkeypatch.setattr(api,'_require_admin',lambda _:None)
    monkeypatch.setattr(api,'require_current_user',lambda r:r.user)
    probe = AsyncMock(return_value='files')
    monkeypatch.setattr(api,'_personal_artifact_id',probe)
    monkeypatch.setattr(api,'_reload',AsyncMock())
    req = SimpleNamespace(json=AsyncMock(return_value={'name':'mine','url':entry['url']}))
    for tenant,user in [('lab','bob'),('other','alice')]:
        req.user = SimpleNamespace(tenant_id=tenant,user_id=user)
        for action in (api._put_mcp_config('mine',req), api.discover_mcp_files(req), api.test_mcp_service('mine', req)):
            with pytest.raises(HTTPException) as denied:
                asyncio.run(action)
            assert denied.value.status_code == 403
        assert json.loads(path.read_text()) == {'mine':entry}
    probe.assert_not_awaited()
    req.user = SimpleNamespace(tenant_id='lab',user_id='alice')
    assert asyncio.run(api._put_mcp_config('mine',req))['saved']
    probe.assert_awaited_once_with(entry['url'],entry['headers'])
    req.json.return_value['personal_artifact'] = False
    asyncio.run(api._put_mcp_config('mine',req))
    assert 'headers' not in json.loads(path.read_text())['mine']


def test_adding_mcp_does_not_overwrite_existing_mcp(tmp_path, monkeypatch):
    path = tmp_path/'desktop.json'
    existing = {'url': 'https://original.invalid/mcp', 'headers': {'Authorization': 'Bearer original'}}
    path.write_text(json.dumps({'personal-service': existing}))
    monkeypatch.setenv('TCODE_DESKTOP_MANAGED', '1')
    monkeypatch.setenv('TCODE_DESKTOP_MCP_CONFIG', str(path))
    monkeypatch.setattr(api, '_require_admin', lambda _: None)
    probe = AsyncMock()
    monkeypatch.setattr(api, '_personal_artifact_id', probe)
    req = SimpleNamespace(json=AsyncMock(return_value={
        'url': 'https://new.invalid/mcp', 'personal_artifact': True, 'create_only': True,
    }))
    with pytest.raises(HTTPException) as denied:
        asyncio.run(api._put_mcp_config('personal-service', req))
    assert denied.value.status_code == 409
    probe.assert_not_awaited()
    assert json.loads(path.read_text()) == {'personal-service': existing}


def test_editing_desktop_mcp_list_keeps_live_job_protocol_overlay(tmp_path, monkeypatch):
    local = tmp_path / 'desktop-mcp.json'
    effective = tmp_path / 'effective.json'
    managed = 'http://127.0.0.1:15100/mcp'
    monkeypatch.setenv('TCODE_DESKTOP_MANAGED', '1')
    monkeypatch.setenv('TCODE_DESKTOP_MCP_CONFIG', str(local))
    monkeypatch.setenv('TCODE_MCP_CONFIG', str(effective))
    monkeypatch.setenv('TCODE_INTERNAL_JOB_PROTOCOL_URL', managed)
    config = {'$desktop': {'managed_job_protocol': True},
              'job-protocol-mcp': {'url': 'http://127.0.0.1:10121/mcp'}}
    api._write(config)
    assert json.loads(local.read_text()) == config
    runtime = json.loads(effective.read_text())
    assert set(runtime) == {'job-protocol-mcp'}
    assert runtime['job-protocol-mcp']['url'] == managed
    assert runtime['job-protocol-mcp']['headers'] == {'Authorization': 'Bearer ${TCODE_INTERNAL_JOB_PROTOCOL_TOKEN}'}


@pytest.mark.parametrize('entered_name', ['gnina-mcp', 'gnina', 'Gnina'])
def test_gnina_is_opt_in_and_its_connection_test_uses_job_protocol(tmp_path, monkeypatch, entered_name):
    from tcode_agent.mcp.executor_config import desktop_async_opted_in
    from tcode_agent.server import catalog_api

    desktop, inherited = tmp_path/'desktop.json', tmp_path/'exec.json'
    monkeypatch.setenv('TCODE_DESKTOP_MANAGED', '1')
    monkeypatch.setenv('TCODE_DESKTOP_MCP_CONFIG', str(desktop))
    monkeypatch.setenv('TCODE_DESKTOP_PAUSE_REMOTE_SERVICES', '0')
    name = 'gnina-mcp'
    remote = 'http://192.0.2.1:10098/mcp'
    inherited.write_text(json.dumps({name: {'url': remote, 'invocation_mode': 'async'}}))
    monkeypatch.setattr(catalog_api, 'executor_config_candidates', lambda **_: [inherited])
    monkeypatch.setattr(MCPManager, 'get_routing_policy_snapshot', lambda: {'routed_servers': [name]})
    assert asyncio.run(catalog_api._async_executor_services()) == []
    assert not desktop_async_opted_in(name)
    assert not MCPManager._is_direct_call_allowed(name)

    monkeypatch.setenv('TMCP_ARTIFACT_SERVICES', '{}')
    monkeypatch.setattr(api, '_require_admin', lambda _: None)
    monkeypatch.setattr(api, 'require_current_user', lambda _: SimpleNamespace(tenant_id='lab', user_id='alice'))
    monkeypatch.setattr(api, '_personal_artifact_id', AsyncMock(return_value='gnina-files'))
    monkeypatch.setattr(api, '_reload', AsyncMock())
    req = SimpleNamespace(json=AsyncMock(return_value={'url': remote, 'invocation_mode': 'direct', 'create_only': True}))
    with pytest.raises(HTTPException) as denied:
        asyncio.run(api._put_mcp_config(entered_name, req))
    assert denied.value.status_code == 400 and not desktop.exists()
    req.json.return_value.update(invocation_mode='async', personal_artifact=True, headers={'Authorization': 'Bearer fixture'})
    assert asyncio.run(api._put_mcp_config(entered_name, req))['saved']
    saved = json.loads(desktop.read_text())
    assert set(saved) == {name} and saved[name]['invocation_mode'] == 'async'
    with pytest.raises(HTTPException) as duplicate:
        asyncio.run(api._put_mcp_config(entered_name, req))
    assert duplicate.value.status_code == 409 and json.loads(desktop.read_text()) == saved
    assert desktop_async_opted_in(name)
    with registry_workspace(tmp_path/'lab'/'alice'/'scope'):
        monkeypatch.setattr(MCPManager, 'initialize', AsyncMock())
        gateway = AsyncMock(return_value={'ok': False})
        monkeypatch.setattr(MCPManager, 'call_tool', gateway)
        with pytest.raises(HTTPException) as unregistered:
            asyncio.run(api.test_mcp_service(name, req))
        assert unregistered.value.status_code == 409
        gateway.assert_awaited_once()
        assert gateway.await_args.args[:2] == ('job-protocol-mcp', 'describe_target_tool')


def test_file_binding_alias_does_not_enable_protected_compute(tmp_path, monkeypatch):
    owner = tmp_path / 'lab' / 'alice' / 'ws'
    with registry_workspace(owner):
        alias = 'renamed-file-service'
        monkeypatch.setattr(MCPManager, '_initialized', True)
        monkeypatch.setattr(MCPManager, '_server_configs', {alias: {
            'invocation_mode': 'direct', 'personal_artifact_id': 'files', 'personal_artifact_owner': ['lab', 'alice'],
        }})
        monkeypatch.setattr(MCPManager, '_clients', {alias: SimpleNamespace(tools=[
            {'name': 'gnina_mcp_server'}, {'name': 'echo_text'},
        ])})
        monkeypatch.setattr(MCPManager, '_is_server_published', lambda name: name == alias)
        assert list(asyncio.run(MCPManager.get_tools())) == [f'mcp_{alias}_echo_text']
        with pytest.raises(PermissionError, match='Job Protocol'):
            asyncio.run(MCPManager.call_tool(alias, 'gnina_mcp_server', {}))


@pytest.mark.parametrize('tenant,user',[('lab','bob'),('other','alice'),('','')])
def test_static_personal_target_denies_before_connect(tenant,user,tmp_path,monkeypatch):
    protocol = JobProtocol(tmp_path)
    monkeypatch.setattr(protocol, 'configured_entries', lambda: {'mine': {
        'invocation_mode': 'async', 'url': 'http://127.0.0.1:30871/mcp',
        'personal_artifact_owner': ['lab', 'alice'],
    }})
    with pytest.raises(ValueError,match='不属于'):
        asyncio.run(protocol.tool(dict(server='mine',tool='echo',tenant_id=tenant,user_id=user)))
