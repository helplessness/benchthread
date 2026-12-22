"""Feishu onboarding and owner-scoped receipts. No external traffic or real credentials."""
import asyncio
import json
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException, Response

from tcode_agent.server import feishu_api as api, feishu_diagnostics as diag, feishu_registration as qr
from tcode_agent.server.feishu_runtime import Binding, FeishuConfig, FeishuService, LarkCLI, Store


def begin_response(**changes):
    return dict({
        "verification_uri_complete": "https://open.feishu.cn/page/launcher?user_code=TEST-ONLY&untrusted=ignored",
        "device_code": "server-only", "expires_in": 3600, "interval": 3,
    }, **changes)


def test_scan_lifetime_and_owner(station, monkeypatch):
    async def run():
        exchange = AsyncMock(side_effect=[
            begin_response(), {"error": "authorization_pending"}, {"error": "slow_down"},
            httpx.ConnectError("offline"), {"client_id": "cli_test", "client_secret": "private"},
            begin_response(), begin_response(verification_uri_complete="https://invalid.example/page/launcher?user_code=abcd"),
        ])
        monkeypatch.setattr(qr, "exchange", exchange)
        scans = qr.Registrations()
        started = await scans.begin("A")
        assert "untrusted" not in started["url"] and "server-only" not in json.dumps(started)
        attempt = started["id"]
        item = scans.require("A", attempt)
        assert 590 <= item.expires_at - qr.time.time() <= 600
        with pytest.raises(HTTPException) as foreign:
            await scans.poll("B", attempt)
        assert foreign.value.status_code == 410
        assert not (await scans.poll("A", attempt))["app_id"]
        assert exchange.await_count == 1
        for interval in (3, 8):
            item.next_poll = 0
            assert (await scans.poll("A", attempt)) == {"app_id": "", "interval": interval}
        item.next_poll = 0
        with pytest.raises(HTTPException) as offline:
            await scans.poll("A", attempt)
        assert offline.value.status_code == 502
        item.next_poll = 0
        result = await scans.poll("A", attempt)
        assert result == {"app_id": "cli_test", "interval": 8}
        assert not item.device and "private" not in repr(item)
        newer = await scans.begin("A")
        assert not item.secret and item.timer.cancelled()
        scans.discard("A", attempt)
        fresh = scans.require("A", newer["id"])
        fresh.expires_at = 0
        with pytest.raises(HTTPException) as expired:
            await scans.poll("A", newer["id"])
        assert expired.value.status_code == 410 and not scans.pending
        with pytest.raises(HTTPException) as bad_link:
            await scans.begin("A")
        assert bad_link.value.status_code == 502 and not scans.pending
    asyncio.run(run())


def test_scan_restricts_existing_app(station, monkeypatch):
    async def run():
        scans = qr.Registrations()
        monkeypatch.setattr(qr, "exchange", AsyncMock(side_effect=[
            begin_response(), {"client_id": "cli_other", "client_secret": "private"},
        ]))
        qr_info = await scans.begin("owner", "cli_chosen")
        assert "clientID=cli_chosen" in qr_info["url"]
        scans.pending["owner"].next_poll = 0
        with pytest.raises(HTTPException) as wrong_app:
            await scans.poll("owner", qr_info["id"])
        assert wrong_app.value.status_code == 409 and not scans.pending
    asyncio.run(run())


def test_cancel_inflight_authorization_and_deny(station, monkeypatch):
    async def run():
        scans = qr.Registrations()
        gate = asyncio.Event()

        async def exchange(action, **kwargs):
            if action == "begin":
                return begin_response()
            await gate.wait()
            return {"client_id": "cli_test", "client_secret": "private"}

        monkeypatch.setattr(qr, "exchange", exchange)
        old = (await scans.begin("A"))["id"]
        scans.pending["A"].next_poll = 0
        poll = asyncio.create_task(scans.poll("A", old))
        await asyncio.sleep(0)
        assert scans.pending["A"].polling
        fresh = (await scans.begin("A"))["id"]
        gate.set()
        with pytest.raises(HTTPException) as cancelled:
            await poll
        assert cancelled.value.status_code == 410
        assert not scans.require("A", fresh).secret
        scans.pending["A"].next_poll = 0
        monkeypatch.setattr(qr, "exchange", AsyncMock(return_value={"error": "access_denied"}))
        with pytest.raises(HTTPException) as rejected:
            await scans.poll("A", fresh)
        assert rejected.value.status_code == 403 and not scans.pending
    asyncio.run(run())


