"""Regression coverage for owner checks and mutable workspace filesystem boundaries."""
import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from tcode_agent.server import files_api, managed_files, mcp_config_api, session_lifecycle, sessions_api, skills_api
from tcode_agent.server import websearch_config_api, workdirs


def run(awaitable):
    return asyncio.run(awaitable)


def request(payload=None):
    req = Request({'type': 'http', 'method': 'POST', 'path': '/', 'headers': []})
    req.json = AsyncMock(return_value=payload or {})
    return req


def test_foreign_session_delete_has_no_side_effects(monkeypatch):
    monkeypatch.setattr(session_lifecycle.SessionManager, 'get', AsyncMock(return_value=None))
    cancel = AsyncMock()
    schedule = Mock()
    monkeypatch.setattr(session_lifecycle.ServerState, 'cancel_session', cancel)
    monkeypatch.setattr(sessions_api, '_schedule_session_delete', schedule)
    owner = workdirs.WorkspaceContext('a', 'alice', 'w')
    monkeypatch.setattr(sessions_api, '_workspace_context_from_request', lambda _: owner)
    with pytest.raises(HTTPException) as error:
        run(sessions_api.delete_session('bob-session', request()))
    assert error.value.status_code == 404
    schedule.assert_not_called()
    with pytest.raises(HTTPException):
        run(session_lifecycle._delete_session_tree_background('bob-session', owner_kwargs={'tenant_id':'a','user_id':'alice'}))
    cancel.assert_not_called()


def test_delete_status_remains_owner_scoped_after_row_deletion(monkeypatch):
    monkeypatch.setattr(sessions_api, '_SESSION_DELETE_OWNERS', {'gone': {'tenant_id':'a','user_id':'alice'}})
    monkeypatch.setattr(sessions_api, '_SESSION_DELETE_ERRORS', {'gone': 'private error'})
    monkeypatch.setattr(sessions_api, '_workspace_context_from_request', lambda _: workdirs.WorkspaceContext('b','bob','w'))
    with pytest.raises(HTTPException) as error:
        run(sessions_api.get_session_delete_status('gone', request()))
    assert error.value.status_code == 404
    monkeypatch.setattr(sessions_api, '_workspace_context_from_request', lambda _: workdirs.WorkspaceContext('a','alice','w'))
    assert run(sessions_api.get_session_delete_status('gone', request()))['error'] == 'private error'


@pytest.mark.parametrize('role,tenant,allowed', [('admin','foreign',False),('owner','foreign',False),('member','default',False),('admin','default',True)])
def test_shared_mcp_requires_instance_admin(monkeypatch, role, tenant, allowed):
    monkeypatch.setattr(mcp_config_api, 'auth_required', lambda: True)
    monkeypatch.setattr(mcp_config_api.workdir_utils, 'default_tenant_id', lambda: 'default')
    monkeypatch.setattr(mcp_config_api, 'require_current_user', lambda _: SimpleNamespace(role=role,tenant_id=tenant))
    if allowed:
        mcp_config_api._require_admin(request())
    else:
        with pytest.raises(HTTPException) as error:
            mcp_config_api._require_admin(request())
        assert error.value.status_code == 403


@pytest.mark.parametrize('new_url,expected', [('https://old.invalid/mcp',{'Authorization':'secret'}),('https://new.invalid/mcp',{})])
def test_mcp_url_change_drops_old_credentials(monkeypatch, new_url, expected):
    monkeypatch.setattr(mcp_config_api, '_require_admin', lambda _: None)
    monkeypatch.setattr(mcp_config_api, '_read', lambda: {'remote': {'url':'https://old.invalid/mcp','headers':{'Authorization':'secret'}}})
    saved = Mock()
    monkeypatch.setattr(mcp_config_api, '_write', saved)
    monkeypatch.setattr(mcp_config_api, '_reload', AsyncMock())
    run(mcp_config_api._put_mcp_config('remote', request({'url':new_url})))
    assert saved.call_args.args[0]['remote'].get('headers',{}) == expected


