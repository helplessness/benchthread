"""Public v1 service round trip through the ordinary TCode adapters (no MCP process)."""
import asyncio
import json
import secrets
import socket
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import uvicorn

from tcode_agent.artifact_sdk import sdk
from tcode_agent import artifact_transport as transport
from tcode_agent.mcp import artifact_boundary as boundary
from tcode_agent.tools.builtin import artifact_import as imports


@pytest.fixture
def library(ctx_home, monkeypatch):
    sdk()
    from tcode_artifacts.server import _artifact_app
    key = secrets.token_hex(32)
    app = _artifact_app(ctx_home / 'public', 'lab', key, 8 * 1024**2, 32 * 1024**2)
    calls = []
    async def record(scope, receive, send):
        if scope['type'] == 'http':
            calls.append((scope['method'], scope['path']))
        await app(scope, receive, send)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        url = 'http://127.0.0.1:' + str(sock.getsockname()[1])
        server = uvicorn.Server(uvicorn.Config(record, log_level='error', ws='none'))
        task = threading.Thread(target=server.run, kwargs={'sockets': [sock]}, daemon=True)
        task.start()
        try:
            for _ in range(100):
                if server.started:
                    break
                time.sleep(0.02)
            assert server.started
            monkeypatch.setenv('TMCP_ARTIFACT_SERVICES', json.dumps({
                'lab': dict(url=url, name='Study', token_env='TEST_LIBRARY_KEY')}))
            monkeypatch.setenv('TCODE_ARTIFACT_IMPORT_ACCESS', json.dumps({'lab': {'lab': ['a', 'b']}}))
            monkeypatch.setenv('TEST_LIBRARY_KEY', key)
            yield calls
        finally:
            server.should_exit = True
            task.join(8)
            assert not task.is_alive()


@pytest.fixture
def ctx_home(tmp_path, monkeypatch):
    home = tmp_path.resolve()
    for var in ('TCODE_WORKDIR', 'HOME', 'TCODE_CONFIG_ROOT'):
        monkeypatch.setenv(var, str(home))
    for var in ('TCODE_DESKTOP_MANAGED', 'TMCP_ARTIFACT_SERVICE_ID', 'TMCP_ARTIFACT_TARGET_SERVICES'):
        monkeypatch.delenv(var, raising=False)
    return home


def test_shared_library_positive_control_and_single_file(ctx_home, library, monkeypatch):
    file = ctx_home / 'small.txt'
    file.write_bytes(b'public test')
    ref = asyncio.run(boundary.upload_file_as_artifact(file, workspace_id='demo', service_id='lab'))
    assert ref['service_id'] == 'lab' and ref['kind'] == 'artifact'
    assert library == [('POST', '/api/v1/artifacts')]
    monkeypatch.setattr(imports.SessionManager, 'get', AsyncMock(return_value=object()))
    for current in ('a', 'b', 'unlisted'):
        ctx = SimpleNamespace(session_id='fixture', ask=AsyncMock(return_value=True),
            extra=dict(tenant_id='lab', user_id=current, workspace_id='demo', __permission_ask__=lambda: True))
        params = {'service_id': 'lab'}
        result = asyncio.run(imports.ArtifactBrowseTool().execute(params, ctx))
        if current == 'unlisted':
            assert result.error and not result.output
            continue
        assert not result.error
        page = json.loads(result.output)
        assert page['service_name'] == 'Study · 共享文件库'
        assert page['entries'][0]['artifact_id'] == ref['artifact_id']
        content = asyncio.run(imports._download('lab', file.name, ref['artifact_id'], ctx.extra))
        assert content == file.read_bytes()
    assert library.count(('GET', '/api/v1/files')) == 2


def test_direct_directory_metadata_body_conflict_and_limit(ctx_home, library):
    source = ctx_home / 'inputs'
    (source / 'nest').mkdir(parents=True)
    raw = {'one.bin': b'X' * (5 * 1024**2), 'nest/two.txt': b'Y' * 40}
    for name, data in raw.items():
        (source / name).write_bytes(data)
    ref = asyncio.run(boundary._upload_directory(source, 'demo', service_id='lab'))
    assert ref['kind'] == 'artifact_bundle' and ref['service_id'] == 'lab'
    assert [verb for verb, path in library].count('PUT') == 2
    out = ctx_home / 'outputs'
    result = {'output_bundle': ref}
    only = transport.materialize_output_bundle(result, out, automatic=True)
    assert only['remote_catalog']['total_files'] == 2 and not only['files']
    assert not any(url.endswith('/content') for _, url in library)
    saved = transport.materialize_output_bundle(result, out, selected_paths=['nest/two.txt'], preserve_existing=True)
    assert saved['downloaded_count'] == 1
    assert sum(url.endswith('/content') for _, url in library) == 1
    from pathlib import Path
    item = Path(saved['files'][0]['path'])
    assert item.read_bytes() == raw['nest/two.txt']
    item.write_bytes(b'keep')
    all_files = transport.materialize_output_bundle(result, out, preserve_existing=True)
    assert all_files['total_files'] == 2 and item.read_bytes() == b'keep'
    assert {Path(entry['path']).read_bytes() for entry in all_files['files']} == set(raw.values())
    assert all((source / name).read_bytes() == body for name, body in raw.items())
    n = len(library)
    with pytest.raises(transport.ArtifactMaterializationError):
        transport.materialize_output_bundle(dict(ref, space_id='0'*64, version='f'*64), out)
    assert n == len(library)
