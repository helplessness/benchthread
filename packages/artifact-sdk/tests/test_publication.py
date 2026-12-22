"""E75. The SDK and database are real. Only the counted computation is synthetic."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import httpx
import pytest

import tcode_artifacts
from tcode_artifacts.personal_tokens import PersonalTokens
from tcode_artifacts.space import Problem, SEGMENT
from test_space import service


def worker(folder, endpoint, job, publication, ref, *, bundle, fault, expected):
    args = dict(url=endpoint.url, name='results' if bundle else 'result.txt',
                job=job['id'], credential=job['credential'], publication=publication,
                ref=ref, fault=fault, bundle=bundle)
    path = Path(tcode_artifacts.__file__).resolve().parents[1]
    entry = Path(__file__).with_name('count_worker.py').read_text()
    # Do not pass the server's environment, home, key store or a user token.
    prefix = f'import sys; sys.path.insert(0, {str(path)!r})\n' if path.name == 'src' else ''
    env = {k: os.environ[k] for k in ('PATH', 'SYSTEMROOT', 'LANG') if k in os.environ}
    env.update(HOME=str(folder), USERPROFILE=str(folder), TMPDIR=str(folder))
    result = subprocess.run([sys.executable, '-IB', '-c', prefix + entry], cwd=folder, env=env,
                            input=json.dumps(args), capture_output=True, text=True, timeout=45)
    if result.returncode != expected:
        error = result.stderr.splitlines()[-1:] or ['unexpected exit']
        pytest.fail(f'count worker returned {result.returncode} instead of {expected}: {error[0][:100]}')
    assert not list(folder.rglob('users.sqlite3'))
    return [json.loads(line) for line in (folder/'events.jsonl').read_text().splitlines()]


class FailingReader(httpx.HTTPTransport):
    def __init__(self):
        super().__init__(trust_env=False)
        self.indices = []
        self.sizes = []
        self.fail = True

    def handle_request(self, request):
        if request.url.path.endswith('/read'):
            self.indices.append(json.loads(request.content)['index'])
            if self.fail and len(self.indices) > 1:
                raise httpx.ReadError('offline')
        received = super().handle_request(request)
        if request.url.path.endswith('/read'):
            self.sizes.append(int(received.headers['content-length']))
        return received


@pytest.mark.skipif(os.name == 'nt', reason='managed local delivery requires POSIX exclusive publication')
@pytest.mark.parametrize('fault', ['before', 'part', 'seal', 'download', 'revoke', 'unknown', 'missing'])
@pytest.mark.parametrize('bundle', [False, True], ids=['single', 'multi'])
def test_publication_crash_restart(tmp_path, fault, bundle):
    server, folder = tmp_path/'server', tmp_path/'worker'
    folder.mkdir()
    tokens = PersonalTokens(server)
    user = tokens.manage('issue', 'owner')
    src = tmp_path/'input.txt'
    src.write_bytes(b'input')
    kind = 'artifact_bundle' if bundle else 'artifact'
    output = dict(name='results' if bundle else 'result.txt', kind=kind, version='v1')
    crash = 'before' if fault in ('revoke', 'missing') else fault
    expected_publish = fault not in ('revoke', 'unknown', 'missing')
    with service(server) as io, io(user).space() as owner:
        initial = owner.upload(src)
        ref = initial['ref']
        job = io(user).delegate_job([ref], execution='counted', attempt=1, output=output)
        active = owner.call('job', id=job['id'])
        publication = active['publication']
        assert active['state'] == 'reading'
        def run(factory, action, code):
            return worker(folder, factory(user), job, publication, ref, bundle=bundle, fault=action, expected=code)
        events = run(io, crash, 0 if fault == 'download' else 73)
        status = owner.call('job', id=job['id'])
        if fault == 'part':
            credited = status['transfer']['received']
            assert credited == ([len(b'already checked'), 0] if bundle else [SEGMENT])
        if fault == 'revoke':
            assert owner.call('revoke', id=job['id'])['state'] == 'revoked'
        if fault == 'missing':
            (folder/output['name']).rename(folder/'held')
        if fault not in ('download', 'seal'):
            assert [entry['ref'] for entry in owner.call('list')['entries']] == [ref]
        assert len([r for r in events if r['kind'] == 'execute']) == 1
    # Both the storage process and the invocation of the counter are fresh.
    with service(server) as io, io(user).space() as owner:
        if fault != 'download':
            events = run(io, 'resume', 0 if expected_publish else 75 if fault == 'revoke' else 76)
        status = owner.call('job', id=job['id'])
        objects = [r for r in owner.call('list')['entries'] if r['ref'] != ref]
        assert len(objects) == int(expected_publish)
        if expected_publish:
            assert status['state'] == 'published' and objects[0]['ref'] == status['transfer']['ref']
            with io(job['credential']).space() as expired:
                with pytest.raises(Problem):
                    expired.call('part', id=publication, index=0, offset=0, chunk=b'changed')
                with pytest.raises(Problem):
                    expired.call('seal', id=publication)
                with pytest.raises(Problem):
                    expired.stat(ref)
            assert run(io, 'read-receipt', 0)[-1]['version'] == objects[0]['ref']['version']
        elif fault == 'revoke':
            with pytest.raises(Problem):
                owner.call('rotate', id=job['id'])
            assert owner.call('revoke', id=job['id'])['state'] == 'revoked'
        else:
            assert not objects
            assert run(io, 'retry', 76)[-1]['kind'] == 'unknown'
            owner.call('revoke', id=job['id'])
        download = FailingReader()
        if fault == 'download':
            from tcode_artifacts import ArtifactIO
            client = ArtifactIO(io(user).url, token=user, service_id='lab', services={}, transport=download)
            dest, selected = tmp_path/'chosen', int(bundle)
            target = objects[0]['ref']
            with client.space() as access:
                with pytest.raises(httpx.ReadError):
                    access.save_member(target, selected, dest)
                assert not dest.exists() and not list(tmp_path.glob('.artifact-*'))
                dest.write_bytes(b'my edits')
                with pytest.raises(FileExistsError):
                    access.save_member(target, selected, dest)
                download.fail = False
                received = access.save_member(target, selected, tmp_path/'new')
                assert dest.read_bytes() == b'my edits' and received.read_bytes() == b'r'*(SEGMENT+29)
                assert set(download.indices) == {selected}
                assert sum(download.sizes) == 2*SEGMENT + 29
        assert owner.call('job', id=job['id'])['publication'] == publication
    with closing(sqlite3.connect(folder/'execution.db')) as db:
        count, units, held = db.execute('SELECT count(*),sum(units),sum(held) FROM executions').fetchone()
        assert count == units == 1 and held == int(not expected_publish)
    with closing(sqlite3.connect(server/'.personal-files'/tokens.owner(user)/'artifacts.sqlite3')) as db:
        records = db.execute('SELECT state,size FROM space_transfers WHERE job=?', (job['id'],)).fetchall()
        assert len(records) == int(expected_publish)
        if records:
            assert records[0][0] == 'sealed'
            assert db.execute('SELECT count(*) FROM space_parts WHERE transfer=?',
                              (publication,)).fetchone()[0] == 1 + int(bundle)
        assert not db.execute('SELECT 1 FROM space_pins').fetchone()
    events = [json.loads(line) for line in (folder/'events.jsonl').read_text().splitlines()]
    writes = sum(x.get('bytes', 0) for x in events if x['kind'] == 'part')
    assert writes == (records[0][1] if records else 0)
    assert sum(x['kind'] == 'execute' for x in events) == 1
    assert sum(x['kind'] == 'seal' for x in events) == int(expected_publish)
    assert hashlib.sha256(src.read_bytes()).hexdigest() == initial['manifest']['files'][0]['sha256']
    print('E75 ' + json.dumps(dict(output=kind, fault=fault, executions=count, usage=units,
        publication=publication, published=len(objects), held=held, writes=writes,
        register_requests=sum(x['kind'] == 'complete' for x in events),
        receipts=sum(x['kind'] == 'job' for x in events), closed=True,
        downloads=sum(download.sizes), selected_indices=sorted(set(download.indices)))))