def test_mcp_discovery_does_not_send_previous_credentials_to_new_url(monkeypatch):
    from tcode_agent.mcp import custom_targets
    monkeypatch.setattr(mcp_config_api, '_require_admin', lambda _: None)
    monkeypatch.setattr(mcp_config_api, '_read', lambda: {'remote':{'url':'https://old.invalid/mcp','headers':{'Authorization':'secret'}}})
    discover = AsyncMock(return_value=[])
    monkeypatch.setattr(custom_targets, 'discover', discover)
    run(mcp_config_api.discover_mcp_files(request({'name':'remote','url':'https://new.invalid/mcp'})))
    assert discover.call_args.args[0]['headers'] == {}


@pytest.mark.parametrize('payload', [{}, {'workspace_id':'w','scope':'home'}])
def test_tenant_skill_install_cannot_write_global_roots(monkeypatch, payload):
    monkeypatch.delenv('TCODE_DESKTOP_MANAGED', raising=False)
    monkeypatch.setattr(skills_api, '_require_tenant_admin', lambda _: None)
    monkeypatch.setattr(websearch_config_api, 'auth_required', lambda: True)
    monkeypatch.setattr(websearch_config_api, 'require_current_user', lambda _: SimpleNamespace(role='admin',tenant_id='foreign'))
    monkeypatch.setattr(websearch_config_api.workdir_utils, 'default_tenant_id', lambda: 'default')
    installer = AsyncMock()
    monkeypatch.setattr(skills_api, 'install_skill_from_github', installer)
    with pytest.raises(HTTPException) as error:
        run(skills_api.install_skill(payload, request()))
    assert error.value.status_code == 403
    installer.assert_not_called()


def test_tenant_skill_install_uses_owned_workspace(monkeypatch, tmp_path):
    monkeypatch.setattr(skills_api, '_require_tenant_admin', lambda _: None)
    owner = workdirs.WorkspaceContext('t','u','w')
    monkeypatch.setattr(skills_api, '_workspace_context_from_request', lambda *a, **k: owner)
    monkeypatch.setattr(skills_api.workdirs, 'assert_workspace_active', lambda *a: None)
    monkeypatch.setattr(skills_api, '_resolve_user_workdir_path', lambda *a: tmp_path)
    installer = AsyncMock(return_value={'ok':True})
    monkeypatch.setattr(skills_api, 'install_skill_from_github', installer)
    assert run(skills_api.install_skill({'workspace_id':'w'}, request())) == {'ok':True}
    assert installer.call_args.kwargs['workdir'] == str(tmp_path)


@pytest.mark.parametrize('operation', ['read','download','rename','delete','upload'])
def test_workspace_parent_swap_cannot_cross_boundary(tmp_path, operation):
    root = tmp_path.resolve() / 'a'; other = tmp_path.resolve() / 'b'
    (root/'dir').mkdir(parents=True); other.mkdir()
    path = root/'dir'/'file.txt'; path.write_text('A'); (other/'file.txt').write_text('B private')
    incoming = tmp_path/'incoming'; incoming.write_text('new')
    (root/'dir').rename(root/'original'); (root/'dir').symlink_to(other, target_is_directory=True)
    with pytest.raises(HTTPException):
        if operation == 'read': managed_files.read(root,path)
        elif operation == 'download': managed_files.response(root,path)
        elif operation == 'rename': managed_files.change(root,path,'renamed.txt')
        elif operation == 'delete': managed_files.change(root,path)
        else:
            with managed_files.publish(root,path,incoming): pass
    assert (other/'file.txt').read_text() == 'B private'
    assert sorted(p.name for p in other.iterdir()) == ['file.txt']


def test_download_uses_private_snapshot_and_cleans_it(tmp_path):
    root=tmp_path.resolve(); path=root/'file.txt'; path.write_text('approved')
    response=managed_files.response(root,path,filename=path.name)
    copy=Path(response.path)
    path.unlink(); path.symlink_to(root/'private.txt'); (root/'private.txt').write_text('private')
    assert copy.read_text() == 'approved'
    run(response.background())
    assert not copy.exists()