def test_scan_save_verifies_and_preserves_binding(station, monkeypatch):
    from tcode_agent.server import agui_api

    async def run():
        m = api.Manager(station / ("long" * 25) / "integrations")
        monkeypatch.setattr(api, "manager", lambda: m)
        monkeypatch.setattr(api, "owner_of", lambda name: (name, SimpleNamespace(tenant_id="t", user_id=name)))
        monkeypatch.setattr(agui_api, "_workspace_path", lambda *args: station)
        old = dict(tenant_id="t", user_id="a", workspace_id="w", app_id="cli_test", bot_id="ou_bot",
                   generation="v1", sender="ou_me", enabled=False, chats=[], profile="old")
        m.save("a", old)
        (m.root / "old").mkdir()
        verify = AsyncMock(side_effect=[ValueError("private"), None])
        monkeypatch.setattr(api, "verify_secret", verify)
        monkeypatch.setattr(qr, "exchange", AsyncMock(side_effect=[
            begin_response(), {"client_id": "cli_test", "client_secret": "private"},
        ]))
        monkeypatch.setattr(LarkCLI, "raw", AsyncMock(side_effect=[
            json.dumps({"appId": "cli_test", "identities": {"bot": {"verified": True}}}),
            json.dumps({"code": 0, "bot": {"open_id": "ou_bot"}}),
        ]))
        try:
            response = Response()
            attempt = (await api.start_registration("a", response))["id"]
            assert response.headers["Cache-Control"] == "no-store"
            m.registrations.pending["a"].next_poll = 0
            assert "private" not in json.dumps(await api.poll_registration(attempt, "a", response))
            save = api.Setup(app_id="cli_test", workspace_id="w", registration_id=attempt)
            with pytest.raises(HTTPException):
                await api.configure(save.model_copy(update={"app_id": "cli_other"}), "a")
            with pytest.raises(HTTPException):
                await api.configure(save, "b")
            with pytest.raises(HTTPException) as failure:
                await api.configure(save, "a")
            assert "private" not in failure.value.detail and m.get("a") == old
            assert (m.root / "old").exists()
            data = await api.configure(save, "a")
            assert "private" not in json.dumps(data) and data["bound"] and not data["enabled"]
            assert "private" not in json.dumps(m.get("a"))
            assert m.get("a")["generation"] == old["generation"]
            assert not m.registrations.pending and not (m.root / "old").exists()
            path = m.root / m.get("a")["profile"]
            assert (path / "app-secret").read_text() == "private"
            if os.name == "posix":
                assert (path / "app-secret").stat().st_mode & 0o777 == 0o600
                alias = Path(m.cli(m.get("a")).env["LARKSUITE_CLI_CONFIG_DIR"])
                assert alias.resolve() == path.resolve() and len(os.fsencode(alias / "events/cli_test/bus.sock")) <= 103
            with pytest.raises(HTTPException) as reused:
                await api.configure(save, "a")
            assert reused.value.status_code == 410
        finally:
            await m.close()
    asyncio.run(run())


def message(mid="om_1", text="/ping", **kwargs):
    return dict({"message_id": mid, "chat_id": "oc_chat", "sender_id": "ou_me",
                 "sender_type": "user", "chat_type": "p2p", "content": text}, **kwargs)


