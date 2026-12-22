import asyncio
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from tcode_agent.scheduled_tasks import ScheduledTaskService, ScheduledTaskStore, normalize_task_spec
from tcode_agent.scheduled_tasks.notifications import ResultEvidence, agent_evidence
from tcode_agent.server import scheduled_tasks_api
from tcode_agent.types import Message, ToolCall, ToolState


OWNER = {"tenant_id": "team", "user_id": "user"}
SCOPE = {**OWNER, "workspace_id": "w"}
SPEC = dict(instruction="检查状态", schedule_type="daily", schedule={"time": "06:00"},
            timezone="Asia/Shanghai", source_session_id="chat")


@pytest.fixture
def store(tmp_path):
    return ScheduledTaskStore(tmp_path / "scheduled.sqlite")


def create(store, policy="always"):
    return store.create_task(normalize_task_spec(dict(SPEC, notification_policy=policy)), **SCOPE)


def evidence(value="OK", *, verified="VERIFIED", name="read", partial=False, tool_error=None):
    prior = Message(role="tool", content="failed earlier", error={"error": "ignored"})
    call = ToolCall(name, "transient", {"file_path": "status.txt"}, state=ToolState.COMPLETED,
                    output=value, error=tool_error, metadata={"truncated": partial, "hasMore": False})
    agent = SimpleNamespace(
        messages=[prior, Message(role="user", content="check", id="current"),
                  Message(role="tool", content=value, tool_calls=[call])],
        _last_outcome_validation={"verdict": "pass", "verification_status": verified},
    )
    return agent_evidence(agent, "current")


def test_only_complete_literal_readback_can_confirm_an_unchecked_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr("tcode_agent.guard.outcome_guard_enabled", lambda: False)
    call = ToolCall("read", "id", {"filePath": "report.txt"}, state=ToolState.COMPLETED,
                    output="1: a\n2: b", metadata={"totalLinesKnown": True, "truncated": False, "hasMore": False})
    validation = dict(verdict="pass", verification_status="UNVERIFIED", validator="terminal_fallback")
    agent = SimpleNamespace(
        messages=[Message(role="user", content="read", id="turn"),
                  Message(role="tool", content=call.output, tool_calls=[call])],
        _last_outcome_validation=validation,
    )

    def observed(instruction="读取 report.txt", output="a\nb"):
        return agent_evidence(agent, "turn", instruction=instruction, workdir=str(tmp_path), output=output)

    assert observed().confirmed and observed().observation
    assert observed(output="a") == ResultEvidence()
    assert observed("读取 report.txt 和 other.txt") == ResultEvidence()
    assert observed("读取 myreport.txt") == ResultEvidence()
    validation["validator"] = "actual_validator"
    assert observed() == ResultEvidence()
    validation["validator"] = "terminal_fallback"
    validation["findings"] = ["missing"]
    assert observed() == ResultEvidence()
    validation.pop("findings")
    call.arguments["filePath"] = "../report.txt"
    assert observed() == ResultEvidence()
    call.arguments["filePath"] = "report.txt"
    call.metadata["hasMore"] = True
    assert observed() == ResultEvidence()
    call.metadata["hasMore"] = False
    monkeypatch.setattr("tcode_agent.guard.outcome_guard_enabled", lambda: True)
    assert observed() == ResultEvidence()
    call.metadata = "broken receipt"
    assert observed() == ResultEvidence()


def test_actual_due_claim_keeps_advancing_through_suppressed_runs(store, monkeypatch):
    task = create(store, "on_change")
    service = ScheduledTaskService(store)
    notify = AsyncMock()
    service.set_completion_notifier(notify)

    async def run():
        due = task["next_run_at"]
        for value, reason in [("A", "first"), ("A", "unchanged"), ("B", "changed")]:
            monkeypatch.setattr("time.time", lambda: due + 1)
            claim, = store.claim_due()
            assert not store.claim_due()
            service.set_executor(AsyncMock(return_value=dict(status="completed", output=value, evidence=evidence(value))))
            result = await service.execute_claim_and_wait(claim)
            assert result["notification_reason"] == reason
            upcoming = store.get_task(task["id"], **OWNER)["next_run_at"]
            assert upcoming > due + 1
            due = upcoming
        assert len(store.list_runs(task["id"], **OWNER)) == 3
        assert notify.await_count == store.unread_count(**OWNER) == 2
    asyncio.run(run())


