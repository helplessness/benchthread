"""Completed site jobs may host their original result App, never the general MCP API."""
import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from test_compute_dispatch import rig
from test_station_completion import bind
from test_workspace_page import context, page, signed_in
from tcode_agent.server.compute import completions
from tcode_agent.server.compute.catalog import Rejected
from tcode_agent.server.compute.gateway import Gateway
from tcode_agent.server.mcp_apps_api import JobAppBody

PATH = 'mcp-apps/v1/job-result'
URI = 'ui://station/report'
KEY = 'exec-' + '1' * 32


def test_result_route_requires_owner_web_or_workspace_and_never_dispatches(rig, monkeypatch):
    rig.remote = 'completed'
    with rig.server() as s:
        owner = s.owner()
        owner.create('peer@example.test')
        peer = s.web('peer@example.test')
        key, sid = bind(s, owner, rig)
        request = dict(identifier=key, session_id=sid)
        peer.call(PATH, status=404, **request)
        owner.call('mcp-apps/v1/resolve', status=403, **request)
        owner.call('mcp-apps/v1/tools/anything/call', status=403)
        owner.call(PATH, 'GET', status=403)
        assert owner.client.post('/api/' + PATH, json=request, headers={'Origin': s.origin}).status_code in (403, 409)
        # This JSON-only job has no artifact App. It cannot fall back to the local tracker.
        assert owner.call(PATH, **request, probe=True) == {'block': None}
        owner.call(PATH, **request, resource_uri=URI, status=409)
        owner.call(PATH, **request, server_name='other', status=422)
        d = signed_in(s, owner)
        headers = context(d, page(d))
        seen = []
        async def read(session, actor, body):
            from tcode_agent.maintenance.runtime import current
            assert not current().site_mutations.locked()
            seen.append((actor.user.user_id, session.id, body.identifier))
            return {'read': len(seen)}
        monkeypatch.setattr(completions, 'view_result', read)
        assert owner.call(PATH, **request) == {'read': 1}
        result = d.client.post('/api/' + PATH, headers=headers, json=request)
        assert result.json() == {'read': 2}
        assert seen == [(owner.uid, sid, key)] * 2
        owner.call('devices/' + d.device, 'DELETE')
        assert d.client.post('/api/' + PATH, headers=headers, json=request).status_code in (401, 403)
        monkeypatch.setenv('TCODE_MCP_APPS_ENABLED', '0')
        owner.call(PATH, status=404, **request)
        assert len(seen) == 2 and len(rig.jobs()) == 1


def test_recheck_after_slow_app_read_drops_revoked_result(monkeypatch):
    async def view(*_):
        return {'content': 'should never be returned'}
    gateway = SimpleNamespace(view_result=view)
    session = SimpleNamespace(id='test', tenant_id='lab', user_id='one', workspace_id='work')
    async def get(*args, **kwargs):
        return session
    checks = []
    def binding(*_):
        checks.append(True)
        if len(checks) > 1:
            raise Rejected(403)
        return gateway, None, None, 'original', {}, 'parent', 1
    monkeypatch.setattr(completions.SessionManager, 'get', get)
    monkeypatch.setattr(completions, '_view_binding', binding)
    with pytest.raises(Rejected):
        asyncio.run(completions.view_result(session, object(), JobAppBody(session_id='test', identifier=KEY)))
    assert len(checks) == 2


def test_original_mcp_resource_bound_to_one_job_and_viewer_tools_only():
    from fastmcp import Client, FastMCP
    server = FastMCP('test')
    meta = {'ui': {'resourceUri': URI, 'visibility': ['model', 'app']}}
    readonly = {'readOnlyHint': True, 'destructiveHint': False}
    calls = []
    @server.resource(URI, mime_type='text/html;profile=mcp-app')
    def ui() -> str:
        calls.append('html')
        return '<h1>Viewer</h1>'
    @server.tool(meta=meta, annotations=readonly)
    def result(job_id: str) -> dict:
        raise AssertionError('no replay')
    @server.tool(meta=meta, annotations=readonly)
    def summary(job_id: str, viewer_token: str = '') -> dict:
        calls.append(job_id)
        return dict(text='ok')
    @server.tool(meta=meta)
    def unsafe(job_id: str) -> dict:
        raise AssertionError('no mutation')
    @server.tool(meta={'ui': {'resourceUri': 'ui://other/html'}}, annotations=readonly)
    def foreign(job_id: str) -> dict:
        raise AssertionError('wrong viewer')
    @asynccontextmanager
    async def connection(*args):
        async with Client(server) as client:
            yield client
    target = SimpleNamespace(info={'target_id': 'reports', 'tool': 'compute'},
                             mapping={'execution': {'resultTool': 'result'}})
    async def run():
        gateway = object.__new__(Gateway)
        gateway._connection = connection
        async def read(**options):
            request = JobAppBody(session_id='test', identifier=KEY, **options)
            return await gateway.view_result(target, {}, 'original', dict(kind='artifact_bundle', bundle_id='bundle',
                                               service_id='lab', space_id='not-public'), request)
        probe = await read(probe=True)
        assert probe['block']['resource_uri'] == URI and not calls
        with pytest.raises(Rejected):
            await read(resource_uri='ui://other/html')
        app = await read(resource_uri=URI)
        assert 'not-public' not in str(app)
        assert [t['name'] for t in app['tools']] == ['summary']
        assert calls == ['html'] and not app['resourceMeta']
        for name, overrides in [('result', {}), ('unsafe', {}), ('foreign', {}), ('summary', {'job_id': 'second'}),
                                ('summary', {'path': 'other'}), ('summary', {'viewer_token': {}})]:
            with pytest.raises(ValueError):
                await read(resource_uri=URI, call=dict(name=name, arguments={'job_id': 'original', **overrides}))
        ok = await read(resource_uri=URI, call=dict(name='summary', arguments={'job_id': 'original'}))
        assert ok == {'content': [], 'structuredContent': {'text': 'ok'}}
        assert calls == ['html', 'original']
    asyncio.run(run())