def test_managed_upload_and_rename_preserve_existing_files(tmp_path, monkeypatch):
    root=tmp_path.resolve(); source=root/'incoming'; source.write_text('new')
    path=root/'upload'/'nested'/'file.txt'
    with managed_files.publish(root,path,source) as first:
        assert first == path
    source.write_text('second')
    with managed_files.publish(root,path,source) as second:
        assert second != first
    assert managed_files.read(root,first) == b'new'
    for existing in (first.name, second.name):
        with pytest.raises(HTTPException) as conflict:
            managed_files.change(root, second, existing)
        assert conflict.value.status_code == 409
    assert managed_files.read(root, second) == b'second'
    with monkeypatch.context() as native_rename:
        def unexpected_unlink(*args, **kwargs):
            pytest.fail("rename must not unlink the original in a second operation")

        native_rename.setattr(managed_files.os, "unlink", unexpected_unlink)
        managed_files.change(root, second, 'renamed.txt')
    assert not second.exists()
    renamed=second.with_name('renamed.txt')
    assert renamed.read_text() == 'second'
    managed_files.change(root,renamed)
    assert not renamed.exists()


def test_file_http_upload_download_preview_and_delete(tmp_path, monkeypatch):
    import errno

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from tcode_agent.research import ResearchEventSink
    root = tmp_path.resolve()
    owner = workdirs.WorkspaceContext('t','u','w')
    monkeypatch.setattr(files_api, '_workspace_context_from_request', lambda *a, **k: owner)
    monkeypatch.setattr(files_api, '_resolve_user_workdir_path', lambda *a: root)
    monkeypatch.setattr(files_api.project_roots, 'inventory', lambda *a: None)
    monkeypatch.setattr(files_api.project_files, 'binding', lambda *a: None)
    monkeypatch.setattr(files_api, '_require_visible_workspace_file', lambda path, _: (root, root/path))
    monkeypatch.setattr(files_api, '_workdir_name_from_path', lambda *a: 'w')
    monkeypatch.setattr(ResearchEventSink, 'append', lambda *a, **k: None)
    response_on_disk = managed_files.response
    resolve_access = files_api._resolve_local_file_access

    def resolve_in_worker(*args, **kwargs):
        with pytest.raises(RuntimeError, match="no running event loop"):
            asyncio.get_running_loop()
        return resolve_access(*args, **kwargs)

    def snapshot_in_worker(*args, **kwargs):
        with pytest.raises(RuntimeError, match="no running event loop"):
            asyncio.get_running_loop()
        return response_on_disk(*args, **kwargs)

    monkeypatch.setattr(managed_files, 'response', snapshot_in_worker)
    monkeypatch.setattr(files_api, '_resolve_local_file_access', resolve_in_worker)
    app = FastAPI(); app.include_router(files_api.router)
    with TestClient(app) as client:
        uploaded = client.post('/api/files/upload?workspace_id=w', files={'file':('note.txt',b'hello')})
        assert uploaded.status_code == 200, uploaded.text
        path = uploaded.json()['relative_path']
        duplicate = client.post('/api/files/upload?workspace_id=w', files={'file':('note.txt',b'second')})
        assert duplicate.status_code == 200
        assert duplicate.json()['relative_path'] != path
        assert client.get('/api/files/content',params={'path':path}).json()['content'] == 'hello'
        monkeypatch.setattr(managed_files, 'TEXT_PREVIEW_BYTES', 6)
        large = 'hello你好'.encode()
        (root/'upload/large.txt').write_bytes(large)
        preview = client.get('/api/files/content', params={'path': 'upload/large.txt'}).json()
        assert preview == {'path': 'upload/large.txt', 'content': 'hello', 'size': len(large), 'truncated': True}
        assert client.get('/api/files/download', params={'path': 'upload/large.txt'}).content == large
        response=client.get('/api/files/download',params={'path':path},headers={'Range':'bytes=1-3'})
        assert response.status_code == 206 and response.content == b'ell'
        assert client.get('/api/files/inline',params={'path':path}).content == b'hello'
        (root/'preview.html').write_text('<h1>Preview</h1>')
        preview=client.get('/api/files/html-preview',params={'path':'preview.html'})
        assert preview.status_code == 200 and 'sandbox' in preview.headers['content-security-policy']
        with monkeypatch.context() as unsupported:
            unsupported.setattr(managed_files, "rename_exclusive", Mock(side_effect=OSError(errno.ENOTSUP, "unsupported")))
            rejected = client.patch('/api/files/entry', json={'path': path, 'name': 'renamed.txt'})
            assert rejected.status_code == 409
            assert (root / path).read_bytes() == b'hello'
            assert not (root / 'upload/renamed.txt').exists()
        assert client.patch('/api/files/entry',json={'path':path,'name':'renamed.txt'}).status_code == 200
        assert client.delete('/api/files/entry',params={'path':'upload/renamed.txt'}).status_code == 200
        assert not (root/'upload/renamed.txt').exists()


