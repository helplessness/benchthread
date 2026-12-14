import asyncio
import json
import subprocess
import sys
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tcode_agent.providers.base import ChatResponse
from tcode_agent.server import desktop_permissions
from tcode_agent.session.manager import SessionManager


def test_cold_import_environment_tool_and_harness():
    subprocess.run(
        [sys.executable, "-c", "from tcode_agent.adapters.external_harness import ExternalHarnessBackend; "
         "from tcode_agent.tools.builtin import EnvironmentPrepareTool"],
        check=True,
    )


def test_auto_review_only_submits_complete_actions():
    async def run():
        provider = SimpleNamespace(chat=AsyncMock(return_value=ChatResponse('{"decision":"approve","reason":"fixture"}')))
        agent = SimpleNamespace(provider=provider, messages=[])
        exact = {"command": "fixture-check", "workdir": "/some/project", "sandbox_escalation": ["network"]}
        assert await desktop_permissions._review_action(agent, "bash", exact)
        messages = provider.chat.call_args.args[0]
        assert json.loads(messages[1].content)["action"]["arguments"] == exact
        provider.chat.reset_mock()
        for incomplete in (
            {"command": "sample " * 2000},
            {"command": "fixture password=placeholder"},
            {"command": [str(i) for i in range(101)]},
            {"command": ["字" * 4000 for _ in range(4)]},
        ):
            decision = await desktop_permissions._review_action(agent, "bash", incomplete)
            assert decision.status == "denied" and "请求批准" in decision.reason
        provider.chat.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("bulk", [False, True])
def test_permanent_session_deletion_removes_desktop_permissions(tmp_path, monkeypatch, bulk):
    monkeypatch.setenv("TCODE_WORKDIR", str(tmp_path))
    monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1")
    monkeypatch.setenv("TCODE_WORKSPACE_STATE_DB", str(tmp_path / "workspace.sqlite"))

    async def run():
        owner = {"tenant_id": "tenant", "user_id": "user", "workspace_id": "project"}
        target = await SessionManager.create(workdir=str(tmp_path), **owner)
        other = await SessionManager.create(workdir=str(tmp_path), **owner)
        desktop_permissions.set_mode(target, "full")
        desktop_permissions.set_mode(other, "review")
        if bulk:
            await SessionManager.clear(session_ids=[target.id], **owner)
        else:
            await SessionManager.delete(target.id, **owner)
        with closing(desktop_permissions._connection()) as db:
            assert [tuple(row) for row in db.execute("SELECT session_id, mode FROM desktop_chat_permissions")] == [(other.id, "review")]
        assert desktop_permissions.get_mode(other) == "review"
        assert await SessionManager.get(target.id, **owner) is None

    asyncio.run(run())