def test_on_change_suppresses_only_proven_stable_observations_and_does_not_rerun(store, monkeypatch):
    server = import_module("tcode_agent.server.app")
    source = SimpleNamespace(messages=[], display_messages=[])

    async def mutate(sid, update, **owner):
        assert sid == "chat" and owner == SCOPE
        return update(source)

    monkeypatch.setattr(server.SessionManager, "mutate", mutate)
    task = create(store, "on_change")
    sid = task["id"]
    cases = [
        ("first", "completed", "正常", evidence("A")),
        ("unchanged", "completed", "改写后的正常", evidence("A")),
        ("changed", "completed", "改写后的正常", evidence("B")),
        ("uncertain", "completed", "改写后的正常", evidence("B", verified="UNVERIFIED")),
        ("first", "completed", "恢复", evidence("B")),
        ("exception", "blocked", "缺少访问权限", evidence("B")),
        ("exception", "partial", "不完整", evidence("B")),
        ("exception", "failed", "出错", evidence("B")),
        ("exception", "completed", "", evidence("B")),
        ("first", "completed", "恢复", evidence("B")),
        ("no_comparison", "completed", "无可核对结果", evidence(name="other")),
        ("uncertain", "completed", "不能确认", None),
    ]

    async def run():
        deliveries = 0
        for index, (expected, status, output, observed) in enumerate(cases):
            # Reopen the same database across runs to verify durable comparisons.
            db = ScheduledTaskStore(store.db_path)
            service = ScheduledTaskService(db)
            service.set_executor(AsyncMock(return_value=dict(status=status, output=output, evidence=observed)))
            service.set_completion_notifier(server._notify_scheduled_task_completion)
            claim = db.claim_now(sid, **OWNER)
            result = await service.execute_claim_and_wait(claim)
            assert result["notification_reason"] == expected, index
            assert db.list_tasks(**OWNER)[0]["last_notification_reason"] == expected
            assert result["notification_sent"] == (expected != "unchanged")
            assert len(db.list_runs(sid, **OWNER)) == index + 1
            deliveries += int(expected != "unchanged")
            assert len(source.messages) == len(db.list_notifications(**OWNER)) == deliveries
            if expected == "uncertain":
                assert "待核对" in source.messages[-1].content
                assert db.list_notifications(**OWNER)[0]["kind"] == "task_uncertain"
            with pytest.raises(RuntimeError):
                db.finish_run(claim["run_id"], run_status="succeeded")
            if expected != "unchanged":
                await server._notify_scheduled_task_completion(task, result)
                assert source.messages[-1].id == "scheduled-run-" + result["run_id"]
                assert source.messages[-1].presentation == "async_completion"
    asyncio.run(run())
    assert source.messages[0].content.endswith("正常")
    assert sum(m.content.endswith("改写后的正常") for m in source.messages) == 2
    assert store.get_task(sid, **OWNER)["next_run_at"] == task["next_run_at"]
    assert store.unread_count(**OWNER) == len(cases) - 1
    assert not store.list_notifications(tenant_id="team", user_id="someone-else")
    assert "last_observation" not in store.get_task(sid, **OWNER)


def test_on_error_and_legacy_strings_keep_uncertain_results_visible(store):
    async def run():
        for policy, notified in [("always", True), ("on_error", False)]:
            sid = create(store, policy)["id"]
            service = ScheduledTaskService(store)
            notify = AsyncMock()
            service.set_completion_notifier(notify)
            for result, expected in [
                (dict(status="completed", output="OK", evidence=evidence()), notified),
                ("相同文字", True), ("相同文字", True),
                (dict(status="completed", output="截断", evidence=evidence(partial=True)), True),
                (dict(status="completed", output="异常", evidence=evidence(tool_error="failed")), True),
                (dict(status="partial", output="partial", evidence=evidence()), True),
                (dict(status="completed", output="OK", evidence=evidence(), error="warning"), True),
                (dict(status="completed", output="OK", evidence={"confirmed": True}), True),
                (dict(status="unknown", output="unknown", evidence=evidence()), True),
            ]:
                service.set_executor(AsyncMock(return_value=result))
                notify.reset_mock()
                finished = await service.execute_claim_and_wait(store.claim_now(sid, **OWNER))
                assert finished["notification_sent"] is expected
                assert notify.await_count == int(expected)
    asyncio.run(run())


