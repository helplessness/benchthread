"""Completed site jobs may host their original result App, never the general MCP API."""
import asyncio
import json
from copy import deepcopy
from pathlib import Path
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from test_compute_dispatch import rig
from test_station_completion import bind
from test_workspace_page import context, page, signed_in
from tcode_agent.server.compute import completions
from tcode_agent.protocol.compute import Submission
from tcode_agent.server.compute.catalog import Catalog, Rejected, _entry
from tcode_agent.server.compute.dispatch import Dispatcher
from tcode_agent.server.compute.gateway import Gateway
from tcode_agent.server.mcp_apps_api import JobAppBody

PATH = 'mcp-apps/v1/job-result'
URI = 'ui://station/report'
KEY = 'exec-' + '1' * 32


def test_viewer_probes_do_not_write_auth_and_share_existing_budget(rig, monkeypatch):
    from contextlib import closing
    from tcode_agent.server import auth, site_identity
    from tcode_agent.sqlite_runtime import connect
    rig.remote = 'completed'
    with rig.server() as s:
        owner = s.owner()
        key, sid = bind(s, owner, rig)
        device = signed_in(s, owner)
        headers = context(device, page(device))
        request = dict(identifier=key, session_id=sid)
        bucket = site_identity.fingerprint("limit", f"job-app:{owner.tid}:{owner.uid}")
        with site_identity.transaction() as db:
            db.execute("INSERT INTO site_limits VALUES (?,118,?)", (bucket, site_identity.now() + 60))
        calls = []

        async def read(session, actor, body):
            calls.append((actor.user.user_id, body.probe))
            return {"read": True}

        monkeypatch.setattr(completions, "view_result", read)
        with closing(connect(auth._db_path().as_uri() + "?mode=ro", uri=True)) as db:
            version = db.execute("PRAGMA data_version").fetchone()[0]
            assert owner.call(PATH, **request, probe=True) == {"read": True}
            assert device.client.post('/api/' + PATH, headers=headers, json=request).status_code == 200
            owner.call(PATH, **request, status=429)
            assert calls == [(owner.uid, True), (owner.uid, False)]
            assert db.execute("PRAGMA data_version").fetchone()[0] == version
            assert db.execute("SELECT attempts FROM site_limits WHERE bucket=?", (bucket,)).fetchone()[0] == 118


