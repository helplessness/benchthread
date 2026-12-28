"""P2 ordinary-send fence, without launching a separate remote workbench."""
import asyncio
from uuid import uuid4

import pytest

from test_surface import start
from test_site_workflows import signed
from tcode_agent.server import site_turns as turns
from tcode_agent.session.manager import SessionManager

run = asyncio.run


@pytest.fixture
def opened(lab):
    web = lab.owner()
    _, sid = start(lab, web)
    path = "sessions/" + sid
    snapshot = web.call(path, "GET")
    assert snapshot["metadata"]["chat_history_confirmed"] is True
    scope = dict(tenant_id=web.tid, user_id=web.uid, workspace_id="demo")
    frame = dict(session_id=sid, workdir_name="demo", request_id=uuid4().hex, message="only once",
                 chat_version=snapshot["metadata"]["chat_version"])
    with signed(web):
        yield web, path, run(SessionManager.get(sid)), scope, frame


def test_chat_attachment_version_is_bound_to_the_admitted_turn_and_account(sites):
    from test_site_files import upload, operation
    from tcode_agent.types import Message

    with sites(TCODE_SITE_FILES='lab') as lab:
        web = lab.owner()
        web.create('peer@example.test')
        peer = lab.web('peer@example.test')
        name = 'sample.sdf'
        ref = upload(web, b'first', name)
        upload(peer, b'another account', name)
        _, sid = start(lab, web)
        snap = web.get('sessions/' + sid)
        mid = uuid4().hex
        with signed(web):
            session = run(SessionManager.get(sid))
            text = '本站附件（文件名） "sample.sdf"'
            frame = dict(session_id=sid, workdir_name='demo', request_id=uuid4().hex,
                         message=text, chat_version=snap['metadata']['chat_version'], site_attachments=[ref])
            writer = turns.prepare(session, frame)
            run(writer.admit(session, mid, text, dict(tenant_id=web.tid, user_id=web.uid, workspace_id='demo'),
                             attachments={name:ref}))

            def reply(current):
                current.messages.append(Message("assistant", "请查看 `sample.sdf`", id="answer", parent_id=mid))
                return True

            assert run(SessionManager.mutate(sid, reply))
            SessionManager.clear_projection_cache()
            assert turns.attachments(run(SessionManager.get(sid)), mid) == {name: ref}

        params = dict(action='attachment', message_id='answer', name=name, session_id=sid,
                      generation=session.metadata['workspace_generation'], workspace_id='demo')

        def resolve(account, **change):
            return account.client.post('/api/v1/workbench', headers=account.headers, json={**params, **change})

        assert resolve(web).json()['result'] == dict(ref=ref, member=0)
        assert resolve(web, name='project.txt').json()['result'] is None
        assert resolve(web, name='folder/project.txt').json()['result'] is None
        for bad in ('../sample.sdf', 'folder/../sample.sdf', '/sample.sdf', 'folder//sample.sdf', r'folder\f.txt'):
            assert resolve(web, name=bad).status_code == 422
        assert resolve(web, message_id='absent').status_code == 404
        assert resolve(peer).status_code in (403, 404, 409)
        operation(web, 'delete', binding=operation(web, 'open')['binding'], ref=ref)
        assert upload(web, b'new', name) != ref
        assert resolve(web).status_code == 409


def test_existing_receipts_upgrade_only_on_write_and_keep_original_turn(opened):
    from contextlib import closing

    _, _, session, scope, frame = opened
    first = turns.prepare(session, frame)
    old_mid = uuid4().hex
    run(first.admit(session, old_mid, frame["message"], scope))
    original = turns.receipt(session, first.request)
    assert original["status"] == "accepted"
    # An existing site already has the draft trigger, but no attachment storage.
    with closing(turns.Store._connect()) as db:
        db.executescript("DROP TRIGGER site_chat_forget_attachments; DROP TABLE site_chat_attachments;")
        assert turns.attachments(session, old_mid) == {}
        assert not db.execute("SELECT 1 FROM sqlite_schema WHERE name='site_chat_attachments'").fetchone()

    SessionManager.clear_projection_cache()
    current = run(SessionManager.get(session.id))
    mid = uuid4().hex
    refs = {"sample.sdf": {"version": "selected-version"}}
    next_frame = dict(frame, request_id=uuid4().hex, chat_version=turns.version(current),
                      message="with file", site_attachments=list(refs.values()))
    op = turns.prepare(current, next_frame)
    run(op.admit(current, mid, next_frame["message"], scope, attachments=refs))
    assert turns.receipt(current, first.request) == original
    assert turns.receipt(current, op.request)["user_message_id"] == mid
    assert turns.attachments(current, old_mid) == {}
    assert turns.attachments(current, mid) == refs
    with closing(turns.Store._connect()) as db:
        db.execute("DELETE FROM site_chat_receipts WHERE message=?", (mid,))
        assert not db.execute("SELECT 1 FROM site_chat_attachments WHERE message=?", (mid,)).fetchone()


