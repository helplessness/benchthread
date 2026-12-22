"""Conditional Feishu delivery with a real scheduler DB and outbox, without network access."""
import asyncio
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import FastAPI
import httpx
import pytest

from tcode_agent.scheduled_tasks import ScheduledTaskStore, ScheduleValidationError, normalize_task_spec
from tcode_agent.scheduled_tasks.notifications import ResultEvidence
from tcode_agent.server import feishu_api as api, feishu_schedules as fs, scheduled_tasks_api as routes
from tcode_agent.server.feishu_runtime import Binding, FeishuConfig, FeishuService, LarkCLI, Store, stable_id


OWNER = dict(tenant_id="t", user_id="u")
SCOPE = dict(OWNER, workspace_id="w")
SPEC = dict(instruction="检查状态", name="日报", schedule_type="daily", schedule={"time": "06:00"},
            timezone="Asia/Shanghai", notification_policy="on_change", notify_feishu=True)


@pytest.fixture
def scheduled_station(station, monkeypatch):
    tmp_path = station
    store = ScheduledTaskStore(tmp_path / "scheduled.sqlite")
    manager = api.Manager(tmp_path / "integrations")
    owner = api.owner_key("t", "u")
    data = dict(SCOPE, app_id="cli_test", bot_id="ou_bot", sender="ou_me", generation="g", enabled=True,
                chats=["oc_group"], profile="test")
    manager.save(owner, data)
    monkeypatch.setattr(api, "_manager", manager)
    monkeypatch.setattr(fs, "get_scheduled_task_store", lambda: store)
    monkeypatch.setattr(routes, "get_scheduled_task_store", lambda: store)
    monkeypatch.setattr(routes, "require_current_user", lambda _: SimpleNamespace(**OWNER, role="owner"))
    cfg = FeishuConfig(app_id=data["app_id"], bot_id=data["bot_id"], users={"ou_me": Binding(**SCOPE)},
                       chats=data["chats"])
    transport = LarkCLI("no-real-cli")
    transport.command = AsyncMock(return_value={"message_id": "om_accepted"})
    service = FeishuService(cfg, Store(tmp_path / "feishu-cli_test.sqlite"), SimpleNamespace(), transport)
    service.namespace = "g:"
    service.diagnostic_scope = manager.scope(data)
    service.schedules = fs.ScheduledDelivery(service)
    manager.services[owner] = service
    try:
        yield store, service, manager
    finally:
        asyncio.run(manager.close())


def run_task(store, task, status="succeeded", value="first", confirmed=True):
    run_id = store.claim_now(task["id"], **OWNER)["run_id"]
    return store.finish_run(run_id, run_status=status, output=value, error="SECRET_TRACE" if status == "failed" else "",
                            evidence=ResultEvidence(confirmed, value), preserve_schedule=True)


def run_row(store, task):
    return store.list_runs(task["id"], **OWNER)[0]


def test_one_decision_with_and_without_source_session_and_no_chat_side_effects(scheduled_station):
    store, s, manager = scheduled_station
    task = store.create_task(normalize_task_spec(SPEC), **SCOPE)
    assert "feishu_scope" not in task and task["notify_feishu"]
    assert not task["source_session_id"]
    reasons = []
    for value in ["A", "A", "B"]:
        result = run_task(store, task, value=value)
        reasons.append(result["notification_reason"])
        asyncio.run(s.deliver())
        assert run_row(store, task)["feishu_status"] == ("sent" if result["notification_sent"] else None)
    assert reasons == ["first", "unchanged", "changed"]
    assert s.transport.command.await_count == 2
    args = s.transport.command.await_args.args
    assert args[:3] == ("api", "POST", "/open-apis/im/v1/messages")
    assert json.loads(args[4]) == {"receive_id_type": "open_id"}
    body = json.loads(args[6])
    assert body["receive_id"] == "ou_me" and body["uuid"] == stable_id("scheduled:" + result["run_id"])
    assert "检查结果有变化" in json.loads(body["content"])["text"]
    assert not s.store.rows("SELECT * FROM conversations") and not s.store.rows("SELECT * FROM dm_sessions")
    assert not s.store.rows("SELECT * FROM inbox")
    assert len(store.list_notifications(**OWNER)) == 2
    store.update_task(task["id"], {"notification_policy": "on_error"}, **OWNER)
    for status, confirmed, expected in [("succeeded", True, "normal"), ("succeeded", False, "uncertain"),
                                        ("failed", False, "exception"), ("partial", True, "exception"),
                                        ("blocked", False, "exception")]:
        result = run_task(store, task, status, "sensitive", confirmed)
        assert result["notification_reason"] == expected
        asyncio.run(s.deliver())
        assert run_row(store, task)["feishu_status"] == (None if expected == "normal" else "sent")
    assert s.transport.command.await_count == 6
    assert all("SECRET_TRACE" not in str(c) and "sensitive" not in str(c)
               for c in s.transport.command.await_args_list)
    store.claim_now(task["id"], **OWNER)
    assert store.recover_interrupted() == 1
    assert store.recover_interrupted() == 0
    asyncio.run(s.deliver())
    assert run_row(store, task)["status"] == "interrupted"
    assert run_row(store, task)["feishu_status"] == "sent"
    assert s.transport.command.await_count == 7