def test_slow_viewer_charge_leaves_auth_readable_and_rechecks_before_call(rig, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from tcode_agent.server import mcp_apps_api as apps, site_identity
    rig.remote = 'completed'
    with rig.server() as s:
        owner = s.owner()
        key, sid = bind(s, owner, rig)
        waiting, proceed = Event(), Event()
        calls = []

        limiter = apps.GatewayRateLimiter()
        original = limiter._connect

        def connect():
            db = original()

            def trace(sql):
                if sql == "COMMIT":
                    waiting.set()
                    proceed.wait(10)

            db.set_trace_callback(trace)
            return db

        async def read(*args):
            calls.append(True)
            return {}

        monkeypatch.setattr(limiter, "_connect", connect)
        monkeypatch.setattr(apps, "rate_limiter", limiter)
        monkeypatch.setattr(completions, "view_result", read)
        with ThreadPoolExecutor(2) as pool:
            future = pool.submit(owner.call, PATH, identifier=key, session_id=sid, probe=True, status=401)
            try:
                assert waiting.wait(3)
                request = pool.submit(owner.client.get, "/api/auth/me", headers=owner.headers)
                assert request.result(3).status_code == 200
                assert not future.done()
                with site_identity.transaction() as db:
                    db.execute("DELETE FROM auth_sessions WHERE user_id=?", (owner.uid,))
            finally:
                proceed.set()
            future.result(3)
        assert not calls


def test_viewer_charge_window_survives_reopening_and_keeps_local_counters_separate(tmp_path, monkeypatch):
    from tcode_agent.agui import rate_limit
    from tcode_agent.sqlite_runtime import keep_wal_open
    clock = SimpleNamespace(time=lambda: 59)
    monkeypatch.setattr(rate_limit, "time", clock)
    db = tmp_path / "gateway.sqlite"
    app = "station-job-app"
    gate = rate_limit.GatewayRateLimiter(db)
    assert gate.consume("a", app, limit=2, start_on_first_use=True) == 1
    assert gate.consume("a", "local", limit=1) == 0
    clock.time = lambda: 61
    with keep_wal_open(db):
        other = rate_limit.GatewayRateLimiter(db)
        assert other.consume("a", app, limit=2, start_on_first_use=True) == 0
        assert other.consume("a", "local", limit=1) == 0
        assert other.consume("b", app, limit=2, start_on_first_use=True) == 1
    clock.time = lambda: 118
    with pytest.raises(rate_limit.RateLimitExceeded):
        gate.consume("a", app, limit=2, start_on_first_use=True)
    clock.time = lambda: 119
    assert other.consume("a", app, limit=2, start_on_first_use=True) == 1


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
        async def unavailable(session, actor, body):
            raise TimeoutError("private worker address")

        monkeypatch.setattr(completions, 'view_result', unavailable)
        probing = d.client.post('/api/' + PATH, headers=headers, json={**request, 'probe': True})
        assert probing.status_code == 503 and 'private' not in probing.text
        for opts in ({}, {'call': {'name': 'summary', 'arguments': {'job_id': key}}}):
            failed = d.client.post('/api/' + PATH, headers=headers, json={**request, 'resource_uri': URI, **opts})
            assert failed.status_code == 503 and 'private' not in failed.text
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

        doc = {'contents': [{'text': '三维结构' * 2000}]}

        async def document(session, actor, body):
            return doc

        monkeypatch.setattr(completions, 'view_result', document)
        for accepted, compressed in [('gzip, deflate, br', True), ('identity', False), ('gzip;q=0', False)]:
            reply = d.client.post('/api/' + PATH, headers={**headers, 'Accept-Encoding': accepted},
                                  json=dict(request, resource_uri=URI))
            assert reply.status_code == 200 and reply.json() == doc
            assert (reply.headers.get('content-encoding') == 'gzip') is compressed
            assert 'no-store' in reply.headers['cache-control']
            if compressed:
                assert int(reply.headers['content-length']) < len(reply.content)
        probe = d.client.post('/api/' + PATH, headers={**headers, 'Accept-Encoding': 'gzip'},
                              json=dict(request, probe=True))
        assert probe.json() == doc and not probe.headers.get('content-encoding')
        peer.call(PATH, status=404, **request, resource_uri=URI)
        owner.call('devices/' + d.device, 'DELETE')
        assert d.client.post('/api/' + PATH, headers=headers, json=request).status_code in (401, 403)
        monkeypatch.setenv('TCODE_MCP_APPS_ENABLED', '0')
        owner.call(PATH, status=404, **request)
        assert len(seen) == 2 and len(rig.jobs()) == 1


def test_narrowing_optional_uploads_preserves_only_sealed_app_reads(monkeypatch):
    path = Path(__file__).parents[2] / "examples/third_party_mcp/async-plugin/async-targets.json"
    declaration = json.loads(path.read_text())
    entry = dict(id="report", revision="epoch1", instance="reports", plugin_target="compute",
                 tool="predict", url="http://127.0.0.1:16162/mcp", members={"lab": ["one"]})
    tool = declaration["targets"][0]["tools"][0]
    schema = tool["inputSchema"]
    schema.pop("anyOf")
    schema["required"] = ["input_file"]
    prior = _entry(entry, declaration=deepcopy(declaration), bearer="in-memory")
    tool["files"].pop()
    schema["properties"].pop("input_directory")
    current = _entry(entry, declaration=declaration, bearer="in-memory")
    catalog = object.__new__(Catalog)
    catalog.invalid, catalog.entries = set(), {"report": current}
    dispatcher = SimpleNamespace(clock=lambda: 2)
    monkeypatch.setattr("tcode_agent.server.compute.dispatch.authority", lambda scope: "epoch")
    args = {k: prior.info[k] for k in ("target_id", "target_version", "contract_digest")}
    request = Submission(**args, digest_profile="jcs-v1", output_contract="artifact-bundle-v1",
                         request_id="request", parameters={}, origin_ref="original",
                         inputs=[dict(pointer="/input_file", ref={"kind": "artifact", "artifact_id": "sample"},
                                      size=1, sha256="sha256:" + "1" * 64)])
    row = dict(**args, instance_id="site", tenant_id="lab", user_id="one", authority_ref="epoch",
               accepted_ms=1, updated_ms=2, protected=True, queue_state="done", execution_state="succeeded",
               publication_state="published", check_state="known",
               request_digest=request.checksum(("site", "lab", "one")))
    spec = dict(device=False, mapping=prior.mapping, request=request.model_dump(exclude_none=True))

    def verify(**opts):
        return Dispatcher.check(dispatcher, row, spec, catalog=catalog, **opts)

    assert verify(read_publication=True) is current
    with monkeypatch.context() as patch:
        # A method removed from a live service has a result reader, never a
        # runnable transport. It may not borrow a different URL or grant.
        retired = deepcopy(prior)
        retired.info["server"] = "reports"
        retired.config.update(enabled=False, retired=True)
        patch.setitem(spec, "target", prior.info)
        patch.setattr(catalog, "readers", {"report": retired}, raising=False)
        patch.setattr(catalog, "invalid", {"report"})
        patch.setattr(catalog, "entries", {"remaining": current})
        reader = verify(read_publication=True)
        assert reader.config["retired"] and not reader.accepting and reader.mapping == prior.mapping
        with pytest.raises(Rejected):
            verify()
        with pytest.raises(Rejected):
            verify(before_send=True, read_publication=True)
        for mapping, key, value in (
            (current.mapping, "version", "new-epoch"),
            (current.mapping, "instance", "other-server"),
            (current.mapping, "url", "http://127.0.0.1:1234/mcp"),
            (retired.config, "members", {"lab": ["two"]}),
            (row, "queue_state", "tracking"), (row, "check_state", "unknown"),
            (row, "publication_state", "pending"),
        ):
            with monkeypatch.context() as change:
                change.setitem(mapping, key, value)
                with pytest.raises(Rejected):
                    verify(read_publication=True)
    # Future reservations alone must not orphan the App for a sealed result.
    with monkeypatch.context() as patch:
        budget_only = deepcopy(prior)
        budget_only.mapping["output_budget"] = {"bytes": 4096, "members": 5}
        patch.setitem(catalog.entries, "report", budget_only)
        assert verify(read_publication=True) is budget_only
        with pytest.raises(Rejected):
            verify(before_send=True)
        budget_only.mapping["version"] = "another-credential"
        with pytest.raises(Rejected):
            verify(read_publication=True)
    with pytest.raises(Rejected):
        verify()
    with pytest.raises(Rejected):
        verify(read_publication=True, before_send=True)
    for field, change in (("user_id", "peer"), ("publication_state", "pending"), ("check_state", "unknown"),
                          ("queue_state", "tracking"), ("execution_state", "failed"), ("protected", False),
                          ("authority_ref", "old"), ("request_digest", "changed"), ("target_version", "changed"),
                          ("contract_digest", "changed")):
        with monkeypatch.context() as patch:
            patch.setitem(row, field, change)
            with pytest.raises(Rejected):
                verify(read_publication=True)
    for key, value in (("version", "new-token"), ("url", "http://127.0.0.1:9999/mcp"),
                       ("instance", "another"), ("execution", {}), ("rules", {"header": "changed"})):
        with monkeypatch.context() as patch:
            patch.setitem(current.mapping, key, value)
            with pytest.raises(Rejected):
                verify(read_publication=True)
    for key, value in (("name", "other"), ("output", {"contract": "json"}), ("files", [])):
        with monkeypatch.context() as patch:
            patch.setitem(current.mapping["tool"], key, value)
            with pytest.raises(Rejected):
                verify(read_publication=True)
    spec["request"]["inputs"][0]["pointer"] = "/input_directory"
    row["request_digest"] = Submission.model_validate(spec["request"]).checksum(("site", "lab", "one"))
    with pytest.raises(Rejected):
        verify(read_publication=True)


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
    budgets = []
    @asynccontextmanager
    async def connection(*args):
        budgets.append(args[2])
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
        assert probe['block']['resource_uri'] == URI and not calls and budgets == [3500]
        target.mapping['url'] = 'https://mcp.example.org/mcp'
        assert (await read(probe=True))['block'] == probe['block']
        # Background discovery must fit both Web's 10 s and Desktop's 24 s windows.
        assert 7000 <= budgets[-1] < 10000 and not calls
        with pytest.raises(Rejected):
            await read(resource_uri='ui://other/html')
        app = await read(resource_uri=URI)
        assert 35000 <= budgets[-1] <= 40000
        assert 'not-public' not in str(app)
        assert [t['name'] for t in app['tools']] == ['summary']
        assert calls == ['html'] and not app['resourceMeta']
        for name, overrides in [('result', {}), ('unsafe', {}), ('foreign', {}), ('summary', {'job_id': 'second'}),
                                ('summary', {'path': 'other'}), ('summary', {'viewer_token': {}})]:
            with pytest.raises(ValueError):
                await read(resource_uri=URI, call=dict(name=name, arguments={'job_id': 'original', **overrides}))
        ok = await read(resource_uri=URI, call=dict(name='summary', arguments={'job_id': 'original'}))
        assert ok == {'content': [], 'structuredContent': {'text': 'ok'}}
        assert calls == ['html', 'original'] and budgets[-1] == 25000
        target.mapping['url'] = 'http://127.0.0.1:8765/mcp'
        await read(resource_uri=URI)
        assert calls == ['html', 'original', 'html'] and budgets[-1] == 25000
    asyncio.run(run())