def test_stale_view_and_same_number_after_cold_reload(opened):
    web, path, session, scope, frame = opened
    first = turns.prepare(session, frame)
    old_tab = turns.prepare(session, {**frame, "request_id": uuid4().hex})
    mid = uuid4().hex
    before = session.current_revision
    run(first.admit(session, mid, frame["message"], scope))
    from copy import copy
    stale = copy(session)
    stale.current_revision = before
    assert turns.history_version(stale)[1] is False
    assert web.call(path, "GET")["metadata"]["chat_history_confirmed"] is True
    with pytest.raises(turns.Conflict) as err:
        run(old_tab.admit(session, uuid4().hex, "stale", scope))
    assert err.value.code == "context_stale"
    expected = web.call(path + "/chat-receipts/" + first.request, "GET")
    assert expected["status"] == "accepted" and expected["user_message_id"] == mid
    assert web.call(path + "/chat-receipts/" + old_tab.request, "GET")["status"] == "not_found"
    SessionManager.clear_projection_cache()
    restored = run(SessionManager.get(session.id))
    assert turns.receipt(restored, first.request) == expected
    assert len(restored.messages) == 1 and restored.messages[0].content == "only once"
    for change, code in [({}, "duplicate"), (dict(message="different"), "idempotency_conflict"),
                         (dict(model="another"), "idempotency_conflict"),
                         (dict(request_id=uuid4().hex), "context_stale")]:
        with pytest.raises(turns.Conflict) as err:
            turns.prepare(restored, frame | change)
        assert err.value.code == code