@pytest.fixture
def service(station):
    store = Store(station / "feishu-cli_test.sqlite")
    binding = Binding(tenant_id="t", user_id="a", workspace_id="w")
    config = FeishuConfig(app_id="cli_test", bot_id="ou_bot", users={"ou_me": binding}, chats=["oc_chat"])
    client = SimpleNamespace(send=AsyncMock(), status_message=AsyncMock(return_value="om_reply"))
    backend = SimpleNamespace(submit=AsyncMock(return_value="g"))
    s = FeishuService(config, store, backend, client)
    s.diagnostic_scope, s.namespace = "a", "ns:"
    try:
        yield s
    finally:
        store.close()


def test_private_probe_no_model_duplicate_or_new_session(service):
    async def run():
        s = service
        s.receive(message())
        s.receive(message(), source="backfill")
        s.receive(message("om_group", chat_type="group", mentions=[{"id": "ou_bot"}]))
        await s.dispatch()
        s.backend.submit.assert_not_called()
        assert not s.store.rows("SELECT * FROM dm_sessions")
        assert not s.store.rows("SELECT * FROM cursors WHERE key LIKE 'active:%'")
        s.transport.send.side_effect = [RuntimeError("network"), None]
        await s.deliver()
        ignored, retry = diag.recent(s.store.db, "a")
        assert ignored["reason"] == "ping_private" and retry["source"] == "live"
        assert retry["attempts"] == 1 and retry["retry_at"] > 0 and retry["delivery"] == "retrying"
        s.store.execute("UPDATE outbox SET retry_at=0")
        await s.deliver()
        await s.deliver()
        assert s.transport.send.await_count == 2
        assert s.transport.send.await_args_list[0] == s.transport.send.await_args_list[1]
        sent = diag.recent(s.store.db, "a")[1]
        assert sent["delivery"] == "sent" and sent["delivered_at"] >= sent["received_at"]
        assert not diag.recent(s.store.db, "b")
    asyncio.run(run())


def test_task_receipt_tracks_only_final_and_same_reply(service):
    async def run():
        s = service
        s.receive(message(text="sensitive text"), source="backfill")
        await s.dispatch()
        await s.deliver()
        convo = s.store.rows("SELECT * FROM conversations")[0]
        trace = lambda: diag.recent(s.store.db, "a")[0]
        assert trace()["stage"] == "accepted" and trace()["session_number"] == 1
        assert trace()["source"] == "backfill"
        s.observe_progress(convo, {"request_turns": {"g": {"state": "running"}}})
        assert trace()["stage"] == "running" and trace()["delivery"] == "pending"
        s.observe_progress(convo, {"messages": [{"id": "draft", "content": "wrong"}, {"id": "final", "content": "answer"}],
                                   "request_turns": {"g": {"state": "completed", "final_message_id": "final"}}})
        await s.deliver()
        assert trace()["stage"] == "completed" and trace()["delivery"] == "sent"
        assert s.transport.status_message.await_args.args[1:] == ("answer", "task-status:om_1", "om_reply")
        assert s.transport.status_message.await_count == 2 and len(s.store.rows("SELECT * FROM outbox")) == 1
        assert all(value not in json.dumps(trace()) for value in ("sensitive", "answer", "om_1", "ou_me", "oc_chat"))
    asyncio.run(run())


def test_ignored_redacted_binding_and_bounded_history(service):
    s = service
    s.on_event = lambda event: event["content"].startswith("/bind")
    s.receive(message(text="/bind hidden"))
    s.receive(message("om_bind", "@_user_1 /bind hidden", chat_type="group",
                      mentions=[{"id": "ou_bot", "key": "@_user_1"}]))
    s.receive(message("om_foreign", "private", sender_id="ou_foreign"))
    s.receive(message("om_denied", "private", chat_type="group", chat_id="oc_elsewhere"))
    s.receive(message("om_mention", "private", chat_type="group"))
    assert {r["reason"] for r in diag.recent(s.store.db, "a")} == {"other_sender", "chat_denied", "not_mentioned"}
    assert not s.store.rows("SELECT * FROM inbox")
    stored = json.dumps(s.store.rows("SELECT * FROM message_receipts"))
    assert all(value not in stored for value in ("om_foreign", "private", "hidden", "ou_foreign", "oc_elsewhere"))
    for i in range(205):
        s.receive(message(f"om_repeat{i}", "", chat_type="group"))
    assert len(diag.recent(s.store.db, "a")) == 20
    assert len(s.store.rows("SELECT * FROM message_receipts")) == 200


