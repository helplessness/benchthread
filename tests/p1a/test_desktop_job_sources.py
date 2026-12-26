"""Desktop jobs keep the same data lease and only the local owner's explicit targets."""
import json
import os
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from tcode_agent.maintenance.paths import Blocked
from tcode_agent.mcp.route_permissions import get_agent_allowed_routed_servers
from tcode_agent.plugins.async_targets import save_binding
from tcode_agent.runtime.shared_tracker import SharedTracker
from tcode_agent.server import workdirs
from tcode_agent.server.desktop_config import prepare_services


@pytest.mark.parametrize("native", [False, True])
def test_bridge_inherits_the_desktop_reservation(home, desktop, monkeypatch, native):
    from tcode_agent.runtime.sandbox import macos_native

    monkeypatch.setattr(macos_native, "probe", lambda: native)
    with desktop() as (root, _, control):
        original = control.claim["targets"]["locations"]
        prepare_services(home, root)
        assert control._verify_paths()["locations"] == original
        # A worker using a different path must still be rejected.
        for key in ("TCODE_MCP_CONFIG", "TCODE_PLUGIN_RUNTIME_ROOT"):
            with monkeypatch.context() as change:
                change.setenv(key, str(home / "foreign"))
                assert control._verify_paths()["locations"] != original


@pytest.mark.parametrize("leaf", ["desktop-mcp.effective.json", "plugin-workers"])
def test_desktop_generated_paths_cannot_be_linked(home, desktop, leaf):
    with desktop() as (root, _, control):
        (root / ".tcode" / leaf).symlink_to(home / "foreign")
        with pytest.raises(Blocked, match="linked_control"):
            control._verify_paths()


def test_fresh_desktop_routes_only_approved_targets_in_this_project(desktop, monkeypatch):
    with desktop() as (root, actor, _):
        work = root / "workdirs" / actor.tenant_id / actor.user_id / actor.workspace_id
        owner = f"{actor.tenant_id}/{actor.user_id}"
        context = SimpleNamespace(agent="build", extra=dict(
            workdir=str(work), tenant_id=actor.tenant_id, user_id=actor.user_id, workspace_id=actor.workspace_id,
        ))
        for name, principal, enabled in [
            ("numbers", owner, True), ("removed", owner, False), ("other", "local/other", True),
        ]:
            save_binding(work, principal, "mcp-config", name, {
                "origin": "mcp-config", "alias": name, "server": "plugin-" + name,
                "active": enabled, "approved": enabled,
            })
        for agent in ("build", "general", "restricted"):
            context.agent = agent
            assert get_agent_allowed_routed_servers(context) == (set() if agent == "restricted" else {"numbers"})
        context.agent = "build"
        with monkeypatch.context() as change:
            change.delenv("TCODE_DESKTOP_MANAGED")
            assert get_agent_allowed_routed_servers(context) == set()
        policy = work / "mcp_agent_config.json"
        for body in ("{", '{"agents":{}}', '{"agents":{"build":{"allowed_tools":[]}}}'):
            policy.write_text(body)
            assert get_agent_allowed_routed_servers(context) == set()
        policy.unlink()
        context.extra["workdir"] = os.fspath(work.parent / "separate")
        assert get_agent_allowed_routed_servers(context) == set()
        assert not (work.parent / "separate").exists()


def test_enabled_desktop_services_are_literal_and_do_not_override_policy(desktop, monkeypatch):
    with desktop() as (root, actor, _):
        work = root / "workdirs" / actor.tenant_id / actor.user_id / actor.workspace_id
        context = SimpleNamespace(agent="build", extra={"workdir": str(work)})
        effective = root / ".tcode/desktop-mcp.effective.json"
        enabled = {"url": "https://example.test/mcp", "invocation_mode": "async"}
        effective.write_text(json.dumps({
            "all": enabled, "sum": enabled, "job-protocol-mcp": enabled, "plugin-other": enabled,
            "off": {**enabled, "enabled": False}, "direct": {**enabled, "invocation_mode": "direct"},
        }))
        monkeypatch.setenv("TCODE_MCP_CONFIG", str(effective))
        assert get_agent_allowed_routed_servers(context) == {"all", "sum"}
        (work / "mcp_agent_config.json").write_text('{"agents":{"build":{"allowed_routed_servers":[]}}}')
        assert get_agent_allowed_routed_servers(context) == set()