def test_legacy_migration_default_off_and_keep_baseline_when_toggling(scheduled_station):
    store, service, _ = scheduled_station
    task = store.create_task(normalize_task_spec(dict(SPEC, notify_feishu=False)), **SCOPE)
    run_task(store, task)
    with store._connect() as conn:
        conn.execute("DROP INDEX idx_scheduled_feishu_pending")
        conn.execute("ALTER TABLE scheduled_task_runs DROP COLUMN feishu_attempt_scope")
        conn.execute("ALTER TABLE scheduled_task_runs DROP COLUMN feishu_status")
        conn.execute("ALTER TABLE scheduled_tasks DROP COLUMN feishu_scope")
        conn.commit()
    db = ScheduledTaskStore(store.db_path)
    assert db.get_task(task["id"], **OWNER)["notify_feishu"] is False
    assert run_row(db, task)["feishu_status"] is None
    db.set_status(task["id"], "paused", **OWNER)
    edited = db.update_task(task["id"], {"notify_feishu": True}, **OWNER)
    assert edited["status"] == "paused" and edited["next_run_at"] == task["next_run_at"]
    assert run_task(db, task)["notification_reason"] == "unchanged"
    asyncio.run(service.deliver())
    service.transport.command.assert_not_called()
    run_task(db, task, value="changed")
    asyncio.run(service.deliver())
    assert service.transport.command.await_count == 1


@pytest.mark.parametrize("action", ["disable", "delete", "unbind", "application", "workspace", "sender"])
def test_revoke_even_after_enqueue_or_late_completion(scheduled_station, monkeypatch, action):
    store, s, manager = scheduled_station
    owner = api.owner_key("t", "u")
    data = manager.get(owner)
    task = store.create_task(normalize_task_spec(SPEC), **SCOPE)
    run_task(store, task)
    s.schedules.enqueue()
    assert s.store.rows("SELECT text FROM outbox") == [{"text": ""}]
    if action == "disable":
        store.update_task(task["id"], {"notify_feishu": False}, **OWNER)
    elif action == "delete":
        store.delete_task(task["id"], **OWNER)
    else:
        claim = store.claim_now(task["id"], **OWNER)
        monkeypatch.setattr(api, "owner_of", lambda _: (owner, SimpleNamespace(**OWNER)))
        if action == "unbind":
            asyncio.run(api.unbind(None))
        elif action == "application":
            asyncio.run(api.delete_configuration(None))
        elif action == "sender":
            import hashlib
            with manager.db:
                manager.db.execute("UPDATE integrations SET code_hash=?,code_expires=9999999999",
                                   (hashlib.sha256(b"test").hexdigest(),))
            assert manager.intercept(owner, dict(sender_id="ou_other", chat_id="oc_other", content="/bind test",
                                                 chat_type="p2p", sender_type="user"))
            assert manager.get(owner)["sender"] == "ou_other"
        else:
            from tcode_agent.server import agui_api
            monkeypatch.setattr(agui_api, "_workspace_path", lambda *args: manager.root)
            monkeypatch.setattr(LarkCLI, "raw", AsyncMock(side_effect=[
                json.dumps({"appId": "cli_test", "identities": {"bot": {"verified": True}}}),
                json.dumps({"code": 0, "bot": {"open_id": "ou_bot"}}),
            ]))
            asyncio.run(api.configure(api.Setup(app_id=data["app_id"], workspace_id="w2"), None))
        assert not store.get_task(task["id"], **OWNER)["notify_feishu"]
        store.finish_run(claim["run_id"], run_status="failed", error="late", preserve_schedule=True)
    assert all(r["feishu_status"] in ("cancelled", None) for r in store.list_runs(task["id"], **OWNER))
    if not s._closed:
        asyncio.run(s.deliver())
        assert not s.store.rows("SELECT id FROM outbox WHERE status='pending'")
    s.transport.command.assert_not_called()


