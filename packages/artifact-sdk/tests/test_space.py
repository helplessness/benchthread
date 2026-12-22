"""Personal HTTP contract. Loopback only; no app or MCP process required."""
import os
import secrets
import socket
import threading
import time
from contextlib import contextmanager

import httpx
import pytest
import uvicorn

from tcode_artifacts import ArtifactIO
from tcode_artifacts.personal_tokens import PersonalTokens
from tcode_artifacts.server import _personal_artifact_app
from tcode_artifacts.space import Problem, SEGMENT
from tcode_artifacts.transfers import describe


@contextmanager
def service(root, limit=4*SEGMENT):
    app = _personal_artifact_app(root, 'lab', limit, limit*3)
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        port = s.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level='error', ws='none'))
        thread = threading.Thread(target=server.run, kwargs={'sockets': [s]}, daemon=True)
        thread.start()
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.01)
        try:
            assert server.started
            yield lambda key: ArtifactIO(f'http://127.0.0.1:{port}', token=key, service_id='lab', services={})
        finally:
            server.should_exit = True
            thread.join(8)
            assert not thread.is_alive()


def test_sealed_inputs_held_per_user_and_grants_close_at_publication(tmp_path):
    root = tmp_path / 'files'
    auth = PersonalTokens(root)
    a, b = [auth.manage('issue', user) for user in ('a', 'b')]
    src = tmp_path / 'one.txt'
    src.write_text('A')
    with service(root) as io, io(a).space() as alice, io(b).space() as bob:
        first = alice.upload(src)
        src.write_text('B')
        other = bob.upload(src)
        assert alice.call('list')['entries'][0]['ref'] == first['ref']
        with pytest.raises(Problem):
            bob.stat(first['ref'])
        with pytest.raises(Problem):
            alice.call('read', ref=other['ref'], index=0, offset=0)
        with pytest.raises(Problem, match='name_conflict'):
            alice.upload(src)
        pinned = alice.upload(src, title='two.txt')
        params = dict(execution='run1', output=dict(name='result', kind='artifact_bundle', version='v1'))
        grant = io(a).delegate_job([first['ref']], **params)
        with pytest.raises(Problem, match='object_in_use'):
            alice.call('delete', ref=first['ref'])
        with io(grant['credential']).space() as work:
            with pytest.raises(Problem):
                work.call('list')
            with pytest.raises(Problem):
                work.stat(pinned['ref'])
            assert work.materialize(first['ref'], tmp_path / 'input').read_bytes() == b'A'
            folder = tmp_path / 'result'
            folder.mkdir()
            (folder / 'a').write_bytes(b'a')
            (folder / 'b').write_bytes(b'b')
            plan = describe(folder)
            pending = work.call('complete', manifest=plan)
            with pytest.raises(Problem, match='input_denied'):
                work.stat(first['ref'])
            assert alice.call('delete', ref=first['ref'])['state'] == 'deleted'
            receipt = work.send(folder, plan, pending['transfer'])
            with pytest.raises(Problem):
                work.call('seal', id=pending['publication'])
        assert io(a).delegate_job([pinned['ref']], execution='input-only', output=None)['state'] == 'reading'
        assert alice.call('job', id=grant['id'])['transfer'] == receipt
        assert alice.save_member(receipt['ref'], 1, tmp_path / 'b').read_bytes() == b'b'
        with pytest.raises(FileExistsError):
            alice.save_member(receipt['ref'], 0, src)
        assert src.read_bytes() == b'B'
        with pytest.raises(Problem):
            alice.stat(first['ref'])
    with service(root) as io, io(a).space() as alice:
        assert alice.call('job', id=grant['id'])['transfer'] == receipt


def test_restart_incomplete_checksum_collision_and_rotation(tmp_path):
    root = tmp_path / 'files'
    auth = PersonalTokens(root)
    token = auth.manage('issue', 'a')
    source = tmp_path / 'data'
    source.write_bytes(b'Z' * (SEGMENT+3))
    plan, tid = describe(source), secrets.token_hex(32)
    with service(root) as io, io(token).space() as space:
        space.call('reserve', id=tid, manifest=plan)
        space.call('part', id=tid, index=0, offset=0, chunk=b'Z'*SEGMENT)
        with pytest.raises(Problem, match='incomplete'):
            space.call('seal', id=tid)
        assert not space.call('list')['entries']
    with service(root) as io, io(token).space() as space:
        assert space.call('receipt', id=tid)['received'] == [SEGMENT]
        info = space.upload(source, transfer_id=tid)
        assert space.call('receipt', id=tid) == info
        assert space.upload(source, transfer_id=tid) == info
        with pytest.raises(Problem, match='manifest_changed'):
            space.upload(source, title='other', transfer_id=tid)
        source.write_bytes(b'x')
        invalid = describe(source, title='bad')
        other = secrets.token_hex(32)
        space.call('reserve', id=other, manifest=invalid)
        space.call('part', id=other, index=0, offset=0, chunk=b'y')
        assert space.call('seal', id=other)['state'] == 'quarantined'
        assert len(space.call('list')['entries']) == 1
        grant = io(token).delegate_job([info['ref']], execution='test')
        with io(grant['credential']).space() as worker:
            replacement = auth.manage('rotate', 'a')
            with pytest.raises(Problem):
                worker.stat(info['ref'])
            with io(replacement).space() as fresh, pytest.raises(Problem):
                fresh.call('rotate', id=grant['id'])


def test_quota_and_special_inputs(tmp_path):
    root = tmp_path / 'files'
    token = PersonalTokens(root).manage('issue', 'a')
    with service(root, limit=32) as io, io(token).space() as space:
        src = tmp_path / 'src'
        src.write_bytes(b'a'*32)
        for idx in range(3):
            space.call('reserve', id=secrets.token_hex(32), manifest=describe(src, title=f't{idx}'))
        with pytest.raises(Problem, match='quota'):
            space.upload(src)
        with pytest.raises(httpx.HTTPStatusError) as legacy:
            io(token).upload_file(src)
        assert legacy.value.response.status_code == 507
    if os.name == 'posix':
        os.link(src, tmp_path / 'hard')
        with pytest.raises(ValueError):
            describe(src)
        os.mkfifo(tmp_path / 'fifo')
        with pytest.raises(ValueError):
            describe(tmp_path / 'fifo')


def test_explicit_legacy_combined_grant_stays_scoped_and_dies_on_rotation(tmp_path):
    from tcode_artifacts.personal_tokens import request_identity
    root = tmp_path / 'classic'
    auth = PersonalTokens(root)
    key = auth.manage('issue', 'old')
    with service(root) as factory:
        client = factory(key)
        ref = client.request('POST', '/api/v1/artifacts', files={'file': ('test.txt', b'input')})['ref']
        with pytest.raises(PermissionError):
            client.delegate_job(root, [ref])
        binding = request_identity.set((auth.owner(key), key, client.url, 'lab'))
        try:
            credential = ArtifactIO().delegate_job(root, [ref])
            assert credential.startswith('job.')
        finally:
            request_identity.reset(binding)
        prior = factory(credential)
        assert prior.check_input(ref)['size'] == 5
        with pytest.raises(httpx.HTTPStatusError):
            prior.request('GET', '/api/v1/files')
        auth.manage('rotate', 'old')
        with pytest.raises(httpx.HTTPStatusError):
            prior.check_input(ref)
