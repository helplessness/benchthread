"""Exercise P3 decisions against the public SDK with isolated, managed workspaces."""
import asyncio
import base64
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException, Response

from test_drafts import page
from tcode_agent.server import desktop_files as files, project_roots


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


def test_repeat_save_requires_same_delivered_member_destination_and_unchanged_bytes(local):
    call = local.call
    src = local.base / 'data.txt'
    src.write_bytes(b'original')
    ref = call('confirm', ticket=call('upload', file=src.name)['ticket'])['ref']
    existing = local.base / 'upload' / src.name
    existing.parent.mkdir(exist_ok=True)
    existing.write_bytes(src.read_bytes())
    with pytest.raises(HTTPException, match="另存"):
        call('save', ref=ref)  # a same-name local file has no receipt
    target = existing.with_name('fresh.txt')
    first = call('save', ref=ref, label=target.name)
    assert first['reuse'] is False
    assert call('confirm', ticket=first['ticket'])['state'] == 'delivered'
    identity = target.stat()
    before = local.received
    repeat = call('save', ref=ref, label=target.name)
    assert repeat['reuse'] is True
    confirmed = call('confirm', ticket=repeat['ticket'])
    assert confirmed['reused'] and confirmed['ref'] == ref
    assert local.received == before == len(src.read_bytes())
    assert (target.stat().st_ino, target.stat().st_mtime_ns) == (identity.st_ino, identity.st_mtime_ns)
    stale = call('save', ref=ref, label=target.name)
    target.write_bytes(b'modified')
    with pytest.raises(HTTPException, match="重新核对"):
        call('confirm', ticket=stale['ticket'])
    with pytest.raises(HTTPException, match="另存"):
        call('save', ref=ref, label=target.name)
    assert local.received == before and target.read_bytes() == b'modified'
    target.write_bytes(src.read_bytes())
    stale = call('save', ref=ref, label=target.name)
    call('confirm', ticket=call('delete', ref=ref)['ticket'])
    with pytest.raises(HTTPException):
        call('confirm', ticket=stale['ticket'])
    replacement = call('confirm', ticket=call('upload', file=src.name)['ticket'])['ref']
    with pytest.raises(HTTPException, match="另存"):
        call('save', ref=replacement, label=target.name)
    assert local.received == before and target.read_bytes() == b'original'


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


@pytest.mark.parametrize('event', ['part', 'read', 'verify'])
@pytest.mark.parametrize('detach', [True, False])
def test_local_grant_changed_in_flight(local, home, event, detach):
    first, second = home/'first', home/'second'
    first.mkdir()
    second.mkdir()
    project_roots.attach(local.root, local.owner, str(first), 'rw', primary=True)
    project_roots.attach(local.root, local.owner, str(second), 'rw')
    src = first/'source.bin'
    original = b'p'*(local.segment+20)
    src.write_bytes(original)
    call = local.call

    def change(op):
        if op == event:
            if detach:
                project_roots.unlink(local.root, local.owner, 'primary')
            else:
                project_roots.update(local.root, local.owner, 'primary', access='ro')
    local.step = change
    upload = call('upload', file='@roots/primary/source.bin')['ticket']
    if event == 'part':
        with pytest.raises(HTTPException):
            call('confirm', ticket=upload)
        assert local.events.count(event) == 1 and 'seal' not in local.events
        assert not call('list')['entries']
    else:
        ref = call('confirm', ticket=upload)['ref']
        with pytest.raises(HTTPException):
            call('confirm', ticket=call('save', ref=ref, root='primary', label='saved.bin')['ticket'])
        assert local.events.count(event) == 1
    assert not list(second.iterdir()) and list(first.iterdir()) == [src]
    assert src.read_bytes() == original


