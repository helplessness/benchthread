"""Use the real SDK, the same guards as HTTP, and a completely separate exchange root."""
from contextlib import ExitStack

import httpx
import pytest
from starlette.testclient import TestClient

from tcode_artifacts import ArtifactIO
from tcode_artifacts.exchange import Exchange
from tcode_artifacts.personal_tokens import PersonalTokens
from tcode_artifacts.space import SEGMENT, Problem
from tcode_artifacts.space_http import Repository, personal_access, respond
from tcode_artifacts.transfers import describe


@pytest.fixture
def link(tmp_path):
    root = tmp_path / 'objects'
    root.mkdir(mode=0o700)
    workers = PersonalTokens(root)
    repo = Repository(root, 'files', 4 * SEGMENT, 40 * SEGMENT, personal=True)
    shared = tmp_path / 'exchange'
    shared.mkdir(mode=0o700)
    mount = Exchange('files', 'disk', shared)
    operations = []

    async def api(scope, receive, send):
        from starlette.requests import Request
        req = Request(scope, receive)
        token = req.headers['x-artifact-token']
        op = req.url.path.rsplit('/', 1)[1]
        operations.append(op)
        response = await respond(req, op, lambda: personal_access(repo, workers, token), exchange=mount)
        await response(scope, receive, send)

    client = TestClient(api)
    with ExitStack() as stack:
        def forward(request):
            reply = client.post(str(request.url), headers=dict(request.headers), content=request.content)
            return httpx.Response(reply.status_code, headers=dict(reply.headers), content=reply.content)
        def connect(key, exchange=None):
            io = ArtifactIO('http://127.0.0.1:8765', service_id='files', token=key, services={},
                            transport=httpx.MockTransport(forward))
            return stack.enter_context(io.space(exchange=exchange))

        user = connect(workers.manage('issue', 'user'))
        path = tmp_path / 'data'
        path.write_bytes(b'a' * (SEGMENT + 17))
        ref = user.upload(path)['ref']

        def start(label, exchange=mount):
            lease = user.call('delegate', inputs=[ref], output=dict(kind='artifact', name=label, version='1'),
                              execution=label, attempt=1)
            return connect(lease['credential'], exchange)
        yield mount, user, ref, start, path, operations


def test_alternating_paths_same_source_same_manifest(link, tmp_path):
    mount, _, ref, start, source, ops = link
    a, b = start('shared'), start('remote', None)
    ops.clear()
    assert a.stat(ref) == b.stat(ref)
    a.materialize(ref, tmp_path / 'local')
    assert 'read' not in ops and ops.count('exchange') == 2
    b.materialize(ref, tmp_path / 'remote')
    assert ops.count('read') == 2
    ops.clear()
    actual = a.publish(source, describe(source, title='shared'))
    assert not set(ops) & {'read', 'part'} and ops.count('exchange') == 2
    remote = b.publish(source, describe(source, title='remote'))
    assert ops.count('part') == 2
    assert (tmp_path / 'local').read_bytes() == (tmp_path / 'remote').read_bytes() == source.read_bytes()
    assert actual['manifest']['files'][0]['sha256'] == remote['manifest']['files'][0]['sha256']
    assert a.traffic['shared'] == b.traffic['http'] == {'read': SEGMENT+17, 'part': SEGMENT+17}
    assert a.traffic['http'] == b.traffic['shared'] == {'read': 0, 'part': 0}
    assert not list(mount.root.iterdir())


def test_missing_mount_checks_current_permission_and_existing_offset(link, tmp_path, monkeypatch):
    mount, user, ref, start, source, ops = link
    a, b, c = [start(name) for name in ('gap', 'revoked', 'ack')]
    mount.root.rmdir()
    assert a.materialize(ref, tmp_path / 'recovered').read_bytes() == source.read_bytes()
    assert a.fallback == 'exchange_unavailable'
    user.call('revoke', id=b.call('job')['id'])
    ops.clear()
    with pytest.raises(Problem):
        b.call('read', ref=ref, index=0, offset=0)
    assert 'read' not in ops
    mount.root.mkdir(mode=0o700)
    original = Exchange.transfer
    def lost(self, *args):
        original(self, *args)
        raise Problem(503, 'exchange_unavailable')
    monkeypatch.setattr(Exchange, 'transfer', lost)
    c.publish(source, describe(source, title='ack'))
    assert ops.count('part') == 1 and c.traffic['http']['part'] == 17
    assert c.traffic['shared']['part'] == SEGMENT and not list(mount.root.iterdir())


def test_untrusted_path_bad_token_and_wrong_scope_never_downgrade(link, tmp_path):
    mount, user, ref, start, _, ops = link
    a = start('one')
    with pytest.raises(Problem):
        start('wrong', Exchange('other', 'disk', mount.root))
    other = start('other')
    other.call('revoke')
    ops.clear()
    with pytest.raises(Problem):
        other.call('read', ref=ref, index=0, offset=0)
    with pytest.raises(Problem):
        a.call('read', ref={**ref, 'space_id': 'b' * 64}, index=0, offset=0)
    with pytest.raises(Problem):
        a._request('exchange', dict(nonce='../bad', op='read', storage='disk',
                                    params=dict(ref=ref, index=0, offset=0, binding=a.binding)))
    mount.root.chmod(0o755)
    with pytest.raises(Problem, match='unsafe_exchange'):
        a.call('read', ref=ref, index=0, offset=0)
    mount.root.rmdir()
    mount.root.symlink_to(tmp_path)
    with pytest.raises(Problem):
        a.call('read', ref=ref, index=0, offset=0)
    assert 'read' not in ops and 'part' not in ops and a.fallback is None

@pytest.mark.parametrize('shared', [True, False])
def test_ticket_renewal_reuses_authorization_and_closes_after_withdrawal(link, tmp_path, shared):
    import time
    mount, user, ref, start, source, ops = link
    client = start('slow', mount if shared else None)
    grant = client.call('job')['id']
    before = client.binding, client.scope, client.service
    count = []

    def renew():
        count.append(True)
        return user.call('rotate', id=grant)

    def due():
        client._renew_before(dict(id=grant, expires=int(time.time()) + 4), renew)

    original = client.io.token
    due()
    assert client.materialize(ref, tmp_path / 'copy').read_bytes() == source.read_bytes()
    assert count == [True] and client.io.token != original
    assert client.call('job')['id'] == grant
    assert (client.binding, client.scope, client.service) == before
    assert bool(client.exchange) is shared
    client2 = start('second', mount if shared else None)
    other = client2.call('job')['id']
    client2._renew_before(dict(id=other, expires=int(time.time())+5), lambda: user.call('rotate', id=grant))
    with pytest.raises(Problem, match='wrong_grant'):
        client2.stat(ref)
    user.call('revoke', id=grant)
    due()
    ops.clear()
    with pytest.raises(Problem):
        client.stat(ref)
    assert ops == ['rotate'] and count == [True, True]