def test_basic_lab_exposes_personal_readers_only_during_the_committed_turn(opened, lab, monkeypatch):
    from pathlib import Path

    from test_assets import seed
    from tcode_agent.maintenance import runtime
    from tcode_agent.runtime.async_resume import active_origin
    from tcode_agent.runtime.workspace_registry import registry_workspace
    from tcode_agent.server import site_history
    from tcode_agent.server.state import ServerState
    from tcode_agent.tools import ToolContext, ToolRegistry

    web, _, session, scope, frame = opened
    web.create("other@example.test")
    other = lab.web("other@example.test")
    other.call("workdirs", name="demo")
    root, sid, mid = session.workdir, session.id, uuid4().hex
    seed(lab.root, Path(root), "GOLD")
    op = turns.prepare(session, frame)
    ctx = ToolContext(session_id=sid, message_id="call", agent="build", abort=None,
                      extra={**scope, "workdir": root})
    assert not runtime.background_allowed()
    assert not ToolRegistry.get("skill")
    assert not ToolRegistry.all()

    async def exercise():
        task = asyncio.current_task()
        assert ServerState.claim_chat_turn(sid, op.request, task) == "accepted"
        token = active_origin.set(dict(session_id=sid, request_id=op.request, message_id=mid))
        try:
            with pytest.raises(ValueError, match="无法读取"):
                await site_history.personal_read_root(ctx)
            await op.admit(session, mid, frame["message"], scope)
            assert await site_history.personal_read_root(ctx) == root
            readers = {"skill", "memory_read", "knowledge_search", "ontology_query", "evidence_search"}
            from tcode_agent.agent.agents import BuiltinAgents
            available = ToolRegistry.all(BuiltinAgents.get("build"), discoverable=True)
            assert {t.id for t in available} == readers
            assert {t.id for t in ToolRegistry.all()} <= readers
            assert all(ToolRegistry.get(name) for name in readers)
            for name in ("bash", "read", "write", "edit", "task", "skill_run", "memory_write", "workflow_run"):
                assert ToolRegistry.get(name) is None
            assert not site_history.foreground_readers({"skill": object()})
            mem = ToolRegistry.get("memory_read")
            assert "GOLD" in (await mem.execute({"scope": "global", "query": "GOLD", "level": "l2"}, ctx)).output
            assert (await mem.execute({"scope": "session"}, ctx)).error
            kn = ToolRegistry.get("knowledge_search")
            assert "GOLD page" not in (await kn.execute({"question": "GOLD"}, ctx)).output
            monkeypatch.setenv("TCODE_SITE_WIKI", "1")
            from types import SimpleNamespace
            ctx.messages = [SimpleNamespace(role="user", content="请复查当前项目的知识库")]
            wiki = await kn.execute({"question": "GOLD", "alternatives": ["个人经验"]}, ctx)
            assert "GOLD page" in wiki.output and "个人研究经验" not in wiki.output
            ctx.messages = [SimpleNamespace(role="user", content="请复查当前项目的个人研究经验")]
            assert "个人研究经验" in (await kn.execute({"question": "GOLD"}, ctx)).output
            with signed(other), pytest.raises(ValueError, match="无法读取"):
                await site_history.personal_read_root(ctx)
            from tcode_agent.server.site_identity import job_owner
            background = job_owner.set((web.tid, web.uid, "other"))
            try:
                assert not ToolRegistry.all()
                with pytest.raises(ValueError):
                    await site_history.personal_read_root(ctx)
            finally:
                job_owner.reset(background)
            ctx.extra["workdir"] = str(lab.root)
            with pytest.raises(ValueError, match="无法读取"):
                await site_history.personal_read_root(ctx)
            ctx.extra["workdir"] = root
            assert ServerState.finish_chat_turn(sid, task)
            assert not ToolRegistry.all() and not ToolRegistry.get("skill")
            assert (await mem.execute({"scope": "global", "query": "GOLD", "level": "l2"}, ctx)).error
        finally:
            ServerState.finish_chat_turn(sid, task)
            active_origin.reset(token)

    with registry_workspace(root):
        run(exercise())


def test_writer_failure_never_proves_acceptance(opened, monkeypatch):
    web, path, session, scope, frame = opened
    op = turns.prepare(session, frame)

    async def failure(*args, **kwargs):
        raise OSError("intentional persistence fault")

    with monkeypatch.context() as patch:
        patch.setattr(SessionManager, "_save_to_disk_async", failure)
        with pytest.raises(OSError):
            run(op.admit(session, uuid4().hex, frame["message"], scope))
    assert not session.messages
    view = web.call(path + "/chat-receipts/" + op.request, "GET")
    assert view["status"] == "unknown" and not view.get("user_message_id")
    with pytest.raises(turns.Conflict):
        turns.prepare(session, frame)

    snapshot = web.call(path, "GET")["metadata"]
    assert snapshot["chat_history_confirmed"] is False
    fresh = snapshot["chat_version"]
    assert fresh != frame["chat_version"]
    with pytest.raises(turns.Conflict):
        turns.prepare(session, frame | {"request_id": uuid4().hex})
    retry = turns.prepare(session, frame | {"chat_version": fresh, "request_id": uuid4().hex})
    run(retry.admit(session, uuid4().hex, "only once", scope))
    assert turns.receipt(session, retry.request)["status"] == "accepted"
    assert web.call(path, "GET")["metadata"]["chat_history_confirmed"] is True
    assert turns.receipt(session, op.request) == view
    assert len(session.messages) == 1


def test_unversioned_and_foreign_session_sends_never_reserve(opened):
    web, path, session, scope, frame = opened
    for invalid in [dict(chat_version=None), dict(session_id="another"), dict(request_id=""),
                    dict(request_id="x" * 161)]:
        with pytest.raises(turns.Conflict):
            turns.prepare(session, frame | invalid)
    assert turns.receipt(session, frame["request_id"]) == {"status": "not_found"}
    other = web.call("tenants", name="Other", tenant_id="other")["tenant"]["tenant_id"]
    web.switch(other)
    web.call(path + "/chat-receipts/" + frame["request_id"], "GET", status=404)