def test_bound_folder_and_wrong_window(local, home):
    first = home/'first'
    first.mkdir()
    project_roots.attach(local.root, local.owner, str(first), 'rw', primary=True)
    (first/'a.txt').write_text('test')
    call = local.call
    ref = call('confirm', ticket=call('upload', file='@roots/primary/a.txt')['ticket'])['ref']
    call('confirm', ticket=call('save', ref=ref, root='primary', label='b.txt')['ticket'])
    assert (first/'b.txt').read_text() == 'test'
    for path in ['../file', '.tcode/control', '@roots/primary/../../secret', 'a.txt']:
        with pytest.raises(HTTPException):
            call('upload', file=path)


def published_bundle(local):
    """Issue a real file-side job lease for a deterministic two-member result."""
    import hashlib
    from tcode_artifacts.space_access import Access
    from tcode_agent.artifact_delivery import publication, use_at_site

    issuer = SimpleNamespace(origin='https://s1.test', instance='instance')
    access = local.access
    grant = access.invoke('delegate', dict(binding=access.binding, execution='job', attempt=1,
        inputs=[], output=dict(name='out', version='v1', kind='artifact_bundle')))
    worker = Access(access.store, scope=access.scope, channel='job', authority=access.authority,
                    worker=grant['credential'], check=access.check)
    data = [b'alpha', b'Z' * (local.segment + 19)]
    plan = dict(name='out', kind='artifact_bundle', files=[
        dict(relative_path=f'{i}.bin', size=len(buf), sha256=hashlib.sha256(buf).hexdigest())
        for i, buf in enumerate(data)])
    pid = worker.invoke('complete', dict(binding=worker.binding, manifest=plan))['publication']
    for i, buf in enumerate(data):
        for offset in range(0, len(buf), local.segment):
            worker.invoke('part', dict(binding=worker.binding, index=i, offset=offset, id=pid),
                          buf[offset:offset + local.segment])
    ref = worker.invoke('seal', dict(binding=worker.binding, id=pid))['ref']
    delivery = publication(access, job=grant['id'], issuer=issuer, user='user', tenant='lab')
    assert use_at_site(delivery, access) == ref
    return delivery, ref, data


def test_partial_delivery_gates_local_workflow_and_orchestration(local, monkeypatch, tmp_path):
    from tcode_agent.artifact_delivery import local_ready, manifest_only
    from tcode_agent.server import workflow_runtime as workflow
    from tcode_agent.task.orchestration import OrchestrationManager as Manager, SharedTracker, Plan, PlanStep, _prepare_plan

    delivery, ref, data = published_bundle(local)
    ws = dict(manifest_only(delivery), site_delivery=delivery, tenant_id=local.owner.tenant_id,
              user_id=local.owner.user_id, workspace_id='demo', generation=files.Project.get(local.owner).generation)
    task = dict(job_ref=dict(job_id='job'), status='completed', workspace=ws,
                metadata=dict(orchestration=dict(step_id='first')))
    monkeypatch.setattr(workflow, 'workflow_async_ref_task', lambda *_: task)
    monkeypatch.setattr(SharedTracker, 'tasks_for_plan', lambda *_: [task])
    path = tmp_path / 'flow.json'
    plan = Plan('flow', 'local', steps=[
        PlanStep('first', 'data'), PlanStep('second', 'consumer', depends_on=['first'])])
    _prepare_plan(plan)
    Manager._write_plan(plan, path)

    def ready(expected):
        assert local_ready(ws) is expected
        status, _ = workflow.workflow_async_ref_status({}, workdir=str(tmp_path), deps=None)
        assert status == ('completed' if expected else 'collecting')
        result = Manager._reconcile_plan(path, str(tmp_path))
        assert ('second' in result['dag']['ready_step_ids']) is expected

    ready(False)
    ws.update(transfer_state='ready', artifacts=['untrusted'])
    ready(False)
    assert not local.received
    call = local.call
    first = call('save', ref=ref, member=0)['ticket']
    ready(False)
    call('confirm', ticket=first)
    assert local.received == len(data[0])
    ready(False)
    ws.update(required_members=[0])
    ready(True)
    ws.pop('required_members')

    def offline(op):
        if op == 'read':
            raise files.site.InferenceError('unavailable')

    local.step = offline
    with pytest.raises(HTTPException):
        call('confirm', ticket=call('save', ref=ref, member=1)['ticket'])
    dest = local.base / 'upload'
    assert not (dest / '1.bin').exists()
    assert call('stat', ref=ref)['copies'] == {0: 'delivered', 1: 'interrupted'}
    ready(False)
    local.step = lambda _: None
    local.window.scope['app'] = FastAPI()
    call('confirm', ticket=call('save', ref=ref, member=1)['ticket'])
    assert [(dest / f'{i}.bin').read_bytes() for i in range(2)] == data
    ready(True)
    (dest / '0.bin').write_bytes(b'other')
    ready(False)
    call('confirm', ticket=call('save', ref=ref, member=0, label='recovered.bin')['ticket'])
    ready(True)
    assert (dest / '0.bin').read_bytes() == b'other'
    ws['generation'] = 'replaced'
    ready(False)


