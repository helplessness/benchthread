"""Exercise the production scheduled executor through SQLite and chat notification."""
import asyncio
import time
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from tcode_agent.scheduled_tasks.service import ScheduledTaskService
from tcode_agent.scheduled_tasks.store import ScheduledTaskStore


@pytest.mark.parametrize("outcome,body,kind,expected,label", [
    ("blocked", "缺少输入，无法执行", "delay", "blocked", "受阻"),
    ("partial", "已完成摘要，附件未生成", "daily", "partial", "部分完成"),
    ("completed", "本周的摘要", "delay", "succeeded", "完成"),
    ("completed", " ", "delay", "failed", "失败"),
    ("", "没有本轮状态", "delay", "failed", "失败"),
    ("error", "执行器异常", "daily", "failed", "失败"),
])
def test_scheduled_agent_outcome(tmp_path, monkeypatch, outcome, body, kind, expected, label):
    app = import_module("tcode_agent.server.app")
    owner = {"tenant_id": "tenant", "user_id": "user"}
    store = ScheduledTaskStore(tmp_path / "schedule.sqlite")
    task = store.create_task({
        "name": "摘要", "instruction": "整理资料", "source_session_id": "chat",
        "schedule_type": kind, "schedule": {"time": "12:00"},
        "next_run_at": time.time() - 5, "workdir": str(tmp_path),
    }, workspace_id="ws", **owner)
    session = SimpleNamespace(messages=[])
    monkeypatch.setattr(app.SessionManager, "get", AsyncMock(return_value=session))
    monkeypatch.setattr(app.SessionManager, "update", AsyncMock())
    append = AsyncMock()
    monkeypatch.setattr(app, "_append_message_to_session", append)
    monkeypatch.setattr(app, "_initialize_chat_turn_runtime", AsyncMock())
    monkeypatch.setattr(app.ServerState, "get_or_create_session", lambda *a, **kw: {})
    agent = Mock(messages=[], agent_info=app.BuiltinAgents.get("build"))
    agent._last_outcome_status = outcome
    agent.run = AsyncMock(return_value=SimpleNamespace(content=body))
    if outcome == "error":
        agent.run.side_effect = RuntimeError(body)
    monkeypatch.setattr(app.ServerState, "get_or_create_agent", lambda *a: agent)
    scheduler = ScheduledTaskService(store)
    scheduler.set_executor(app._execute_scheduled_agent_task)
    scheduler.set_completion_notifier(app._notify_scheduled_task_completion)
    claim, = store.claim_due()
    result = asyncio.run(scheduler.execute_claim_and_wait(claim))

    run, = store.list_runs(task["id"], **owner)
    notification, = store.list_notifications(**owner)
    assert run["status"] == result["task"]["last_status"] == expected
    assert label in notification["title"]
    chat = append.await_args.args[1].content
    assert label in chat
    reason = body if body.strip() else "没有返回可交付结果"
    assert reason in (run["error"] or run["output"])
    assert reason in notification["content"] and reason in chat
    assert result["task"]["status"] == ("active" if kind == "daily" else
                                        "completed" if expected == "succeeded" else expected)
    if kind == "daily":
        assert result["task"]["next_run_at"] > time.time()
    assert not store.claim_due()
    agent.run.assert_awaited_once()


OWNER = {"tenant_id": "tenant", "user_id": "user"}


def _due_task(store, kind="delay"):
    return store.create_task({
        "name": "测试", "instruction": "处理合成文本", "schedule_type": kind,
        "schedule": {"time": "12:00"}, "next_run_at": time.time() - 5,
    }, workspace_id="ws", **OWNER)


@pytest.mark.parametrize("kind", ["delay", "daily"])
def test_restart_skips_interrupted_occurrence_and_rejects_late_result(tmp_path, kind):
    path = tmp_path / "tasks.sqlite"
    store = ScheduledTaskStore(path)
    task = _due_task(store, kind)
    old, = store.claim_due()
    restarted = ScheduledTaskStore(path)
    assert restarted.recover_interrupted() == 1
    assert restarted.recover_interrupted() == 0
    assert restarted.claim_due() == []
    run, = restarted.list_runs(task["id"], **OWNER)
    current = restarted.get_task(task["id"], **OWNER)
    assert run["status"] == current["last_status"] == "interrupted"
    assert "不会自动重跑" in run["error"]
    if kind == "daily":
        assert current["status"] == "active" and current["next_run_at"] > time.time()
    else:
        assert current["status"] == "interrupted" and current["next_run_at"] is None
    new = restarted.claim_now(task["id"], **OWNER)
    with pytest.raises(RuntimeError, match="迟到"):
        store.finish_run(old["run_id"], run_status="succeeded")
    assert restarted.get_task(task["id"], **OWNER)["claimed_at"] is not None
    restarted.finish_run(new["run_id"], run_status="succeeded", preserve_schedule=True)