def test_history_failure_does_not_block_private_recovery(service, monkeypatch, station):
    from tcode_agent.server import agui_api

    async def run():
        s = service
        s.config.chats = ["oc_group"]
        s.receive(message())
        for key in ("history:oc_group", "history:oc_chat"):
            s.store.set_cursor(key, "1")
        private = {"items": [{"sender": {"id": "ou_me", "sender_type": "user"},
                              "chat_id": "oc_chat", "message_id": "om_2", "msg_type": "text",
                              "body": {"content": json.dumps({"text": "/ping"})}}]}
        s.transport.command = AsyncMock(side_effect=[RuntimeError("private"), private, {}, private])
        monkeypatch.setattr(api, "manager", lambda: SimpleNamespace(
            get=lambda _: {"workspace_id": "w"}, services={"a": s}, receipts=lambda _: diag.recent(s.store.db, "a")))
        monkeypatch.setattr(api, "owner_of", lambda name: (name, None))
        monkeypatch.setattr(agui_api, "_workspace_path", lambda *args: station)
        await s.backfill()
        report = await api.message_diagnostics("a", Response())
        assert report["history_retrying"] and "private" not in json.dumps(report)
        assert s.store.cursor("history:oc_group") == "1" and s.store.cursor("history:oc_chat") != "1"
        assert [x["source"] for x in report["messages"]] == ["backfill", "live"]
        await s.backfill()
        assert not (await api.message_diagnostics("a", Response()))["history_retrying"]
        assert s.store.cursor("history:oc_group") != "1"
        assert len(s.store.rows("SELECT * FROM outbox")) == 2
        s.backend.submit.assert_not_called()
    asyncio.run(run())


def test_prior_delivery_skips_only_exact_event_without_advancing_chat(service, monkeypatch, station):
    s = service
    monkeypatch.setenv("TCODE_CONFIG_ROOT", str(station))
    assert not diag.prior_deliveries()
    mid = "om_past"
    prior = diag.delivery_hash("cli_test", "ou_me", "oc_chat", mid)
    assert prior != diag.delivery_hash("cli_other", "ou_me", "oc_chat", mid)
    assert prior != diag.delivery_hash("cli_test", "ou_other", "oc_chat", mid)
    assert prior != diag.delivery_hash("cli_test", "ou_me", "oc_other", mid)
    (station / "feishu-delivered.sha256").write_text(f"invalid\n{prior}\n{prior}\n")
    s.prior_deliveries = diag.prior_deliveries()
    assert s.prior_deliveries == {prior}
    s.store.set_cursor("history:oc_chat", "1")
    for source in ("backfill", "live"):
        s.receive(message(mid, "sensitive"), source=source)
    assert not s.store.rows("SELECT * FROM inbox") and not s.store.rows("SELECT * FROM dm_sessions")
    assert diag.recent(s.store.db, "a")[0]["reason"] == "already_delivered"
    assert s.store.cursor("history:oc_chat") == "1"
    s.receive(message("om_unanswered", "sensitive"), source="backfill")
    assert s.store.rows("SELECT id FROM inbox") == [{"id": "om_unanswered"}]
    assert s.store.cursor("history:oc_chat") == "1"


