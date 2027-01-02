"""Web and authenticated devices use the same private SDK objects."""
from __future__ import annotations

import hashlib
import json
import secrets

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