def test_failed_revoke_does_not_publish_workspace_or_skip_retry(scheduled_station, monkeypatch):
    from tcode_agent.scheduled_tasks import store as db
    from tcode_agent.server import agui_api

    store, service, manager = scheduled_station
    task = store.create_task(normalize_task_spec(SPEC), **SCOPE)
    run_task(store, task)
    service.schedules.enqueue()
    owner = api.owner_key("t", "u")
    before = manager.get(owner)
    monkeypatch.setattr(api, "owner_of", lambda _: (owner, SimpleNamespace(**OWNER)))
    monkeypatch.setattr(agui_api, "_workspace_path", lambda *args: manager.root)
    monkeypatch.setattr(LarkCLI, "raw", AsyncMock(side_effect=[
        json.dumps({"appId": "cli_test", "identities": {"bot": {"verified": True}}}),
        json.dumps({"code": 0, "bot": {"open_id": "ou_bot"}}),
    ] * 3))

    def switch(workspace):
        return asyncio.run(api.configure(api.Setup(app_id="cli_test", workspace_id=workspace), None))

    other = sqlite3.connect(store.db_path)
    try:
        other.execute("BEGIN IMMEDIATE")
        connect = db.sqlite_connect
        with monkeypatch.context() as m:
            m.setattr(db, "sqlite_connect", lambda path, **kw: connect(path, **{**kw, "timeout": 0.02}))
            with pytest.raises(api.HTTPException, match="配置更新失败"):
                switch("new")
    finally:
        other.close()
    assert manager.get(owner) == before and service.diagnostic_scope == manager.scope(before)
    assert service.config.users["ou_me"].workspace_id == "w"
    assert store.get_task(task["id"], **OWNER)["notify_feishu"]
    assert switch("new")["workspace_id"] == "new"
    assert not store.get_task(task["id"], **OWNER)["notify_feishu"]
    switch("w")
    asyncio.run(service.deliver())
    assert run_row(store, task)["feishu_status"] == "cancelled"
    assert len(store.list_notifications(**OWNER)) == 1
    service.transport.command.assert_not_called()


def test_settings_lock_defers_delivery_and_rechecks_binding(scheduled_station):
    store, service, manager = scheduled_station
    task = store.create_task(normalize_task_spec(SPEC), **SCOPE)
    run_task(store, task)
    service.schedules.enqueue()
    manager.db.execute("PRAGMA busy_timeout=1")
    other = sqlite3.connect(manager.root / "settings.sqlite")
    try:
        other.execute("BEGIN EXCLUSIVE")
        assert not fs.channel_state("t", "u")["revision"]
        with pytest.raises(ScheduleValidationError, match="暂时不可用"):
            fs.require_scope("t", "u", "w")
        asyncio.run(service.deliver())
        service.transport.command.assert_not_called()
        assert run_row(store, task)["feishu_status"] == "pending"
        assert service.store.rows("SELECT status,first_attempt_at FROM outbox") == [
            {"status": "pending", "first_attempt_at": 0}]
    finally:
        other.close()
    service.store.execute("UPDATE outbox SET retry_at=0")
    asyncio.run(service.deliver())
    asyncio.run(service.deliver())
    service.transport.command.assert_awaited_once()
    assert run_row(store, task)["feishu_status"] == "sent"