def test_workspace_switch_keeps_previous_dm_separate(service):
    s = service
    s.receive(message(text="first"))
    s.config.users["ou_me"].workspace_id = "two"
    s.diagnostic_scope = "b"
    s.receive(message("om_2", "second"))
    s.config.users["ou_me"].workspace_id = "w"
    s.diagnostic_scope = "a"
    s.receive(message("om_3", "third"))
    rows = s.store.rows("SELECT conversation FROM inbox ORDER BY rowid")
    assert rows[0] == rows[2] and rows[0] != rows[1]
    assert [item["session_number"] for item in diag.recent(s.store.db, "b")] == [2]
    assert [item["session_number"] for item in diag.recent(s.store.db, "a")] == [1, 1]


def test_stopped_service_and_old_schema(station):
    m = api.Manager(station / "integrations")
    data = dict(tenant_id="t", user_id="a", workspace_id="w", app_id="cli_test", generation="v1")
    m.save("a", data)
    path = station / "feishu-cli_test.sqlite"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE outbox (id TEXT PRIMARY KEY,conversation TEXT,target TEXT,text TEXT,status TEXT,attempts INTEGER,retry_at REAL)")
    db.close()
    assert m.receipts("a") == []
    store = Store(path)
    diag.record(store.db, m.scope(data), "om_1", "p2p", "live", "task", "unbound")
    store.close()
    assert m.receipts("a")[0]["reason"] == "unbound" and not m.receipts("b")
    m.save("a", dict(data, generation="v2"))
    assert m.receipts("a") == []
    asyncio.run(m.close())


def test_desktop_owner_is_not_an_enterprise_account(station, monkeypatch):
    from tcode_agent.maintenance.runtime import running
    from tcode_agent.server import auth, desktop_identity
    from tcode_agent.server.desktop_launcher import configure_environment
    from tcode_agent.server.feishu_runtime import TCodeBackend

    monkeypatch.setattr(os, "environ", os.environ.copy())
    configure_environment(station.parent, station, None)
    backend = TCodeBackend()
    with running(station, desktop=lambda owner, _: desktop_identity.prepare(owner)):
        user = auth.desktop_local_user()
        auth.ensure_auth_store()
        binding = Binding(tenant_id=user.tenant_id, user_id=user.user_id, workspace_id="w")
        request = backend.request({"binding": binding.model_dump_json()})
        assert auth.require_current_user(request) == user
        for change in (dict(user_id="other"), dict(tenant_id="other")):
            other = binding.model_copy(update=change)
            with pytest.raises(HTTPException) as denied:
                backend.request({"binding": other.model_dump_json()})
            assert denied.value.status_code == 403
        with auth._connect() as db:
            db.execute("UPDATE tenants SET status='disabled'")
            db.commit()
            with pytest.raises(HTTPException):
                backend.request({"binding": binding.model_dump_json()})
    with pytest.raises(HTTPException):
        backend.request({"binding": binding.model_dump_json()})
    monkeypatch.setenv("TCODE_DESKTOP_SINGLE_USER", "0")
    assert not auth.desktop_local_identity(user.tenant_id, user.user_id)


def test_connection_check_does_not_assume_event_delivery(service):
    async def run():
        s = service
        s.connection_status = "listening"
        cli = SimpleNamespace(verify=AsyncMock(), raw=AsyncMock(return_value=json.dumps({"apps": [
            {"app_id": "cli_other", "running": True, "consumers": [{"event_key": "im.message.receive_v1"}]},
            {"app_id": "cli_test", "running": True, "consumers": [{"event_key": "card.action.trigger"}]},
        ]})))
        report = await diag.check(cli, s.config, s, "w", True)
        assert [x["status"] for x in report["checks"]] == ["ok", "ok", "failed", "ok"]
        cli.verify.side_effect = FileNotFoundError()
        report = await diag.check(cli, s.config, None, "", False)
        assert [x["status"] for x in report["checks"]] == ["failed", "failed", "failed", "warn"]
        cli.verify.side_effect = IndexError("internal error")
        assert (await diag.check(cli, s.config, s, "w", True))["checks"][0]["status"] == "failed"
        assert not s.transport.send.called and not s.backend.submit.called
    asyncio.run(run())
