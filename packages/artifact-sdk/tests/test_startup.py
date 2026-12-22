"""A normal open cannot stand in for an offline reconciliation."""
import hashlib
import io
import os
import shutil
import sqlite3
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from tcode_artifacts.server import _Store, _personal_artifact_app
from tcode_artifacts.personal_tokens import PersonalTokens


def snapshot(root):
    return {str(p.relative_to(root)): (p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest())
            for p in root.rglob('*') if p.is_file()}


def test_unindexed_files_and_missing_identity_are_not_repaired_on_open(tmp_path):
    store = _Store(tmp_path, 'lab', 512, 8192)
    store.upload(io.BytesIO(b'abc'), 'sample')
    orphan = tmp_path / ('art-' + 'a' * 32)
    orphan.write_bytes(b'preserve')
    before = snapshot(tmp_path)
    with pytest.raises(ValueError):
        _Store(tmp_path, 'lab', 512, 8192)
    assert before == snapshot(tmp_path)
    orphan.unlink()
    with closing(sqlite3.connect(store.db)) as db, db:
        db.execute('DELETE FROM identity')
    before = snapshot(tmp_path)
    with pytest.raises(ValueError):
        _Store(tmp_path, None, 512, 8192)
    assert before == snapshot(tmp_path)


@pytest.mark.parametrize('fault', ['identity', 'tokens', 'stale', 'copy', 'temporary', 'missing', 'replaced'])
def test_two_people_startup_and_first_open(tmp_path, fault):
    if fault == 'copy' and os.name != 'posix':
        pytest.skip('named mirror is POSIX only')
    root = tmp_path / 'service'
    tokens = PersonalTokens(root)
    a, b = (tokens.manage('issue', name) for name in ['a', 'b'])
    def start():
        return TestClient(_personal_artifact_app(root, 'lab', 512, 8192))
    def h(key):
        return {'X-Artifact-Token': key}
    client = start()
    owner = root / '.personal-files' / tokens.owner(b)
    for key in (a, b):
        assert client.put('/api/v1/files/by-path?path=one.txt', headers=h(key),
                          files={'file': ('one.txt', key[:3].encode())}).status_code == 201
    db = owner / 'artifacts.sqlite3'
    backup = tmp_path / 'before'
    shutil.copy2(db, backup)
    assert client.post('/api/v1/artifacts', headers=h(b), files={'file': ('two.txt', b'2')}).is_success
    if fault in ('identity', 'tokens'):
        (tokens.db if fault == 'tokens' else root / '.personal-service/artifacts.sqlite3').unlink()
        before = snapshot(root)
        with pytest.raises(ValueError):
            start()
        assert snapshot(root) == before
        return
    if fault == 'stale':
        shutil.copy2(backup, db)
    if fault == 'copy':
        copy = owner / 'files/one.txt'
        copy.chmod(0o600)
        copy.write_text('changed')
    if fault == 'temporary':
        (owner / '.upload-unknown').write_bytes(b'private')
    if fault == 'missing':
        db.unlink()
    if fault == 'replaced':
        db.unlink()
        shutil.copy2(root / '.personal-files' / tokens.owner(a) / 'artifacts.sqlite3', db)
    before = snapshot(owner)
    for _ in range(2):
        client = start()
        assert client.get('/api/v1/files', headers=h(a)).status_code == 200
        assert client.get('/api/v1/files', headers=h(b)).status_code == 503
        assert snapshot(owner) == before


def test_v1_revoke_stops_next_body_and_reopening(tmp_path):
    """Revoke just after ASGI accepts the first chunk, before another can be sent."""
    root = tmp_path / 'service'
    auth = PersonalTokens(root)
    key = auth.manage('issue', 'alice')
    headers = {'X-Artifact-Token': key}
    app = _personal_artifact_app(root, 'lab', 1024**2, 4 * 1024**2)
    body = b'A' * (600 * 1024)
    received = []

    async def metered(scope, receive, send):
        async def intercept(msg):
            nonlocal key
            if msg['type'] == 'http.response.body' and msg.get('body'):
                received.append(len(msg['body']))
                if len(received) == 1:
                    key = auth.manage('rotate', 'alice')
            await send(msg)
        await app(scope, receive, intercept)

    client = TestClient(app)
    row = client.post('/api/v1/artifacts', headers=headers, files={'file': ('one.bin', body)}).json()
    url = '/api/v1/artifacts/' + row['artifact_id'] + '/content'
    with pytest.raises(ConnectionAbortedError):
        TestClient(metered).get(url, headers=headers)
    assert len(received) == 1 and 0 < received[0] <= 512 * 1024
    assert client.get(url, headers=headers).status_code == 401
    assert client.get(url, headers={'X-Artifact-Token': key}).content == body


def test_repeated_cold_open_preserves_revoked_owner_and_original_service(tmp_path, monkeypatch):
    root = tmp_path / 'personal'
    auth = PersonalTokens(root)
    original = [auth.manage('issue', who) for who in ('owner', 'revoked', 'later')]
    start = lambda: TestClient(_personal_artifact_app(root, 'lab', 4096, 8192))
    client = start()
    paths = []
    for i, key in enumerate(original):
        row = client.post('/api/v1/artifacts', headers={'X-Artifact-Token': key},
                          files={'file': ('same.bin', bytes([i]))}).json()
        paths.append('/api/v1/artifacts/' + row['artifact_id'] + '/content')
    auth.manage('revoke', 'revoked')
    mirror = tmp_path / 'restore'
    shutil.copytree(root, mirror)
    before = snapshot(mirror)
    monkeypatch.setattr(PersonalTokens, 'manage', lambda *_: pytest.fail('unexpected credential issue'))
    root = mirror
    for _ in range(2):
        client = start()
        for i in (0, 2, 1):
            headers = {'X-Artifact-Token': original[i]}
            r = client.get(paths[i], headers=headers)
            if i == 1:
                assert r.status_code == 401
            else:
                assert r.content == bytes([i]) and r.status_code == 200
                assert client.get(paths[1], headers=headers).status_code == 404
    assert snapshot(mirror) == before