def test_manifest_does_not_mean_local_results_or_fall_back_to_another_job(tmp_path):
    from tcode_agent.artifact_delivery import local_ready
    from tcode_agent.server import job_workspace, _shared
    from tcode_agent.runtime.shared_tracker import remote_task_needs_recovery

    for name in ('remote_catalog', 'artifact_catalog'):
        assert not local_ready({name: {'files': [{'size': 25}]}, 'transfer_state': 'ready'})
    assert local_ready({'transfer_state': 'ready'})
    src = {'job_id': 'job', 'site_delivery': {}, 'transfer_state': 'ready', 'workdir': str(tmp_path),
           'artifacts': ['private.txt'], 'preview_ports': [6789], 'cancellation': {'state': 'pending'}}
    row = job_workspace._hydrate_workspace_from_job_files(src, read_json=lambda *_: pytest.fail('wrong job'))
    assert row['transfer_state'] == 'catalog' and not row['artifacts'] and not row['preview_ports']
    assert 'workdir' not in row and 'site_delivery' not in row
    for obj in (src, row):
        with pytest.raises(HTTPException) as stopped:
            _shared._resolve_job_artifact_access(obj, root=str(tmp_path), path='private.txt')
        assert stopped.value.status_code == 409
        assert not remote_task_needs_recovery(dict(workspace=obj, status='completed'), 0)


def test_picked_bytes_only_bound_reuse_delete_and_abort(local):
    import httpx
    import json
    from starlette.requests import Request

    def send(name="picked.txt", site="lab", cancel=False, trusted=True):
        target = json.dumps(dict(site=site, binding="b"*64))
        req = httpx.Request("POST", "http://127.0.0.1/api/desktop/space/picked",
                            data=dict(target=target), files={"file": (name, b"hello")})
        data = req.read()
        headers = local.window.scope["headers"][:2 if trusted else 1]
        headers += [(b"content-length", str(len(data)).encode()),
                    (b"content-type", req.headers["content-type"].encode())]
        scope = {**local.window.scope, "headers": headers}
        content = iter([{"type": "http.request", "body": data}])

        async def receive():
            return next(content, {"type": "http.disconnect" if cancel else "http.request"})

        return asyncio.run(files.upload_picked(Request(scope, receive), Response()))

    with pytest.raises(HTTPException):
        send(trusted=False)
    with pytest.raises(HTTPException):
        send(name="../path")
    with pytest.raises(HTTPException):
        send(cancel=True)
    assert "part" not in local.events and not local.call("list")["entries"]
    first = send()
    assert first["size"] == 5 and first["object_id"] == first["ref"]["artifact_id"]
    assert send() == first and local.events.count("part") == 1
    local.call("confirm", ticket=local.call("delete", ref=first["ref"])["ticket"])
    assert send()["ref"] != first["ref"] and local.events.count("part") == 2
    assert not (local.base / "picked.txt").exists()
