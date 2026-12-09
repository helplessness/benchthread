"""Offline guards for persistent plugin approval and original-job-only reconnect."""

import asyncio
import sqlite3
import time
from contextlib import closing
from threading import get_ident
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tcode_agent.mcp.manager_auto import MCPManager, MCPSessionExpiredError
from tcode_agent.runtime import remote_cancel, remote_recovery
from tcode_agent.runtime.shared_tracker import SharedTracker


@pytest.mark.parametrize("tool", ["get_job_status", "collect_job_result", "terminate_job"])
def test_confirmed_session_expiry_retries_only_the_original_job(monkeypatch, tool):
    ref = {"job_id": "original", "process_id": "owned", "job_token": "synthetic"}
    reply = {"job_id": "original"}
    call = AsyncMock(side_effect=[MCPSessionExpiredError("fixture"), reply])
    monkeypatch.setattr(MCPManager, "call_tool", call)
    assert asyncio.run(remote_cancel.call_job_tool(ref, tool)) == reply
    assert call.await_count == 2
    assert call.await_args_list[0] == call.await_args_list[1]
    assert call.await_args.args[1:] == (tool, {"input": ref})


def test_ambiguous_failure_and_submit_are_not_replayed(monkeypatch):
    call = AsyncMock(side_effect=TimeoutError("ambiguous"))
    monkeypatch.setattr(MCPManager, "call_tool", call)
    with pytest.raises(TimeoutError):
        asyncio.run(remote_cancel.call_job_tool({"job_id": "original"}, "terminate_job"))
    assert call.await_count == 1
    with pytest.raises(ValueError, match="unsupported"):
        asyncio.run(remote_cancel.call_job_tool({"job_id": "original"}, "submit_job"))
    assert call.await_count == 1


def test_pending_cancel_backoff_stays_bounded_after_long_outage(monkeypatch, tmp_path):
    wd = str(tmp_path)
    SharedTracker.upsert_issue({"id": "task", "identifier": "LOCAL-fixture", "state": "In Progress",
        "workspace": {"job_ref": {"job_id": "original"}}}, workdir=wd)
    SharedTracker.request_cancellation(task_id="task", workdir=wd)
    SharedTracker.patch_task(task_id="task", workspace_patch={"recovery": {"attempt": 8}}, workdir=wd)
    monkeypatch.setattr(remote_recovery, "cancel_remote_job", AsyncMock(side_effect=ConnectionError("offline")))
    asyncio.run(remote_recovery.reconcile_task("task", wd))
    row = SharedTracker.get_task(task_id="task", workdir=wd)
    assert row["status"] == "running"
    assert "暂时无法连接" in row["workspace"]["recovery"]["error"]
    assert "计算已完成" not in row["workspace"]["recovery"]["error"]
    assert row["workspace"]["cancellation"]["state"] == "pending"
    assert 0 < row["workspace"]["recovery"]["next_retry_at"] - time.time() <= 10


def test_recovery_claim_waits_off_loop_and_does_not_submit(tmp_path, monkeypatch):
    workdir = str(tmp_path)
    monkeypatch.delenv("TCODE_SHARED_TRACKER_DB_PATH", raising=False)
    SharedTracker.upsert_issue({"id": "fixture", "identifier": "LOCAL-LOCK", "state": "In Progress"}, workdir)
    claim = SharedTracker.claim_recovery
    remote_call = AsyncMock()
    monkeypatch.setattr(remote_recovery, "call_job_tool", remote_call)

    async def verify():
        loop = asyncio.get_running_loop()
        loop_thread = get_ident()
        started = asyncio.Event()

        def claim_in_thread(**kwargs):
            loop.call_soon_threadsafe(started.set)
            assert get_ident() != loop_thread
            return claim(**kwargs)

        monkeypatch.setattr(SharedTracker, "claim_recovery", claim_in_thread)
        with closing(sqlite3.connect(SharedTracker.db_path(workdir))) as blocker:
            blocker.execute("BEGIN IMMEDIATE")
            task = asyncio.create_task(remote_recovery.reconcile_task("fixture", workdir))
            try:
                await asyncio.wait_for(started.wait(), timeout=2)
                assert not task.done()
                remote_call.assert_not_awaited()
            finally:
                blocker.rollback()
        await asyncio.wait_for(task, timeout=2)

    asyncio.run(verify())
    remote_call.assert_not_awaited()
    saved = SharedTracker.get_task(task_id="fixture", workdir=workdir)["workspace"]["recovery"]
    assert saved["state"] == "submission_unknown" and saved["lease_until"] == 0


