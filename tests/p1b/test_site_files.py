"""Web and authenticated devices use the same private SDK objects."""
from __future__ import annotations

import hashlib
import json
import secrets

import pytest

from test_devices import Device

ROOT = '/api/v1/space/'


def operation(account, action, status=200, body=None, **data):
    headers = getattr(account, 'auth', None) or account.headers
    if body is not None:
        marker = '.'.join(str(data[k]) for k in ('binding', 'id', 'index', 'offset'))
        headers = {**headers, 'Content-Type': 'application/octet-stream', 'X-Artifact-Part': marker}
        response = account.client.post(ROOT + action, content=body, headers=headers)
    else:
        response = account.client.post(ROOT + action, json=data, headers=headers)
    assert response.status_code == status, (action, status, response.status_code, response.text[:150])
    if action == 'read' and status == 200:
        assert response.headers['content-disposition'].startswith('attachment;')
        assert response.headers['x-content-type-options'] == 'nosniff'
        return response.content
    return response.json()


def reserve(account, data, title='same.txt'):
    binding = operation(account, 'open')['binding']
    target = dict(binding=binding, id=secrets.token_hex(32))
    plan = dict(kind='artifact', name=title, files=[
        dict(relative_path=title, size=len(data), sha256=hashlib.sha256(data).hexdigest())])
    operation(account, 'reserve', **target, manifest=plan)
    return target


def upload(account, data, title='same.txt'):
    target = reserve(account, data, title)
    operation(account, 'part', body=data, **target, index=0, offset=0)
    return operation(account, 'seal', **target)['ref']


def test_no_file_requirement_for_chat_and_no_cookie_delegation(lab):
    who = lab.owner()
    operation(who, 'open', 404)
    assert who.get('auth/me')['user']['user_id'] == who.uid
    assert not (lab.root / '.tcode/site-files').exists()
    assert who.client.post(ROOT + 'open', json={}).status_code == 403
    operation(who, 'delegate', 403)


def test_conflict_lookup_uses_current_owner_and_sealed_file_only(sites):
    with sites(TCODE_SITE_FILES='lab') as s:
        owner = s.owner()
        owner.create('member@example.test')
        peer = s.web('member@example.test')
        binding = operation(owner, 'open')['binding']
        first = reserve(owner, b'not yet sealed', 'input.txt')
        upload(owner, b'different', 'other.txt')
        other = upload(peer, b'another account', 'input.txt')

        def matching():
            return operation(owner, 'list', binding=binding, name='INPUT.txt')

        assert matching() == {'entries': [], 'next': None}
        operation(owner, 'part', body=b'not yet sealed', **first, index=0, offset=0)
        original = operation(owner, 'seal', **first)['ref']
        assert [entry['ref'] for entry in matching()['entries']] == [original]
        operation(owner, 'list', 400, binding=binding, name='../input.txt')
        operation(owner, 'list', 400, binding=binding, name='input.txt', offset=1)
        operation(owner, 'delete', binding=binding, ref=original)
        assert not matching()['entries']
        assert operation(peer, 'list', name='input.txt',
                         binding=operation(peer, 'open')['binding'])['entries'][0]['ref'] == other


def test_same_name_two_accounts_and_device_only_reads_its_owner(sites):
    with sites(TCODE_SITE_FILES='lab') as s:
        a = s.owner()
        a.create('member@example.test')
        b = s.web('member@example.test')
        ra, rb = upload(a, b'owner'), upload(b, b'member')
        assert ra != rb
        for person, own, other, content in ((a, ra, rb, b'owner'), (b, rb, ra, b'member')):
            binding = operation(person, 'open')['binding']
            assert [x['ref'] for x in operation(person, 'list', binding=binding)['entries']] == [own]
            for action in ('stat', 'read', 'delete'):
                operation(person, action, 404, binding=binding, ref=other)
            assert operation(person, 'read', binding=binding, ref=own, index=0, offset=0) == content
        d = Device(s, a).connect()
        initial = operation(d, 'open')
        assert initial['binding'] != operation(a, 'open')['binding']
        d.adopt(d.refresh())
        assert operation(d, 'open') == initial
        assert operation(d, 'read', binding=initial['binding'], ref=ra, index=0, offset=0) == b'owner'
        operation(d, 'delete', binding=initial['binding'], ref=ra)
        operation(d, 'read', 404, binding=initial['binding'], ref=ra, index=0, offset=0)
        assert operation(b, 'read', binding=operation(b, 'open')['binding'], ref=rb, index=0, offset=0) == b'member'
        operation(d, 'delegate', 403)


