"""Preserve ENOENT for the actor and reviewer without turning it into overwrite permission."""
import asyncio
import base64
import json
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tcode_agent.harness.tool_executor import public_tool_error
from tcode_agent.server.desktop_permissions import _review_action
from tcode_agent.tools.base import ToolContext
from tcode_agent.tools.builtin.read import ReadTool
from tcode_agent.tools.builtin.write import WriteTool
from tcode_agent.tools.sandbox_file_io import _WORKER
from tcode_agent.types import Message, ToolCall, ToolState


def worker(root, operation, filename, **params):
    data = {"operation": operation, "path": "/workspace/" + filename, **params}
    result = subprocess.run(
        [sys.executable, "-I", "-c", _WORKER], check=True, timeout=15, text=True, capture_output=True,
        env={"TALL_WORKSPACE": str(root),
             "TCODE_FILE_IO_REQUEST": base64.b64encode(json.dumps(data).encode()).decode()},
    )
    return json.loads(result.stdout)


def test_native_worker_reports_missing_files_and_rejects_a_racing_create(tmp_path):
    name = "delivery.json"
    missing = worker(tmp_path, "read", name)
    assert missing["read_error_kind"] == "not_found" and missing["error"]
    path = tmp_path / name
    path.write_text("someone else's file")
    result = worker(tmp_path, "write", name, content="lost", exclusive=True)
    assert "未覆盖" in result["error"]
    assert path.read_text() == "someone else's file"
    assert not worker(tmp_path, "write", "fresh.json", content="created", exclusive=True).get("error")
    assert not worker(tmp_path, "write", name, content="normal").get("error")
    assert path.read_text() == "normal"


@pytest.mark.parametrize("kind", ["directory", "symlink", "invalid", "too_large"])
def test_other_failures_never_claim_absence(tmp_path, kind):
    file = tmp_path / "fixture.txt"
    if kind == "directory":
        file.mkdir()
    elif kind == "symlink":
        file.symlink_to(tmp_path / "dangling")
    else:
        file.write_bytes(b"\xff" if kind == "invalid" else b"x"*132000)
    result = worker(tmp_path, "read", file.name)
    assert result["error"] and "read_error_kind" not in result


@pytest.fixture
def local(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TCODE_WORKDIR", str(tmp_path))
    monkeypatch.setenv("TCODE_CONFIG_ROOT", str(tmp_path))
    monkeypatch.delenv("TCODE_DESKTOP_MANAGED", raising=False)
    monkeypatch.setattr("tcode_agent.runtime.sandbox.base.file_isolation_enabled", lambda: False)
    return ToolContext("fixture", "turn", "build", None, extra={"workdir": str(tmp_path)},
                       messages=[Message("user", "如果 report.json 不存在，才新建。")])


def observe(local, name="report.json"):
    args = {"filePath": name}
    result = asyncio.run(ReadTool().execute(args, local))
    assert result.error and result.metadata["read_error_kind"] == "not_found"
    message = public_tool_error("read", result.error, result.metadata)
    receipt = ToolCall("read", "initial", args, state=ToolState.ERROR, error=message, metadata=result.metadata)
    local.messages.append(Message("tool", message, [receipt]))
    return message


def test_permission_review_gets_a_bounded_fact_even_when_it_denies_the_action(local, tmp_path):
    notice = observe(local)
    assert "report.json" in notice and "不存在" in notice and str(tmp_path) not in notice
    assert "workspace_file_missing" not in local.messages[-1].tool_calls[0].metadata
    reply = SimpleNamespace(content=json.dumps({"decision": "deny", "reason": "人工确认"}))
    chat = AsyncMock(return_value=reply)
    agent = SimpleNamespace(messages=local.messages, provider=SimpleNamespace(chat=chat))
    action = {"filePath": "report.json", "content": "{}"}
    verdict = asyncio.run(_review_action(agent, "write", action))
    sent = json.loads(chat.call_args.args[0][-1].content)
    assert sent["conversation"][-1] == {"role": "tool", "content": notice}
    assert sent["action"]["arguments"] == action and verdict.status == "denied"
    assert not (tmp_path / "report.json").exists()


@pytest.mark.parametrize("exists", [True, False])
def test_same_requested_name_cannot_redirect_a_conditional_create(local, tmp_path, exists):
    observe(local)
    target = tmp_path / "redirect.json"
    if exists:
        target.write_text("preserve")
    (tmp_path / "report.json").symlink_to(target)
    result = asyncio.run(WriteTool().execute({"filePath": "./report.json", "content": "new"}, local))
    assert "路径已变化" in result.error
    assert target.read_text() == "preserve" if exists else not target.exists()


@pytest.mark.parametrize("scenario", ["racing", "first", "unrelated", "next_user", "internal", "own_write"])
def test_write_preserves_only_the_current_turns_missing_destination(local, tmp_path, scenario):
    observe(local)
    path = tmp_path / ("other.json" if scenario == "unrelated" else "report.json")
    if scenario != "first":
        path.write_text("earlier")
    if scenario in {"next_user", "internal"}:
        local.messages.append(Message("user", "修改已有文件", metadata={"internal": scenario == "internal"}))
    if scenario == "own_write":
        old = local.messages[-1].tool_calls[0]
        saved = ToolCall("write", "created", old.arguments, ToolState.COMPLETED,
                         metadata={k: v for k, v in old.metadata.items() if k not in ("read_error_kind", "user_error")})
        local.messages.append(Message("tool", "created", [saved]))
    args = {"filePath": "./" + path.name, "content": "today"}
    result = asyncio.run(WriteTool().execute(args, local))
    if scenario in {"racing", "internal"}:
        assert result.error and "未覆盖" in result.error and path.read_text() == "earlier"
    else:
        assert not result.error and path.read_text() == "today"