@pytest.mark.parametrize("state", ["completed", "failed", "cancelled"])
def test_reconciliation_does_not_finish_the_same_job_twice(home, state):
    from tcode_agent.runtime.shared_tracker import SharedTracker as tracker

    root = str(home / "state")
    tracker.upsert_issue({"id": "task", "identifier": "LOCAL-task", "title": "任务", "state": "Todo"}, root)
    ref = {"job_id": "job-A", "broker": "tcode-local", "job_token": "not-for-ui"}
    field = f"{state}_at"
    tracker.record_result(task_id="task", status=state, job_ref=ref, source="worker", workdir=root,
                          workspace_patch={field: "2026-01-02T08:14:00Z"})
    for source in ("recovery", "async_watcher"):
        row = tracker.record_result(task_id="task", status=state, source=source, workdir=root,
                                    workspace_patch={field: "2026-01-02T08:18:00Z", "result_summary": "ready"})
        assert row["workspace"][field] == "2026-01-02T08:14:00Z"
        assert row["workspace"]["result_summary"] == "ready"
        assert row["workspace"]["job_ref"] == ref
    assert [e["kind"] for e in tracker.list_task_events("task", root)].count(state) == 1


def test_issue_presentation_redacts_worker_fields_without_mutating_or_truncating():
    from tcode_agent.server.job_workspace import board_data

    raw = {"workspace": {"job_ref": {"broker": "tcode-local", "job_id": "A", "job_token": "private"}},
           "timeline": [{"metadata": {"claim_token": "private", "process_id": "p"}}],
           "auto_resume_token": "private", "rows": list(range(300))}
    data = board_data(raw)
    assert "private" not in json.dumps(data)
    assert data["workspace"]["job_ref"] == {"broker": "tcode-local", "job_id": "A"}
    assert data["timeline"] == [{"metadata": {"process_id": "p"}}]
    assert data["rows"] == list(range(300))
    assert raw["workspace"]["job_ref"]["job_token"] == "private"


@pytest.mark.parametrize("state", ["completed", "failed", "cancelled"])
def test_legacy_timeline_uses_first_receipt_for_this_job_only(monkeypatch, state):
    from tcode_agent.server import job_workspace

    monkeypatch.setattr(job_workspace, "_find_matching_reviews_for_workspace", lambda *a, **k: [])
    earlier = "2026-01-02T08:14:00+00:00"
    late = "2026-01-02T08:15:11Z"
    field = "cancelled_at" if state == "cancelled" else "completed_at"
    workspace = {"status": state, field: late}

    def receipt(source, job, at):
        return {"kind": state, "source": source, "created_at": at, "payload": {"job_ref": {"job_id": job}}}

    history = [receipt("async_watcher", "A", late), receipt("worker", "B", "2026-01-02T08:10:00Z"),
               receipt("worker", "A", earlier), receipt("recovery", "A", late)]
    status, events = job_workspace._build_job_timeline("A", workspace, tracker_events=iter(history))
    assert status == state
    assert workspace[field] == earlier
    assert [e["at"] for e in events if e["kind"] == state] == ["2026-01-02T08:10:00Z", earlier]
    assert len(history) == 4
    # An authoritative, earlier finish must not move forward to the time of collection.
    workspace[field] = "2026-01-02T16:13:59+08:00"
    job_workspace._build_job_timeline("A", workspace, tracker_events=history)
    assert workspace[field] == "2026-01-02T16:13:59+08:00"


def test_readable_generated_titles_preserve_user_titles():
    from tcode_agent.runtime.shared_tracker import SharedTracker, mcp_task_title

    plugin = "plugin-" + "9" * 32
    generated = mcp_task_title(plugin, "check_rows")
    assert generated == "异步计算 · check rows"
    assert mcp_task_title("named-mcp", "check_rows") == "named · check rows"
    for method in ("Bridge", "Symphony"):
        row = {"title": f"SMOKE: submit_job via {method} - {plugin}.check_rows",
               "workspace_json": json.dumps({"tool": plugin, "task_type": "check_rows"})}
        assert SharedTracker._task_row_to_issue(row)["title"] == generated
        row["title"] += " 手动备注"
        assert SharedTracker._task_row_to_issue(row)["title"] == row["title"]


def test_new_attempt_finishes_with_its_own_time(home):
    from tcode_agent.runtime.shared_tracker import SharedTracker as tracker

    root = str(home / "attempts")
    tracker.upsert_issue({"id": "task", "identifier": "LOCAL-task", "title": "retry", "state": "Todo"}, root)
    for job, at in (("job-A", "2026-01-02T08:00:00Z"), ("job-B", "2026-01-02T09:00:00Z")):
        task = tracker.record_result(task_id="task", workdir=root, source="worker", status="completed",
                                     workspace_patch={"completed_at": at}, job_ref={"job_id": job})
        assert task["workspace"]["completed_at"] == at
    assert [e["kind"] for e in tracker.list_task_events("task", root)].count("completed") == 2