@pytest.mark.parametrize('stop', [0, 1, 2])
def test_old_web_identity_cannot_continue_transfer(sites, stop):
    with sites(TCODE_SITE_FILES='lab') as s:
        browser = s.owner()
        newer = browser.call('tenants', tenant_id='second', name='Second')['tenant']['tenant_id']
        before = upload(browser, b'v1')
        tx = reserve(browser, b'abc', 'pending.txt')
        for offset, chunk in [(0, b'a'), (1, b'bc')][:stop]:
            operation(browser, 'part', **tx, index=0, offset=offset, body=chunk)
        prior = browser.headers
        original = browser.tid
        browser.switch(newer)
        assert browser.client.post(ROOT + 'seal', headers=prior, json=tx).status_code == 409
        operation(browser, 'part', 409, **tx, index=0, offset=stop, body=b'y')
        operation(browser, 'seal', 409, **tx)
        assert operation(browser, 'list', binding=operation(browser, 'open')['binding'])['entries'] == []
        browser.switch(original)
        binding = operation(browser, 'open')['binding']
        assert [x['ref'] for x in operation(browser, 'list', binding=binding)['entries']] == [before]
        assert operation(browser, 'read', binding=binding, ref=before, index=0, offset=0) == b'v1'


def test_policy_rechecked_between_parts_and_after_regrant(sites, tmp_path):
    policy = tmp_path / 'members.json'
    with sites(TCODE_SITE_FILES='lab', TCODE_SITE_FILE_POLICY=str(policy)) as s:
        a = s.owner()
        def update(mode, revision):
            policy.write_text(json.dumps({a.tid: {a.uid: {'access': mode, 'revision': str(revision)}}}))
            return operation(a, 'open')['binding']
        original = update('owner', 1)
        ref = upload(a, b'secret')
        assert operation(a, 'read', binding=original, ref=ref, index=0, offset=0) == b'secret'
        summary = update('list', 2)
        assert operation(a, 'stat', binding=summary, ref=ref)['size'] == 6
        operation(a, 'read', 403, binding=summary, ref=ref, index=0, offset=0)
        operation(a, 'read', 403, binding=original, ref=ref, index=0, offset=0)
        revision = update('owner', 3)
        operation(a, 'read', 409, binding=original, ref=ref, index=0, offset=0)
        assert operation(a, 'read', binding=revision, ref=ref, index=0, offset=0) == b'secret'


def test_studio_reopen_recovers_transfer_on_same_device_only(sites):
    from types import SimpleNamespace
    from test_workspace_page import signed_in, page, context

    def window(device):
        return SimpleNamespace(client=device.client, headers=context(device, page(device)))

    with sites(TCODE_SITE_FILES='lab') as s:
        owner = s.owner()
        device, other = signed_in(s, owner), signed_in(s, owner)
        first = window(device)
        info = reserve(first, b'1234')
        operation(first, 'part', **info, body=b'12', index=0, offset=0)
        reopened = window(device)
        assert reopened.headers['X-TCode-Studio'] != first.headers['X-TCode-Studio']
        assert operation(reopened, 'open')['binding'] == info['binding']
        assert operation(reopened, 'receipt', **info)['received'] == [2]
        foreign = window(other)
        foreign_binding = operation(foreign, 'open')['binding']
        assert foreign_binding != info['binding']
        operation(foreign, 'receipt', 403, binding=foreign_binding, id=info['id'])
        operation(reopened, 'part', **info, body=b'34', index=0, offset=2)
        ref = operation(reopened, 'seal', **info)['ref']
        assert operation(reopened, 'read', binding=info['binding'], ref=ref, index=0, offset=0) == b'1234'
        owner.call('devices/' + device.device, 'DELETE')
        operation(reopened, 'receipt', 401, **info)


def test_two_devices_reconnect_and_revoke_only_one(sites):
    import concurrent.futures
    with sites(TCODE_SITE_FILES='lab') as s:
        a = s.owner()
        d1, d2 = (Device(s, a).connect() for _ in range(2))
        first = b'0'*(512*1024)
        values = (first + b'one', first + b'two')

        def start(d, value, title):
            info = reserve(d, value, title)
            operation(d, 'part', **info, body=first, index=0, offset=0)
            return info
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            tasks = [pool.submit(start, d, val, f'part{idx}.txt')
                     for idx, (d, val) in enumerate(zip([d1, d2], values))]
            x, y = (t.result(timeout=15) for t in tasks)
        operation(d2, 'receipt', 403, binding=y['binding'], id=x['id'])
        a.call('devices/' + d1.device, 'DELETE')
        operation(d1, 'part', 401, **x, body=b'one', index=0, offset=len(first))
        operation(d1, 'seal', 401, **x)
        d2.adopt(d2.refresh())
        assert operation(d2, 'receipt', **y)['received'] == [len(first)]
        operation(d2, 'part', **y, body=b'two', index=0, offset=len(first))
        ref = operation(d2, 'seal', **y)['ref']
        assert operation(d2, 'seal', **y)['ref'] == ref
        assert [r['name'] for r in operation(d2, 'list', binding=y['binding'])['entries']] == ['part1.txt']
        assert operation(d2, 'read', binding=y['binding'], ref=ref, index=0, offset=len(first)) == b'two'