def test_retry_with_stable_uuid_and_reconcile_after_restart(scheduled_station, monkeypatch):
    store, s, _ = scheduled_station
    task = store.create_task(normalize_task_spec(SPEC), **SCOPE)
    run_task(store, task)
    s.transport.command.side_effect = [TimeoutError(), {"message_id": "om_success"}]
    asyncio.run(s.deliver())
    assert run_row(store, task)["feishu_status"] == "pending"
    assert s.store.rows("SELECT attempts FROM outbox")[0]["attempts"] == 1
    s.store.execute("UPDATE outbox SET retry_at=0")
    # Simulate losing only the scheduler status write after Feishu accepted the message.
    with monkeypatch.context() as m:
        m.setattr(store, "settle_feishu", lambda *args: None)
        asyncio.run(s.deliver())
        assert run_row(store, task)["feishu_status"] == "pending"
    assert s.transport.command.await_args_list[0] == s.transport.command.await_args_list[1]
    path = store.db_path.parent / "feishu-cli_test.sqlite"
    s.store.close()
    s.store = Store(path)
    asyncio.run(s.deliver())
    assert run_row(store, task)["feishu_status"] == "sent"
    assert s.transport.command.await_count == 2
    assert len(store.list_runs(task["id"], **OWNER)) == len(store.list_notifications(**OWNER)) == 1
    assert s.store.rows("SELECT remote_message_id FROM outbox") == [{"remote_message_id": "om_success"}]

    run_task(store, task, value="other")
    s.schedules.enqueue()
    s.store.execute("UPDATE outbox SET first_attempt_at=1 WHERE status='pending'")
    asyncio.run(s.deliver())
    assert run_row(store, task)["feishu_status"] == "uncertain"
    assert s.transport.command.await_count == 2


def test_routes_reject_wrong_scope_and_changed_preview(scheduled_station, monkeypatch):
    store, service, manager = scheduled_station
    app = FastAPI()
    app.include_router(routes.router)
    path = "/api/scheduled-tasks"

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            payload = dict(SPEC, workspace_id="w", feishu_scope="untrusted", sender="ou_fake", chat="oc_group")
            for bad in ({"notify_feishu": "false"}, {"notify_feishu": 1}, {"workspace_id": "wrong"},
                        {"schedule_type": "delay", "schedule": {"delay_seconds": 20}, "notification_policy": "always"}):
                assert (await client.post(path, json={**payload, **bad})).status_code == 400
            choice = (await client.get(path)).json()["feishu"]["revision"]
            assert choice and "ou_me" not in choice
            preview = (await client.post(path, json={**payload, "feishu_revision": choice})).json()
            assert preview["preview"]["notify_feishu"] and "feishu_scope" not in str(preview)
            assert "ou_fake" not in str(preview)
            owner = api.owner_key("t", "u")
            saved = manager.get(owner)
            service.config.users = {"ou_new": Binding(**SCOPE)}
            manager.save(owner, dict(saved, sender="ou_new"))
            service.diagnostic_scope = manager.scope(manager.get(owner))
            result = await client.post(path, json={"confirmation_token": preview["confirmation_token"]})
            assert result.status_code == 400
            assert store.list_tasks(**OWNER) == []
            preview = (await client.post(path, json=payload)).json()
            result = await client.post(path, json={"confirmation_token": preview["confirmation_token"]})
            task = result.json()["task"]
            assert "ou_new" not in str(task) and "feishu_scope" not in str(task)
            channel = (await client.get(path)).json()["feishu"]
            assert channel["workspace_id"] == "w" and not channel["hint"]
            assert channel["revision"] and channel["revision"] != choice
            patched = await client.patch(path + "/" + task["id"], json={"notification_policy": "on_error"})
            assert patched.json()["task"]["notify_feishu"]
            fs.revoke_binding(manager, manager.get(owner))
            endpoint = path + "/" + task["id"]
            stale = {"expected_notify_feishu": True, "notify_feishu": True}
            assert (await client.patch(endpoint, json=stale)).status_code == 409
            stale = {"notify_feishu": True, "feishu_revision": choice}
            assert (await client.patch(endpoint, json=stale)).status_code == 409
            assert (await client.post(path, json={**payload, **stale})).status_code == 409
            assert not store.get_task(task["id"], **OWNER)["notify_feishu"]
            fresh = dict(stale, feishu_revision=channel["revision"], expected_notify_feishu=False)
            assert (await client.patch(endpoint, json=fresh)).json()["task"]["notify_feishu"]
            monkeypatch.setattr(routes, "require_current_user",
                                lambda _: SimpleNamespace(tenant_id="t", user_id="admin", role="admin"))
            admin = "/api/admin/scheduled-tasks/" + task["id"]
            assert (await client.patch(admin, json={"notify_feishu": True})).status_code == 403
            assert (await client.patch(path + "/" + task["id"], json={"notify_feishu": True})).status_code == 404
            assert (await client.post(path, json=payload)).status_code == 400
    asyncio.run(exercise())