def test_migrate_old_database_and_recover_interrupted_once(store):
    original = create(store)
    with store._connect() as conn:
        for table, names in [("scheduled_tasks", ("notification_policy", "last_observation")),
                             ("scheduled_task_runs", ("notification_sent", "notification_reason"))]:
            for name in names:
                conn.execute(f"ALTER TABLE {table} DROP COLUMN {name}")
        conn.commit()
    db = ScheduledTaskStore(store.db_path)
    assert db.get_task(original["id"], **OWNER)["notification_policy"] == "always"
    task = create(db, "on_error")
    claim = db.claim_now(task["id"], **OWNER)
    notify = AsyncMock()

    async def restart():
        for _ in range(2):
            service = ScheduledTaskService(db)
            service.set_completion_notifier(notify)
            await service.start()
            await service.stop()
    asyncio.run(restart())
    notify.assert_awaited_once()
    assert notify.await_args.args[1]["status"] == "interrupted"
    [item] = db.list_notifications(**OWNER)
    assert item["run_id"] == claim["run_id"] and item["kind"] == "task_interrupted"
    [run] = db.list_runs(task["id"], **OWNER)
    assert run["notification_sent"] is True and run["status"] == "interrupted"
    assert db.get_task(task["id"], **OWNER)["next_run_at"] == task["next_run_at"]


def test_preview_confirm_edit_isolated_baseline_and_policy_only_patch_preserves_pause(store, monkeypatch):
    monkeypatch.setattr(scheduled_tasks_api, "require_current_user", lambda _: SimpleNamespace(**OWNER))
    monkeypatch.setattr(scheduled_tasks_api, "get_scheduled_task_store", lambda: store)
    app = FastAPI()
    app.include_router(scheduled_tasks_api.router)
    url = "/api/scheduled-tasks"

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client:
            for invalid in (dict(notification_policy="never"),
                            dict(schedule_type="delay", schedule={"delay_seconds": 60}, notification_policy="on_error")):
                assert (await client.post(url, json={**SPEC, **invalid})).status_code == 400
            preview = (await client.post(url, json={**SPEC, "notification_policy": "on_change"})).json()
            assert preview["preview"]["notification_policy"] == "on_change"
            response = await client.post(url, json={"confirmation_token": preview["confirmation_token"]})
            task = response.json()["task"]
            sid = task["id"]
            other = create(store, "on_change")
            for task_id in [sid, other["id"]]:
                claim = store.claim_now(task_id, **OWNER)
                result = store.finish_run(claim["run_id"], run_status="succeeded", output="content",
                                          evidence=ResultEvidence(True, "same"), preserve_schedule=True)
                assert result["notification_reason"] == "first"
            noop = await client.patch(f"{url}/{sid}", json={"notification_policy": "on_change"})
            assert noop.status_code == 200
            result = store.finish_run(store.claim_now(sid, **OWNER)["run_id"], run_status="succeeded",
                                      output="content", evidence=ResultEvidence(True, "same"), preserve_schedule=True)
            assert result["notification_reason"] == "unchanged"
            response = await client.patch(f"{url}/{sid}", json={"instruction": "改为检查其他记录"})
            assert response.json()["task"]["notification_policy"] == "on_change"
            result = store.finish_run(store.claim_now(sid, **OWNER)["run_id"], run_status="succeeded",
                                      output="content", evidence=ResultEvidence(True, "same"), preserve_schedule=True)
            assert result["notification_reason"] == "first"
            paused = store.set_status(sid, "paused", **OWNER)
            updated = (await client.patch(f"{url}/{sid}", json={"notification_policy": "on_error"})).json()["task"]
            assert updated["notification_policy"] == "on_error"
            assert updated["status"] == "paused" and updated["next_run_at"] == paused["next_run_at"]
    asyncio.run(run())
