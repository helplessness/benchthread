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
    scope = dict(tenant_id=web.tid, user_id=web.uid, workspace_id="demo")
    frame = dict(session_id=sid, workdir_name="demo", request_id=uuid4().hex, message="only once",
                 chat_version=snapshot["metadata"]["chat_version"])
    with signed(web):
        yield web, path, run(SessionManager.get(sid)), scope, frame


def test_stale_view_and_same_number_after_cold_reload(opened):
    web, path, session, scope, frame = opened
    first = turns.prepare(session, frame)
    old_tab = turns.prepare(session, {**frame, "request_id": uuid4().hex})
    mid = uuid4().hex
    run(first.admit(session, mid, frame["message"], scope))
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

    fresh = web.call(path, "GET")["metadata"]["chat_version"]
    assert fresh != frame["chat_version"]
    with pytest.raises(turns.Conflict):
        turns.prepare(session, frame | {"request_id": uuid4().hex})
    retry = turns.prepare(session, frame | {"chat_version": fresh, "request_id": uuid4().hex})
    run(retry.admit(session, uuid4().hex, "only once", scope))
    assert turns.receipt(session, retry.request)["status"] == "accepted"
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