def test_chat_tool_uses_preview_confirmation_and_preserves_choice(scheduled_station, monkeypatch):
    from tcode_agent.tools.base import ToolContext
    from tcode_agent.tools.builtin import scheduled_task as tools

    store, s, _ = scheduled_station
    monkeypatch.setattr(tools, "get_scheduled_task_store", lambda: store)
    tool = tools.ScheduledTaskTool()
    context = ToolContext(session_id="source", message_id="q", agent="build", abort=None, extra=SCOPE)

    async def exercise():
        draft = await tool.execute(dict(SPEC, action="prepare"), context)
        assert not draft.error and "站内和已绑定的飞书私聊" in draft.output
        assert not store.list_tasks(**OWNER)
        assert "ou_me" not in str(draft.metadata) and "_feishu_scope" not in str(draft.metadata)
        result = await tool.execute(dict(action="confirm", confirmation_token=draft.metadata["confirmation_token"]), context)
        task = result.metadata["task"]
        assert task["notify_feishu"] and task["source_session_id"] == "source"
        options = dict(action="update", task_id=task["id"], notification_policy="on_error")
        refused = await tool.execute(dict(options, notify_feishu=False), context)
        assert refused.error and store.get_task(task["id"], **OWNER)["notify_feishu"]
        updated = await tool.execute(dict(options, confirmed=True), context)
        assert updated.metadata["task"]["notify_feishu"]
        assert updated.metadata["task"]["notification_policy"] == "on_error"
        off = await tool.execute(dict(options, confirmed=True, notify_feishu=False), context)
        assert not off.metadata["task"]["notify_feishu"]
        default = await tool.execute({k: v for k, v in dict(SPEC, action="prepare").items()
                                      if k != "notify_feishu"}, context)
        assert not default.metadata["preview"]["notify_feishu"] and "仅站内通知" in default.output
        s.transport.command.assert_not_called()
    asyncio.run(exercise())


def test_no_stale_input_and_no_changes_to_chat_or_history():
    from tcode_agent.harness.prompt_builder import _scheduled_observation_start
    from tcode_agent.types import Message

    old = Message(role="assistant", content="old")
    marked = Message(role="user", content="now", metadata={"scheduled_observation": True})
    current = Message(role="tool", content="latest")
    messages = [old, marked, current]
    saved = SimpleNamespace(metadata={"scheduled_task_session": True})
    agent = SimpleNamespace(_existing_session=saved)
    assert _scheduled_observation_start(agent, messages) == 1
    assert messages == [old, marked, current]
    assert _scheduled_observation_start(SimpleNamespace(), messages) is None
    assert _scheduled_observation_start(agent, [*messages, Message(role="user", content="chat")]) is None
    assert _scheduled_observation_start(agent, [old]) is None


