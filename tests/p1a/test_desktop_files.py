"""Exercise P3 decisions against the public SDK with isolated, managed workspaces."""
import asyncio
import base64
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException, Response

from test_drafts import page
from tcode_agent.server import desktop_files as files


@pytest.fixture
def local(home, desktop, monkeypatch):
    with desktop() as (root, owner, _):
        yield managed_files(home, root, owner, monkeypatch)


def managed_files(home, root, owner, monkeypatch, *, station=None):
    files.sdk()
    from tcode_artifacts.space import parse_header, SEGMENT, fingerprint
    from tcode_artifacts.space_http import Repository
    from tcode_artifacts.space_access import Access

    storage = Repository(home/'store', 'lab', 8*SEGMENT, 16*SEGMENT)
    store = storage.store('a'*64)
    scope = fingerprint('https://s1.test', 'instance', 'lab', 'user', 'lab')
    access = Access(store, scope=scope, channel='browser', authority='f'*64, check=lambda: None)
    controller = SimpleNamespace(root=root, owner=owner, events=[], step=lambda _: None, access=access,
                                 base=files.Project.get(owner).directory, segment=SEGMENT, received=0)
    target = station or dict(site='lab', binding='b'*64)
    binding = target['binding']
    previous = files.site.call
    request = page(owner)
    request.scope['app'] = FastAPI()

    async def connected():
        return False
    request.is_disconnected = connected

    async def relay(action, *, target, op, body, fragment=''):
        assert action == 'file' and target['binding'] == binding
        controller.events.append(op)
        if op == 'part':
            data = access.invoke(op, parse_header(fragment), base64.b64decode(body))
        else:
            data = access.invoke(op, body)
        if op == 'read':
            controller.received += len(data)
        controller.step(op)
        if op == 'read' and getattr(controller, 'during_download', None):
            await controller.during_download()
        if op == 'read':
            return {'data': base64.b64encode(data).decode()}
        return data
    async def route(action, **kwargs):
        if action == 'file' or not station:
            return await relay(action, **kwargs)
        return await previous(action, **kwargs)
    monkeypatch.setattr(files.site, 'call', route)

    def call(action, **params):
        a = files.Action(action=action, workspace_id='demo', target=target,
                         channel=access.binding, **params)
        return asyncio.run(files.desktop_space(request, a, Response()))
    controller.call = call
    controller.window = request
    return controller


def test_review_cancel_recheck_and_no_replace(local):
    call = local.call
    src = local.base / 'report.txt'
    src.write_bytes(b'a' * (local.segment+12))
    ticket = call('upload', file=src.name)['ticket']
    call('cancel', ticket=ticket)
    with pytest.raises(HTTPException):
        call('confirm', ticket=ticket)
    ticket = call('upload', file=src.name)['ticket']
    src.write_text('second')
    with pytest.raises(HTTPException):
        call('confirm', ticket=ticket)
    assert 'part' not in local.events and not call('list')['entries']
    ticket = call('upload', file=src.name)['ticket']
    ref = call('confirm', ticket=ticket)['ref']
    assert call('stat', ref=ref)['size'] == 6
    with pytest.raises(HTTPException):
        call('confirm', ticket=ticket)
    assert len(call('list')['entries']) == 1 and 'read' not in local.events
    dest = local.base / 'upload' / src.name
    ticket = call('save', ref=ref)['ticket']
    dest.parent.mkdir(exist_ok=True)
    dest.write_text('mine')
    with pytest.raises(HTTPException):
        call('confirm', ticket=ticket)
    assert dest.read_text() == 'mine' and 'read' not in local.events
    ticket = call('save', ref=ref, label='other.txt')['ticket']
    call('confirm', ticket=ticket)
    assert (dest.parent/'other.txt').read_text() == 'second'
    call('confirm', ticket=call('delete', ref=ref)['ticket'])
    assert not call('list')['entries'] and src.read_text() == 'second' and dest.read_text() == 'mine'
    assert call('confirm', ticket=call('upload', file=src.name)['ticket'])['ref'] != ref
    local.window.scope['headers'].pop()
    with pytest.raises(HTTPException):
        call('open')


def test_interrupted_transfer_reuses_original_id(local):
    source = local.base/'probe.bin'
    source.write_bytes(b'a' * (local.segment*2 + 1024))
    call = local.call

    def lose(event):
        if event == 'part':
            raise files.site.InferenceError('unavailable')
    local.step = lose
    with pytest.raises(HTTPException):
        call('confirm', ticket=call('upload', file=source.name)['ticket'])
    assert not call('list')['entries']
    local.step = lambda _: None
    ref = call('confirm', ticket=call('upload', file=source.name)['ticket'])['ref']
    assert local.events.count('part') == 3
    assert len(call('list')['entries']) == 1
    local.step = lambda op: setattr(local.access, 'binding', 'd'*64) if op == 'read' else None
    with pytest.raises(HTTPException) as denied:
        call('confirm', ticket=call('save', ref=ref)['ticket'])
    assert denied.value.status_code == 409
    assert local.events.count('read') == 2 and local.received == local.segment
    assert not (local.base/'upload'/source.name).exists()