def test_actions_keep_worker_fields_internal(monkeypatch):
    import asyncio
    from tcode_agent.server import job_artifacts_api as api
    from tcode_agent.server.schemas import JobActionRequest

    ref = {"job_id": "A", "job_token": "not-public"}
    workspace = {"job_ref": ref, "resume_supported": True, "task_id": "task"}
    job = {"submission": {"workspace": workspace, "tool": "demo"}}
    calls = []

    async def load(*args, **kwargs):
        return job, workspace

    async def action(**kwargs):
        assert kwargs["source"][1]["job_ref"] == ref
        calls.append(kwargs["action"])
        return {"workspace": workspace, "issue": {"auto_resume_token": "not-public"}, "job_id": "B"}

    monkeypatch.setattr(api, "_load_job_for_request", load)
    monkeypatch.setattr(api, "_find_related_symphony_issue", lambda *_: None)
    monkeypatch.setattr(api, "_submit_job_action", action)
    result = asyncio.run(api.get_job_submission("A", None))
    assert result["submit_input"]["workspace"]["job_ref"] == {"job_id": "A"}
    assert "not-public" not in json.dumps(result)
    for handler in (api.retry_job, api.resume_job):
        result = asyncio.run(handler("A", JobActionRequest(), None))
        assert result["job_id"] == "B"
        assert "not-public" not in json.dumps(result)
    assert calls == ["retry", "resume"]
    assert ref["job_token"] == "not-public"


@pytest.mark.parametrize("channel", ["bridge", "symphony"])
def test_empty_claim_never_materializes_an_unregistered_project(desktop, channel):
    with desktop() as (root, owner, _):
        identity = dict(tenant_id=owner.tenant_id, user_id=owner.user_id)
        path = workdirs.resolve_user_workdir_path(str(root), "workspace-1", **identity)
        assert not path.exists()
        assert SharedTracker.claim_next(worker_id="probe", channel=channel, lease_seconds=15,
                                        allowed_servers=[], workdir=str(path)) is None
        assert not path.exists()


def test_tracker_directory_does_not_become_a_chat_workspace(desktop):
    with desktop() as (root, owner, _):
        identity = dict(tenant_id=owner.tenant_id, user_id=owner.user_id)
        path = workdirs.resolve_user_workdir_path(str(root), "workspace-1", **identity)
        # An old, empty claim left a real tracker behind. Keep its contents
        # intact, even when the same project name is explicitly requested.
        store = SharedTracker.ensure_initialized(str(path))
        before = store.read_bytes()

        def names():
            return [r["workspace_id"] for r in workdirs.list_user_workdirs(str(root), **identity)]

        assert names() == [owner.workspace_id]
        for selection in ({"workdir_name": path.name}, {"workdir_path": str(path)}):
            with pytest.raises(HTTPException, match="工作区不可用"):
                workdirs.resolve_workdir_from_name_or_path(str(root), **identity, **selection)
        assert store.read_bytes() == before
        # A real project with a default-looking name must remain usable.
        workdirs.create_user_workdir(str(root), "workspace-2", **identity)
        assert sorted(names()) == sorted([owner.workspace_id, "workspace-2"])
        assert workdirs.resolve_workdir_from_name_or_path(
            str(root), workdir_name="workspace-2", **identity).endswith("/workspace-2")


def test_unbound_session_cannot_resurrect_a_tracker_only_folder(desktop):
    from tcode_agent.server.workspaces_api import _record_targets_hidden_workspace

    with desktop() as (root, owner, _):
        identity = dict(tenant_id=owner.tenant_id, user_id=owner.user_id)
        cache = {}

        def visible(workspace):
            folder = workdirs.resolve_user_workdir_path(str(root), workspace, **identity)
            return not _record_targets_hidden_workspace(
                {**identity, "workspace_id": workspace, "workdir": str(folder)},
                server_workdir=str(root), visibility_cache=cache,
            )

        path = workdirs.resolve_user_workdir_path(str(root), "workspace-1", **identity)
        old = SharedTracker.ensure_initialized(str(path))
        assert visible(owner.workspace_id)
        assert not visible(path.name)
        assert not visible(path.name)
        assert old.is_file()