def test_upload_mirror_collision_retries_without_overwriting(tmp_path, monkeypatch):
    from io import BytesIO
    from starlette.datastructures import UploadFile
    from tcode_agent.research import ResearchEventSink
    from tcode_agent.runtime.sandbox.macos_native import WorkspaceFileExists
    root=tmp_path.resolve()
    owner=workdirs.WorkspaceContext('t','u','w')
    monkeypatch.setattr(files_api, '_workspace_context_from_request', lambda *a, **k: owner)
    monkeypatch.setattr(files_api, '_resolve_user_workdir_path', lambda *a: root)
    monkeypatch.setattr(files_api.project_files, 'binding', lambda *a: {'access':'rw'})
    mirror=Mock(side_effect=[WorkspaceFileExists('existing project file'),None])
    monkeypatch.setattr(files_api.project_files, 'mirror_upload', mirror)
    monkeypatch.setattr(files_api, '_workdir_name_from_path', lambda *a: 'w')
    monkeypatch.setattr(ResearchEventSink, 'append', lambda *a, **k: None)
    result=run(files_api.upload_file(request(),UploadFile(BytesIO(b'hello'),filename='note.txt'),session_id='',workdir_name='',workspace_id='w',relative_path=''))
    assert result['stored_filename'] != 'note.txt'
    assert Path(result['path']).read_bytes() == b'hello'
    assert not (root/'upload/note.txt').exists()
    assert mirror.call_count == 2


def test_upload_retains_attachment_when_project_grant_is_revoked_before_publication(tmp_path, monkeypatch):
    import shutil
    import sqlite3
    from contextlib import closing
    from io import BytesIO

    from starlette.datastructures import UploadFile
    from tcode_agent.research import ResearchEventSink
    from tcode_agent.server import project_roots

    runtime = str(tmp_path / "runtime")
    monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1")
    monkeypatch.setenv("TCODE_USER_WORKDIRS_ROOT", str(tmp_path / "workdirs"))
    monkeypatch.setenv("TCODE_WORKSPACE_STATE_DB", str(tmp_path / "state.sqlite"))
    owner = workdirs.WorkspaceContext("tenant", "owner", "workspace")
    managed = Path(workdirs.create_user_workdir(
        runtime, owner.workspace_id, tenant_id=owner.tenant_id, user_id=owner.user_id,
    )["path"])
    project = tmp_path / "project"
    project.mkdir()
    project_roots.attach(runtime, owner, str(project), "rw", primary=True)
    monkeypatch.setattr(files_api.ServerState, "get_workdir", lambda: runtime)
    monkeypatch.setattr(files_api, "_workspace_context_from_request", lambda *_args, **_kwargs: owner)
    monkeypatch.setattr(files_api, "_resolve_user_workdir_path", lambda *_args: managed)
    monkeypatch.setattr(ResearchEventSink, "append", lambda *_args, **_kwargs: None)
    copy = shutil.copyfileobj

    def revoke_after_copy(source, target, length=0):
        copy(source, target, length)
        if length == 1024 * 1024:
            with closing(sqlite3.connect(workdirs.workspace_state_db_path(runtime))) as other, other:
                other.execute("UPDATE desktop_roots SET access='ro' WHERE root_id='primary'")

    monkeypatch.setattr(shutil, "copyfileobj", revoke_after_copy)
    uploaded = run(files_api.upload_file(
        request(), UploadFile(BytesIO(b"keep this attachment"), filename="note.txt"),
        session_id="", workdir_name="", workspace_id=owner.workspace_id, relative_path="",
    ))

    assert Path(uploaded["path"]).read_bytes() == b"keep this attachment"
    assert project_roots.list_roots(runtime, owner)[0]["access"] == "ro"
    assert not (project / "upload/note.txt").exists()
    assert not list((project / "upload").glob(".native-*"))