def test_interrupted_recovery_keeps_exclusive_lease(tmp_path, monkeypatch):
    workdir = str(tmp_path)
    SharedTracker.upsert_issue({
        "id": "fixture", "identifier": "LOCAL-INTERRUPTED", "state": "In Progress",
        "workspace": {"job_ref": {"job_id": "accepted-job"}},
    }, workdir)

    async def verify():
        started = asyncio.Event()

        async def wait_for_status(*args, **kwargs):
            started.set()
            await asyncio.Future()

        query = AsyncMock(side_effect=wait_for_status)
        monkeypatch.setattr(remote_recovery, "call_job_tool", query)
        task = asyncio.create_task(remote_recovery.reconcile_task("fixture", workdir))
        await asyncio.wait_for(started.wait(), timeout=2)
        await asyncio.wait_for(remote_recovery.reconcile_task("fixture", workdir), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.wait_for(remote_recovery.reconcile_task("fixture", workdir), timeout=2)
        query.assert_awaited_once()
        assert query.await_args.args[1] == "get_job_status"

    asyncio.run(verify())
    saved = SharedTracker.get_task(task_id="fixture", workdir=workdir)
    assert saved["job_ref"] == {"job_id": "accepted-job"}
    assert saved["workspace"]["recovery"]["lease_until"] > time.time()


def test_completed_recovery_explains_binding_then_offline_without_recollect(monkeypatch, tmp_path):
    from urllib.error import HTTPError, URLError
    from tcode_agent import artifact_transport

    wd = str(tmp_path)
    monkeypatch.setenv("TCODE_WORKDIR", wd)
    monkeypatch.setenv("TMCP_ARTIFACT_TARGET_SERVICES", "{}")
    monkeypatch.setenv("TMCP_ARTIFACT_SERVICES", '{"lab":{"url":"https://lab.invalid"}}')
    ref = {"job_id": "original", "process_id": "owned"}
    SharedTracker.upsert_issue({"id": "echo", "identifier": "LOCAL-echo", "state": "In Progress",
        "tool_server": "echo-mcp", "workspace": {"job_ref": ref, "tenant_id": "tenant",
        "user_id": "alice", "workspace_id": "work"}}, workdir=wd)
    result = {**ref, "status": "completed", "output_bundle": {"bundle_id": "bundle_fixture", "service_id": "lab"}}
    query = AsyncMock(return_value=result)
    monkeypatch.setattr(remote_recovery, "call_job_tool", query)
    failures = iter([URLError("private-test-address"), URLError(PermissionError("private-test-address")),
                     HTTPError("private-test-address", 401, "denied", {}, None),
                     HTTPError("private-test-address", 403, "denied", {}, None)])
    def offline(*args, **kwargs):
        raise next(failures)
    monkeypatch.setattr(artifact_transport, "urlopen", offline)
    for reason in ("绑定", "暂时无法连接", "访问被拒绝", "访问被拒绝", "访问被拒绝"):
        asyncio.run(remote_recovery.reconcile_task("echo", wd))
        task = SharedTracker.get_task(task_id="echo", workdir=wd)
        state = task["workspace"]["recovery"]
        assert task["status"] == "completed" and state["state"] == "retry_wait"
        assert reason in state["error"] and "计算已完成" in state["error"] and "请勿重新提交" in state["error"]
        assert "private-test-address" not in state["error"]
        if reason == "访问被拒绝":
            assert "暂时无法连接" not in state["error"]
        monkeypatch.setenv("TMCP_ARTIFACT_TARGET_SERVICES", '{"echo-mcp":"lab"}')
        SharedTracker.patch_task(task_id="echo", workspace_patch={"recovery": {**state, "next_retry_at": 0}}, workdir=wd)
    assert [call.args[1] for call in query.await_args_list] == ["get_job_status", "collect_job_result"]


def test_local_lost_receipt_remains_unresolved_after_restart(monkeypatch, tmp_path):
    wd = str(tmp_path)
    ref = {"job_id": "tcode-job-echo", "process_id": "tcode-job-echo", "broker": "tcode-local"}
    SharedTracker.upsert_issue({"id": "echo", "identifier": "LOCAL-echo", "state": "In Progress",
                                "workspace": {"job_ref": ref}}, workdir=wd)
    query = AsyncMock(side_effect=[{**ref, "status": "running", "submission_state": "unknown"},
                                  ConnectionError("broker temporarily offline")])
    monkeypatch.setattr(remote_recovery, "call_job_tool", query)
    for _ in range(2):
        asyncio.run(remote_recovery.reconcile_task("echo", wd))
        row = SharedTracker.get_task(task_id="echo", workdir=wd)
        assert row["job_ref"] == ref
        assert row["workspace"]["recovery"]["state"] == "submission_unknown"
        assert "不会自动重新提交" in row["workspace"]["recovery"]["error"]
        SharedTracker.patch_task(task_id="echo", workspace_patch={"recovery": {
            **row["workspace"]["recovery"], "next_retry_at": 0}}, workdir=wd)
    assert [call.args[1] for call in query.await_args_list] == ["get_job_status", "get_job_status"]


@pytest.mark.parametrize("shutdown", [True, False])
def test_shutdown_releases_plugin_without_deactivating_target(monkeypatch, tmp_path, shutdown):
    from tcode_agent.plugins import async_targets
    from tcode_agent.plugins.manager import PluginManager
    from tcode_agent.plugins.registry import PluginRegistry
    from tcode_agent.runtime.workspace_registry import registry_workspace

    stop = AsyncMock()
    deactivate = AsyncMock()
    monkeypatch.setattr(async_targets, "deactivate_plugin", deactivate)
    monkeypatch.setattr(PluginManager, "_cleanup_plugin_registry_fallbacks", lambda *args, **kwargs: {})
    monkeypatch.setattr(MCPManager, "unregister_servers_by_source", AsyncMock())
    plugin = SimpleNamespace(name="fixture", source="fixture", instance_id="fixture",
        manifest={"asyncTargets": ["fixture.json"]}, instance_status=None, effect_scope=None,
        shutdown_handler=stop, post_shutdown_effect_scope=None)
    with registry_workspace(str(tmp_path)):
        PluginRegistry.register(plugin)
        asyncio.run(PluginManager(str(tmp_path)).unload_all(shutdown=shutdown))
        assert PluginRegistry.get("fixture") is None
    stop.assert_awaited_once()
    assert deactivate.await_count == (0 if shutdown else 1)


def test_startup_restores_only_inactive_approved_unchanged_targets(monkeypatch, tmp_path):
    from tcode_agent.plugins import async_targets as targets

    target = {"id": "compute", "connection": {}, "execution": {}, "tools": []}
    loaded = SimpleNamespace(name="fixture")
    monkeypatch.setattr(targets, "plugin_targets", lambda _: [target])
    monkeypatch.setattr("tcode_agent.server.desktop_config.remote_services_paused", lambda: False)
    gateway = AsyncMock(return_value={"version": "restored"})
    monkeypatch.setattr(targets, "gateway", gateway)
    wd = str(tmp_path)
    for owner, approved, active, changed in (
        ("legacy", True, False, False), ("revoked", False, False, False),
        ("changed", True, False, True), ("active", True, True, False),
    ):
        targets.save_binding(wd, owner, loaded.name, "compute", {
            "approved": approved, "active": active,
            "declaration_hash": "stale" if changed else targets.declaration_hash(target),
            "config": {"compute_url": "http://127.0.0.1:1/mcp"},
        })
    asyncio.run(targets.restore_plugin(wd, loaded, inactive_only=True))
    gateway.assert_awaited_once()
    assert gateway.await_args.args[2]["owner"] == "legacy"
    assert targets.binding(wd, "legacy", loaded.name, "compute")["active"]
    assert not targets.binding(wd, "revoked", loaded.name, "compute")["active"]
    assert not targets.binding(wd, "changed", loaded.name, "compute")["active"]