def test_identical_object_ids_across_sites_restart_and_auth_boundary(sites, monkeypatch):
    import uuid
    from tcode_agent.artifact_sdk import sdk
    sdk()
    from tcode_artifacts import space_store
    monkeypatch.setattr(space_store, 'uuid4', lambda: uuid.UUID(int=655))
    with sites('s1', TCODE_SITE_FILES='lab') as s:
        first = s.owner()
        d = Device(s, first).connect()
        one = upload(first, b'one')
        binding = operation(d, 'open')['binding']
    with sites('s2', TCODE_SITE_FILES='lab') as s:
        second = s.owner()
        two = upload(second, b'two')
        assert one['artifact_id'] == two['artifact_id'] and one['service_id'] == two['service_id']
        assert one['space_id'] != two['space_id'] and one['version'] != two['version']
        here = operation(second, 'open')['binding']
        operation(second, 'read', 404, ref=one, binding=here, index=0, offset=0)
        operation(second, 'read', 409, ref=two, binding=binding, index=0, offset=0)
        assert operation(second, 'read', binding=here, ref=two, index=0, offset=0) == b'two'
    with sites('s1', TCODE_SITE_FILES='lab') as s:
        again = s.owner()
        new = operation(again, 'open')['binding']
        operation(again, 'delete', 404, binding=new, ref=two)
        assert operation(again, 'read', binding=new, ref=one, index=0, offset=0) == b'one'