def test_bad_binding_and_foreign_workdir_do_not_leak(scheduled_station, tmp_path, monkeypatch):
    store, s, manager = scheduled_station
    with pytest.raises(ScheduleValidationError, match="工作区"):
        store.create_task(normalize_task_spec(dict(SPEC, workdir=str(tmp_path / "foreign"))), **SCOPE)
    task = store.create_task(normalize_task_spec(SPEC), **SCOPE)
    with pytest.raises(ScheduleValidationError):
        store.update_task(task["id"], {"workdir": str(tmp_path / "foreign")}, **OWNER)
    for owner in ({**SCOPE, "tenant_id": "other"}, {**SCOPE, "user_id": "other"}, {**SCOPE, "workspace_id": "other"}):
        with pytest.raises(ScheduleValidationError):
            store.create_task(normalize_task_spec(SPEC), **owner)
    run_task(store, task)
    original = s.config.users
    s.config.users = {"ou_someone_else": Binding(**SCOPE)}
    asyncio.run(s.deliver())
    assert not s.store.rows("SELECT id FROM outbox")
    s.config.users = original
    s.config.direct_messages = False
    with pytest.raises(ScheduleValidationError):
        store.create_task(normalize_task_spec(SPEC), **SCOPE)
    asyncio.run(s.deliver())
    s.transport.command.assert_not_called()
    s.config.direct_messages = True
    with monkeypatch.context() as m:
        m.setattr(fs, "named_site", lambda: True)
        with pytest.raises(ScheduleValidationError):
            store.create_task(normalize_task_spec(SPEC), **SCOPE)
        asyncio.run(s.deliver())
    s.transport.command.assert_not_called()
    asyncio.run(s.deliver())
    assert run_row(store, task)["feishu_status"] == "sent"


def test_content_is_bounded_and_errors_never_include_raw_output():
    row = dict(kind="task_succeeded", notification_reason="first", title="检查 /Users/personal/secret/file",
               content='密码 /bind 0987654321\n{"app_secret":"my long password"}\napi_key=hidden987\n'
                       'Bearer ABCDEFGHij123\nsk-1234567890\n/home/me/private/test.txt\n' + "甲" * 4000)
    text = fs.notification_text(row)
    assert len(text) <= 1800 and "查看完整结果" in text
    for private in ("0987654321", "my long password", "hidden987", "ABCDE", "1234567890", "/home/me", "/Users"):
        assert private not in text
    for kind in ("task_failed", "task_interrupted", "task_uncertain", "task_partial", "task_blocked"):
        assert "sensitive" not in fs.notification_text(dict(row, kind=kind, content="sensitive"))


@pytest.mark.parametrize("name", [None, "每日检查：摘要"])
def test_later_opt_in_sends_only_custom_titles(scheduled_station, name):
    store, service, _ = scheduled_station
    app = FastAPI()
    app.include_router(routes.router)
    url = "/api/scheduled-tasks"
    instruction = "private-marker-" * 8

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            form = dict(SPEC, workspace_id="w", notify_feishu=False, name=name, instruction=instruction)
            preview = (await client.post(url, json=form)).json()
            created = (await client.post(url, json={"confirmation_token": preview["confirmation_token"]})).json()["task"]
            assert created["name"] == (name or instruction[:60])
            choice = (await client.get(url)).json()["feishu"]["revision"]
            updated = await client.patch(url + "/" + created["id"], json={
                "notify_feishu": True, "expected_notify_feishu": False, "feishu_revision": choice,
            })
            updated.raise_for_status()
            task = updated.json()["task"]
            assert task["name"] == created["name"] and task["next_run_at"] == created["next_run_at"]
            run_task(store, task, status="failed")
            await service.deliver()
            body = json.loads(service.transport.command.await_args.args[6])
            text = json.loads(body["content"])["text"]
            assert "private-marker" not in text and "执行失败" in text and (name or "定时任务") in text
            assert created["name"] in store.list_notifications(**OWNER)[0]["title"]

    asyncio.run(exercise())


def test_old_auto_title_stays_private_after_edit_and_during_retry(scheduled_station):
    store, service, _ = scheduled_station
    task = store.create_task(normalize_task_spec(dict(SPEC, name="old-marker", instruction="old-marker")), **SCOPE)
    run_task(store, task)
    service.schedules.enqueue()
    edited = store.update_task(task["id"], {"instruction": "new-marker"}, **OWNER)
    run_task(store, edited, value="changed")
    asyncio.run(service.deliver())
    asyncio.run(service.deliver())
    assert service.transport.command.await_count == 2
    assert "-marker" not in str(service.transport.command.await_args_list)


