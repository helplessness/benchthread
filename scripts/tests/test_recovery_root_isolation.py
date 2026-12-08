import asyncio
from unittest.mock import AsyncMock

from tcode_agent.runtime import remote_recovery as recovery
from tcode_agent.workflow.manager import WorkflowRunManager


def test_broken_workspace_does_not_starve_receipt_collection(monkeypatch):
    monkeypatch.setattr(recovery, "tracker_roots", lambda _: ["first", "broken", "last"])
    monkeypatch.setattr(WorkflowRunManager, "list_runs", lambda **_: [])

    def tasks(root, **_):
        if root == "broken":
            raise OSError("workspace unavailable")
        return [{"task_id": root, "status": "completed", "job_ref": {"job_id": root}}]

    monkeypatch.setattr(recovery.SharedTracker, "list_tasks", tasks)
    collect = AsyncMock()
    monkeypatch.setattr(recovery, "reconcile_task", collect)
    asyncio.run(recovery.reconcile_roots("server"))
    assert sorted(call.args for call in collect.await_args_list) == [("first", "first"), ("last", "last")]