@pytest.mark.parametrize("kind", ["at", "delay"])
@pytest.mark.parametrize("trigger", ["manual", "retry"])
def test_restart_preserves_future_one_off_schedule_after_early_execution(tmp_path, kind, trigger):
    path = tmp_path / "tasks.sqlite"
    store = ScheduledTaskStore(path)
    scheduled_for = time.time() + 3600
    task = store.create_task({
        "name": "测试", "instruction": "处理合成文本", "schedule_type": kind,
        "schedule": {"run_at": scheduled_for}, "next_run_at": scheduled_for,
    }, workspace_id="ws", **OWNER)
    early = store.claim_now(task["id"], trigger=trigger, **OWNER)
    restarted = ScheduledTaskStore(path)
    assert restarted.recover_interrupted() == 1
    current = restarted.get_task(task["id"], **OWNER)
    assert current["status"] == "active"
    assert current["last_status"] == "interrupted"
    assert current["next_run_at"] == scheduled_for
    assert restarted.claim_due(now_ts=scheduled_for - 1) == []
    due, = restarted.claim_due(now_ts=scheduled_for)
    assert due["run_id"] != early["run_id"] and due["trigger"] == "scheduled"
    assert restarted.claim_due(now_ts=scheduled_for) == []


@pytest.mark.parametrize("action", ["pause", "update", "delete"])
def test_mutation_cannot_clear_concurrent_claim(tmp_path, monkeypatch, action):
    path = tmp_path / "tasks.sqlite"
    store = ScheduledTaskStore(path)
    scheduler = ScheduledTaskStore(path)
    task = _due_task(store)
    read = store.get_task

    def read_then_claim(*args, **kwargs):
        row = read(*args, **kwargs)
        claim, = scheduler.claim_due()
        assert claim["task"]["id"] == task["id"]
        return row

    monkeypatch.setattr(store, "get_task", read_then_claim)
    with pytest.raises(RuntimeError, match="正在执行"):
        if action == "pause":
            store.set_status(task["id"], "paused", **OWNER)
        elif action == "update":
            store.update_task(task["id"], {"name": "new"}, **OWNER)
        else:
            store.delete_task(task["id"], **OWNER)
    assert read(task["id"], **OWNER)["claimed_at"] is not None
    with pytest.raises(RuntimeError, match="正在执行"):
        scheduler.claim_now(task["id"], **OWNER)


def test_scheduler_retries_transient_claim_error_without_restarting(tmp_path, monkeypatch):
    import sqlite3

    async def scenario():
        store = ScheduledTaskStore(tmp_path / "schedule.sqlite")
        service = ScheduledTaskService(store, poll_interval=0.1)
        retried = asyncio.Event()
        claim = Mock(side_effect=[sqlite3.OperationalError("database is locked"), []])

        def claim_once(**kwargs):
            result = claim(**kwargs)
            retried.set()
            return result

        monkeypatch.setattr(store, "claim_due", claim_once)
        await service.start()
        try:
            await asyncio.wait_for(retried.wait(), 2)
            assert service.running and claim.call_count == 2
        finally:
            await service.stop()

    asyncio.run(scenario())


def test_claimed_task_conflicts_return_http_409(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from tcode_agent.server import scheduled_tasks_api as api

    store = ScheduledTaskStore(tmp_path / "conflicts.sqlite")
    task = _due_task(store, "daily")
    store.claim_due()
    monkeypatch.setattr(api, "get_scheduled_task_store", lambda: store)
    for function in ("require_current_user", "_admin_user"):
        monkeypatch.setattr(api, function, lambda _: SimpleNamespace(**OWNER))
    app = FastAPI()
    app.include_router(api.router)
    with TestClient(app) as client:
        for scope in ("/api", "/api/admin"):
            url = f"{scope}/scheduled-tasks/{task['id']}"
            for method, suffix in (("DELETE", ""), ("POST", "/pause"), ("POST", "/resume")):
                response = client.request(method, url + suffix)
                assert response.status_code == 409, response.text
                assert "执行" in response.json()["detail"]
    assert store.get_task(task["id"], **OWNER)["claimed_at"] is not None