def test_site_worker_and_same_station_pinned_handoff(sites, tmp_path):
    from types import SimpleNamespace
    from tcode_agent.server import site_files, site_identity
    from tcode_agent.artifact_delivery import manifest_only, use_at_site
    from tcode_agent.runtime.remote_recovery import _materialize_recovery_outputs
    from tcode_agent.runtime.shared_tracker import remote_task_needs_recovery
    with sites(TCODE_SITE_FILES='lab') as s:
        web = s.owner()
        ref = upload(web, b'input')
        principal = site_identity.identify(web.client.cookies[site_identity.COOKIE])
        access = site_files.local_task(principal)
        params = dict(binding=access.binding, inputs=[ref], execution='synthetic', attempt=1,
                      output={'kind': 'artifact', 'name': 'summary.txt', 'version': 'v1'})
        job = access.invoke('delegate', params)
        worker = SimpleNamespace(client=s.client(), headers={'X-Artifact-Token': job['credential']})
        bound = operation(worker, 'open')['binding']
        assert operation(worker, 'read', binding=bound, ref=ref, index=0, offset=0) == b'input'
        operation(worker, 'list', 403, binding=bound)
        operation(web, 'delete', 409, binding=access.binding, ref=ref)
        data = b'output'
        plan = {'kind': 'artifact', 'name': 'summary.txt', 'files': [
            {'relative_path': 'summary.txt', 'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()}]}
        completed = operation(worker, 'complete', manifest=plan, binding=bound)
        tid = completed['publication']
        operation(worker, 'read', 403, binding=bound, ref=ref, index=0, offset=0)
        operation(worker, 'part', id=tid, index=0, offset=0, binding=bound, body=data)
        receipt = operation(worker, 'seal', id=tid, binding=bound)
        operation(worker, 'part', 403, id=tid, index=0, offset=0, binding=bound, body=data)
        delivery = site_files.published_output(principal, job['id'])
        assert use_at_site(delivery, access) == receipt['ref']
        task = {'status': 'completed', 'workspace': {'site_delivery': json.loads(json.dumps(delivery))},
                'job_ref': {'job_id': 'synthetic'}}
        destination = tmp_path/'not-created'
        for _ in range(3):
            patch = _materialize_recovery_outputs({}, task, str(destination))
            assert patch == manifest_only(delivery) and not destination.exists()
            assert patch['transfer_state'] == 'catalog' and not patch['artifacts'] and not patch['output_root']
            task['workspace'].update(patch)
            assert not remote_task_needs_recovery(task, 0)
        with pytest.raises(Exception, match='wrong_site'):
            manifest_only(dict(delivery, tenant='other'))
        operation(web, 'delete', binding=access.binding, ref=receipt['ref'])
        with pytest.raises(Exception):
            use_at_site(delivery, access)


def test_u3_real_shutdown_offline_inventory_and_restored_site(sites, monkeypatch):
    from tcode_agent.maintenance.guard import Control
    from tcode_agent.maintenance.relocate import move
    from tcode_agent.maintenance.snapshot import _files, capture, inspect_snapshot, verified
    from tcode_agent.maintenance.paths import Blocked

    with sites(TCODE_SITE_FILES='lab') as s:
        root, restored = s.root, s.home / 'restored'
        a = s.owner()
        a.create('b@example.test')
        b = s.web('b@example.test')
        device = Device(s, a).connect()
        ra, rb = upload(a, b'first'), upload(b, b'second')
        key = operation(a, 'open')['binding']
        obsolete = upload(a, b'obsolete', 'other.bin')
        operation(a, 'delete', binding=key, ref=obsolete)
        block = b'k' * (512 * 1024)
        pending = reserve(device, block + b'z', 'waiting.bin')
        operation(device, 'part', **pending, body=block, index=0, offset=0)
        a.call('devices/' + device.device, 'DELETE')

    monkeypatch.setenv('TCODE_SITE_ORIGIN', s.origin)
    monkeypatch.setenv('TCODE_SITE_FILES', 'lab')
    original = _files(root)
    with Control(root).hold() as control:
        sid = capture(control, freeze=False)
        snap, _ = verified(control, sid)
        before = _files(snap)
        audit = inspect_snapshot(control, sid)
        assert not audit['issues'], audit['issues']
        counts = audit['counts']
        assert counts['site_file_owners'] == counts['file_transfers_sealed'] == 2
        assert counts['file_transfers_receiving'] == counts['file_transfers_deleted'] == 1
        assert counts['retained_artifact_files'] == 2
        assert before == _files(snap) and original == _files(root)
        monkeypatch.setenv('TCODE_SITE_FILES', 'other')
        with pytest.raises(Blocked, match='move_unverified_storage'):
            move(control, restored, 'wrong', web=True)
        assert not restored.exists()
        monkeypatch.setenv('TCODE_SITE_FILES', 'lab')
        move(control, restored, 'file-u3', web=True)
        assert before == _files(snap) and original == _files(root)
    with pytest.raises(Blocked):
        with sites(TCODE_SITE_FILES='lab'):
            pytest.fail('retired root reopened')
    for _ in range(2):
        with sites(root=restored, TCODE_SITE_FILES='lab') as live:
            owner = live.owner()
            device.client = live.client()
            operation(device, 'open', 401)
            for account, ref, body in ((owner, ra, b'first'), (live.web('b@example.test'), rb, b'second')):
                current = operation(account, 'open')['binding']
                refs = [r['ref'] for r in operation(account, 'list', binding=current)['entries']]
                assert refs == [ref]
                assert operation(account, 'read', ref=ref, binding=current, index=0, offset=0) == body
                operation(account, 'read', 404, ref=obsolete, binding=current, index=0, offset=0)
            operation(owner, 'seal', 409, **pending)
    assert original == _files(root)


def test_revocation_ends_read_stream_even_after_configuration_is_restored(sites, tmp_path):
    policy = tmp_path / 'rights.json'
    with sites(TCODE_SITE_FILES='lab', TCODE_SITE_FILE_POLICY=str(policy)) as s:
        user = s.owner()
        def rights(role):
            policy.write_text(json.dumps({user.tid: {user.uid: dict(revision='same', access=role)}}))
        rights('owner')
        first = b'x' * (512 * 1024)
        target = reserve(user, first + b'END')
        for offset, block in ((0, first), (len(first), b'END')):
            operation(user, 'part', body=block, offset=offset, index=0, **target)
        ref = operation(user, 'seal', **target)['ref']
        device = Device(s, user).connect()
        bound = operation(device, 'open')['binding']
        request = dict(binding=bound, ref=ref, index=0)
        assert operation(device, 'read', offset=0, **request) == first
        rights('list')
        for account in (device, user):
            summary = operation(account, 'open')['binding']
            assert operation(account, 'stat', binding=summary, ref=ref)['size'] == len(first) + 3
            operation(account, 'read', 403, binding=summary, ref=ref, index=0, offset=len(first))
            operation(account, 'verify', 403, binding=summary, ref=ref)
        operation(device, 'read', 403, offset=len(first), **request)
        device.adopt(device.refresh())
        operation(device, 'read', 403, offset=len(first), **request)
        rights('owner')
        operation(device, 'read', 409, offset=len(first), **request)
        new = operation(device, 'open')['binding']
        assert new != bound
        assert operation(device, 'read', binding=new, ref=ref, index=0, offset=len(first)) == b'END'
        policy.unlink()
        operation(device, 'open', 503)
        rights('owner')
        operation(device, 'verify', 409, binding=new, ref=ref)