def test_pending_order_is_per_task_and_unnamed_titles_do_not_copy_instructions(scheduled_station):
    store, s, _ = scheduled_station
    checking = store.create_task(normalize_task_spec(dict(SPEC, name=None, instruction="私有执行指令")), **SCOPE)
    another = store.create_task(normalize_task_spec(SPEC), **SCOPE)
    run_task(store, checking, value="before")
    s.transport.command.side_effect = TimeoutError()
    asyncio.run(s.deliver())
    s.store.execute("UPDATE outbox SET retry_at=9999999999")
    s.transport.command.side_effect = None
    run_task(store, checking, value="after")
    run_task(store, another, value="independent")
    asyncio.run(s.deliver())
    assert run_row(store, another)["feishu_status"] == "sent"
    assert all(row["feishu_status"] == "pending" for row in store.list_runs(checking["id"], **OWNER))
    s.store.execute("UPDATE outbox SET retry_at=0")
    asyncio.run(s.deliver())
    asyncio.run(s.deliver())
    texts = [json.loads(json.loads(c.args[6])["content"])["text"] for c in s.transport.command.await_args_list]
    assert [text.splitlines()[-1] for text in texts] == ["before", "independent", "before", "after"]
    assert "私有执行指令" not in str(texts)


@pytest.mark.parametrize("receipt", [True, False])
def test_disable_during_post_only_accepts_a_matching_late_receipt(scheduled_station, receipt):
    store, s, _ = scheduled_station
    task = store.create_task(normalize_task_spec(SPEC), **SCOPE)
    run_id = run_task(store, task)["run_id"]

    async def in_flight(*args):
        store.update_task(task["id"], {"notify_feishu": False}, **OWNER)
        store.settle_feishu(run_id, "different-binding", "sent")
        row = run_row(store, task)
        assert row["feishu_status"] == "uncertain" and "feishu_attempt_scope" not in row
        if receipt:
            return {"message_id": "om_confirmed"}
        raise TimeoutError()

    s.transport.command.side_effect = in_flight
    asyncio.run(s.deliver())
    s.store.execute("UPDATE outbox SET retry_at=0")
    asyncio.run(s.deliver())
    assert run_row(store, task)["feishu_status"] == ("sent" if receipt else "uncertain")
    assert not store.get_task(task["id"], **OWNER)["notify_feishu"]
    s.transport.command.assert_awaited_once()


@pytest.mark.parametrize("shutdown", [False, True])
def test_slow_post_does_not_block_ping_or_outlive_shutdown(scheduled_station, shutdown):
    store, service, _ = scheduled_station
    task = store.create_task(normalize_task_spec(SPEC), **SCOPE)
    run_task(store, task)

    async def exercise():
        entered, release, sent, exited = (asyncio.Event() for _ in range(4))

        async def delayed(*args):
            entered.set()
            try:
                await release.wait()
                return {"message_id": "om_delayed"}
            finally:
                exited.set()

        service.transport.command.side_effect = delayed
        service.transport.send = AsyncMock(side_effect=lambda *args: sent.set())
        service.tasks.append(asyncio.create_task(service.loop(service.deliver, 0.01)))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            service.receive(dict(message_id="om_ping", sender_id="ou_me", chat_id="oc_direct",
                                 sender_type="user", chat_type="p2p", content="/ping"))
            await service.dispatch()
            await asyncio.wait_for(sent.wait(), 2)
            assert not exited.is_set()
            assert run_row(store, task)["feishu_status"] == "pending"
            if not shutdown:
                release.set()
                await asyncio.wait_for(exited.wait(), 2)
        finally:
            await asyncio.wait_for(service.close(), 2)
        assert exited.is_set()
        service.transport.command.assert_awaited_once()
        service.transport.send.assert_awaited_once()
        assert run_row(store, task)["feishu_status"] == ("pending" if shutdown else "sent")

    asyncio.run(exercise())


def test_interactive_reply_is_not_blocked_by_scheduled_outage(scheduled_station):
    store, s, _ = scheduled_station
    task = store.create_task(normalize_task_spec(SPEC), **SCOPE)
    run_task(store, task)
    s.schedules.enqueue()
    s.transport.command.side_effect = TimeoutError()
    asyncio.run(s.deliver())
    s.transport.send = AsyncMock()
    s.receive(dict(message_id="om_ping", sender_id="ou_me", chat_id="oc_direct",
                   sender_type="user", chat_type="p2p", content="/ping"))
    asyncio.run(s.dispatch())
    asyncio.run(s.deliver())
    assert run_row(store, task)["feishu_status"] == "pending"
    s.transport.send.assert_awaited_once()