@pytest.mark.parametrize('mode', ['declared', 'chunked', 'within_overhead'])
def test_upload_limits_reject_before_publishing(monkeypatch, mode):
    import httpx
    from fastapi import FastAPI

    monkeypatch.setenv('TCODE_UPLOAD_MAX_FILE_SIZE_BYTES', '16')
    resolve = Mock(side_effect=AssertionError('oversized file reached publication'))
    monkeypatch.setattr(files_api, '_workspace_context_from_request', resolve)
    app = FastAPI()
    app.include_router(files_api.router)
    headers = {'content-type': 'multipart/form-data; boundary=sample'}
    consumed = []

    async def body():
        parts = [
            b'--sample\r\nContent-Disposition: form-data; name="file"; filename="big.txt"\r\n\r\n',
            b'x' * (70000 if mode != 'within_overhead' else 17),
            b'\r\n--sample--\r\n',
        ]
        for part in parts:
            consumed.append(len(part))
            yield part

    async def upload():
        if mode == 'declared':
            headers['content-length'] = '80000'
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            return await client.post('/api/files/upload', headers=headers, content=body())

    response = run(upload())
    assert response.status_code == 413, response.text
    assert '16 字节' in response.json()['detail']
    assert len(consumed) == {'declared': 0, 'chunked': 2, 'within_overhead': 3}[mode]
    resolve.assert_not_called()


@pytest.mark.parametrize('workspace_batch', [False, True])
def test_delete_owned_session_still_cleans_up(monkeypatch, workspace_batch):
    from tcode_agent.checkpoint.manager import CheckpointManager
    session=SimpleNamespace(tenant_id='t',user_id='u',workspace_id='w',
                            metadata={'agent_workspace': {'workspace_id': 'tree-id'}},workdir='/unused')
    monkeypatch.setattr(session_lifecycle.SessionManager,'get',AsyncMock(return_value=session))
    delete=AsyncMock(); cancel=AsyncMock(); cleanup=AsyncMock()
    monkeypatch.setattr(session_lifecycle.SessionManager,'delete',delete)
    monkeypatch.setattr(session_lifecycle.ServerState,'get_turn_task',lambda _: None)
    monkeypatch.setattr(session_lifecycle.ServerState,'cancel_session',cancel)
    monkeypatch.setattr(session_lifecycle.ServerState,'cleanup_session',cleanup)
    for name in ('_delete_child_sessions','_cancel_symphony_issues_for_session','_terminate_session_processes'):
        monkeypatch.setattr(session_lifecycle,name,AsyncMock())
    monkeypatch.setattr(session_lifecycle.WorkerRegistry,'delete',AsyncMock())
    monkeypatch.setattr(session_lifecycle.SessionArchiveManager,'delete_bundle',Mock())
    monkeypatch.setattr(CheckpointManager,'delete',Mock())
    load_workspace = Mock(return_value=SimpleNamespace(isolated=True))
    remove_workspace = Mock(return_value=SimpleNamespace(removed=True))
    monkeypatch.setattr(session_lifecycle.AgentWorkspaceManager, 'load', load_workspace)
    monkeypatch.setattr(session_lifecycle.AgentWorkspaceManager, 'cleanup', remove_workspace)
    run(session_lifecycle._delete_session_tree_background(
        'mine', owner_kwargs={'tenant_id':'t','user_id':'u'}, workspace_batch=workspace_batch,
    ))
    delete.assert_awaited_once_with('mine',tenant_id='t',user_id='u')
    cancel.assert_awaited_once_with('mine')
    cleanup.assert_awaited_once_with('mine', cleanup_tmp_dir=not workspace_batch)
    if workspace_batch:
        load_workspace.assert_not_called()
        remove_workspace.assert_not_called()
        session_lifecycle._delete_child_sessions.assert_not_awaited()
    else:
        load_workspace.assert_called_once()
        remove_workspace.assert_called_once()
        session_lifecycle._delete_child_sessions.assert_awaited_once()


def test_interrupted_download_removes_private_copy(tmp_path):
    root=tmp_path.resolve(); path=root/'file.txt'; path.write_text('data')
    response=managed_files.response(root,path)
    copy=Path(response.path)
    async def broken_send(message):
        raise OSError('client disconnected')
    async def receive():
        # No incoming ASGI message while the response is being sent.
        await asyncio.Event().wait()
    with pytest.raises(OSError):
        run(response({'type':'http','method':'GET','headers':[]},receive,broken_send))
    assert not copy.exists()
