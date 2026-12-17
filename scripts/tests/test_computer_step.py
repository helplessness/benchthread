"""Cross-process computer loop and non-replay regression tests."""
import asyncio
import json
import shutil
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tcode_agent.harness.engine import _observe_computer_action_progress
from tcode_agent.harness.tool_executor import AgentToolExecutor
from tcode_agent.runtime.computer import (
    ComputerBrokerClient,
    ComputerBrokerConfig,
    ComputerBrokerError,
)
from tcode_agent.tools.base import ToolContext
from tcode_agent.tools.builtin import computer
from tcode_agent.tools.builtin.computer import (
    ComputerDiscoverTool,
    ComputerElementActionTool,
    ComputerScrollTool,
)
from tcode_agent.types import ToolResult

WINDOW = "target_" + "c" * 32
APP = "target_" + "b" * 32
OBS = "obs_" + "a" * 32


@pytest.mark.parametrize(("positions", "counts"), [
    ([None, None, None], [1, 2, 3]),
    ([10, 10, 10], [1, 2, 3]),
    ([15, 11, 5], [1, 2, 3]),
    ([5, 11, 15], [1, 1, 1]),
])
def test_partial_ax_reused_index_never_treats_animation_as_progress(positions, counts):
    state = {}
    for number, (position, count) in enumerate(zip(positions, counts)):
        result = ToolResult(title="Click", output="", metadata={
            "computer_audit": {"operation": "click_element", "status": "completed_known"},
            "computer": {"target_ref": WINDOW},
            "computer_action_signature": "reused-index",
            "computer_progress_binding": True,
            "computer_observation": {
                "computer_audit": {"operation": "observe", "status": "completed_known"},
                "computer": {"target_ref": WINDOW, "result_fingerprint": f"clock-{number}",
                             "progress_evidence": {"kind": "ax_target_semantics", "semantic_coverage": "partial"}},
            },
        })
        assert _observe_computer_action_progress(
            result, state, requested_click_position=position
        ) == (count, "unverified")


@pytest.fixture
def desktop(monkeypatch):
    monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1")
    monkeypatch.setenv("TCODE_COMPUTER_USE_ENABLED", "1")
    monkeypatch.delenv("TCODE_COMPUTER_AUTO_OBSERVE", raising=False)
    ctx = ToolContext(session_id="fixture", message_id="m", agent="build", call_id="first", abort=None, extra={
        "computer_task_intent": {"task_id": "fixture", "user_message_id": "m", "turn_id": "turn-m",
                                 "text": "在 TestBoard 依次点击 Details 和 Settings"},
        "provider": SimpleNamespace(provider_id="local", model="text"),
    })
    return ctx


@pytest.fixture
def host(desktop, monkeypatch, request):
    if not shutil.which("node"):
        pytest.skip("requires node for desktop broker integration")
    fixture = Path(__file__).resolve().parents[2] / "desktop/test/fixture/computer-loop.cjs"
    # Keep the AF_UNIX path short even on macOS.
    with tempfile.TemporaryDirectory(dir="/tmp") as root:
        proc = subprocess.Popen(["node", str(fixture), root, str(getattr(request, "param", 0))],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        try:
            startup = json.loads(proc.stdout.readline())
            client = ComputerBrokerClient(ComputerBrokerConfig(startup["socket_path"], startup["secret"]))
            monkeypatch.setattr(computer, "computer_broker_client", lambda: client)
            executor = AgentToolExecutor(SimpleNamespace(_is_tool_enabled_for_agent=lambda _: True,
                                         _resolve_permission_action=lambda _: "allow"))
            desktop.extra["__computer_read_allowed__"] = executor._computer_read_allowed
            yield Path(root) / "computer/ledger.jsonl"
        finally:
            proc.stdin.close()
            try:
                proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            proc.stdout.close()
            assert proc.returncode == 0


@pytest.mark.parametrize("host", [540], indirect=True)
def test_two_model_steps_with_real_host_and_large_window(desktop, host):
    async def run():
        state = {}
        discover = await ComputerDiscoverTool().execute({"query": "TestBoard", "observe_if_unique": True}, desktop)
        assert not discover.error
        assert [s["operation"] for s in discover.metadata["computer_timing"]["steps"]] == ["list_apps", "list_windows", "observe"]
        assert _observe_computer_action_progress(discover, state) == (0, "observed")
        view = json.loads(discover.output)
        assert view["elements"][0]["label"] == "Details"
        assert view["elements_omitted"] and len(discover.output) < 24_000
        desktop.call_id = "next"
        click = await ComputerElementActionTool().execute({"operation": "click_element", "target_ref": view["target_ref"],
            "observation_ref": view["observation_ref"], "element_id": view["elements"][0]["element_token"]}, desktop)
        assert not click.error
        assert _observe_computer_action_progress(click, state) == (0, "changed")
        assert "pending" not in state
        after = json.loads(click.output)
        assert after["elements"][0]["label"] == "Settings"
        assert after["observation_ref"] != view["observation_ref"] and after["target_ref"] == view["target_ref"]
        assert after["dispatched"]["action_receipt"]["verification"] == "pending"
        assert after["dispatched"]["operation"] == "click_element"
        assert click.metadata["computer_audit"]["operation"] == "click_element"
        assert click.metadata["computer_observation"]["computer_audit"]["timing"]["change"] == "changed"
        assert not click.metadata["semantic_readonly"] and not click.metadata["computer_verification_pending"]
        assert "action_id" not in click.output and "private_task_text" not in click.output
    asyncio.run(run())
    entries = [json.loads(line) for line in host.read_text().splitlines()]
    assert sum(entry.get("event") == "approval" for entry in entries) == 1
    completed = [entry for entry in entries if entry.get("status") == "completed_known"]
    assert [entry["operation"] for entry in completed] == ["list_apps", "list_windows", "observe", "click_element", "observe"]
    assert completed[-1]["feedback_for"] == completed[-2]["action_id"]
    assert "TestBoard" not in host.read_text()


def receipt(op, **data):
    return {"status": "completed_known", "result": data, "outcome_known": True, "executed": op == "scroll",
            "audit": {"status": "completed_known", "operation": op, "action_id": "f" * 32}}


@pytest.mark.parametrize("case", ["partial", "not_running", "paged", "many_windows", "offscreen", "explicit_list",
                                  "denied", "disabled", "ambiguous"])
def test_no_implicit_selection(monkeypatch, desktop, case):
    app = {"target_ref": APP, "name": "TestBoard", "running": case != "not_running"}
    windows = ([{"target_ref": WINDOW, "is_on_screen": False}] if case == "offscreen" else
               [{"target_ref": WINDOW}, {"target_ref": APP}])
    request = AsyncMock(side_effect=[
        receipt("list_apps", apps=[app], page={"cursor": 0, "total": 2 if case == "paged" else 1},
                discovery={"selection_required": case == "ambiguous"}),
        receipt("list_windows", windows=windows, page={"cursor": 0, "total": len(windows)}),
    ])
    if case == "denied":
        desktop.extra["__computer_read_allowed__"] = lambda *_: False
    if case == "disabled":
        monkeypatch.setenv("TCODE_COMPUTER_AUTO_OBSERVE", "0")
    monkeypatch.setattr(computer, "computer_broker_client", lambda: SimpleNamespace(request=request))
    args = {"query": "Test" if case == "partial" else "TestBoard", "observe_if_unique": case != "explicit_list"}
    result = asyncio.run(ComputerDiscoverTool().execute(args, desktop))
    assert not result.error
    assert request.await_count == (2 if case in {"many_windows", "offscreen"} else 1)
    assert all("observe_if_unique" not in call.args[1] for call in request.await_args_list)
    assert bool(request.await_args_list[0].args[1].get("prefer_running")) == (case not in {"disabled", "explicit_list"})


@pytest.mark.parametrize("action", ["allow", "ask", "deny", "disabled"])
def test_implicit_read_obeys_runtime_tool_policy(monkeypatch, desktop, action):
    monkeypatch.setattr(computer, "computer_broker_client", lambda: object())
    agent = SimpleNamespace(_is_tool_enabled_for_agent=lambda _: action != "disabled",
                            _resolve_permission_action=lambda _: action)
    read = AgentToolExecutor(agent)._computer_read_allowed
    assert read(desktop, {"operation": "observe", "target_ref": WINDOW}) is (action == "allow")


def test_locked_screen_stops_discovery_before_observe(monkeypatch, desktop):
    from tcode_agent.harness.engine import AgentHarnessEngine
    request = AsyncMock(return_value={"status": "cancelled", "error_code": "screen_locked",
        "audit": {"operation": "list_apps", "error_code": "screen_locked", "status": "cancelled"}})
    monkeypatch.setattr(computer, "computer_broker_client", lambda: SimpleNamespace(request=request))
    result = asyncio.run(ComputerDiscoverTool().execute({"query": "TestBoard", "observe_if_unique": True}, desktop))
    assert request.await_count == 1 and result.error == "screen_locked"
    assert result.metadata["should_end_turn"] and result.metadata["execution_skipped"]
    assert not result.metadata["retryable"] and not result.metadata["model_images"]
    assert "锁定" in AgentHarnessEngine._build_terminal_turn_response(None, result)


@pytest.mark.parametrize("case", ["unknown", "recovered", "revoked", "denied", "missing_scope", "wrong_window", "locked",
                                  "stale", "wrong_task", "timeout", "cancelled"])
def test_no_replay_or_receipt_loss(monkeypatch, desktop, case):
    desktop.abort = asyncio.Event()

    async def broker(op, args):
        if op == "scroll":
            if case == "unknown":
                raise ComputerBrokerError("outcome_unknown")
            if case == "cancelled":
                desktop.abort.set()
            return receipt(op, target_ref=WINDOW, action_receipt={"verification": "pending"}, recovered=case == "recovered")
        assert op == "observe" and args["feedback_for"] == "f" * 32
        assert "observation_id" not in args and "delta_y" not in args
        if case == "timeout":
            raise ComputerBrokerError("broker_timeout")
        if case == "locked":
            return {"status": "cancelled", "error_code": "screen_locked", "audit": {"operation": "observe"}}
        if case in {"wrong_window", "wrong_task", "stale"}:
            response = receipt("observe", target_ref=APP if case == "wrong_window" else WINDOW,
                               observation_ref=OBS if case == "stale" else "obs_" + "d" * 32, elements=[{"label": "secret"}])
            if case == "wrong_task":
                response["audit"]["task_id"] = "other"
            return response
        return {"status": "rejected", "error_code": "feedback_unavailable" if case == "missing_scope" else "control_revoked"}

    if case == "denied":
        desktop.extra["__computer_read_allowed__"] = lambda *_: False
    request = AsyncMock(side_effect=broker)
    monkeypatch.setattr(computer, "computer_broker_client", lambda: SimpleNamespace(request=request))
    result = asyncio.run(ComputerScrollTool().execute({"target_ref": WINDOW, "observation_ref": OBS, "delta_y": 1}, desktop))
    assert request.await_count == (1 if case in {"unknown", "recovered", "denied", "cancelled"} else 2)
    assert "secret" not in result.output and not result.metadata.get("model_images")
    if case == "unknown":
        assert result.error and result.metadata["outcome_unknown"] and not result.metadata["retryable"]
        assert result.metadata["should_end_turn"]
    else:
        assert result.error is None and result.metadata["computer_verification_pending"]
        assert result.metadata["computer_audit"]["operation"] == "scroll"
        if case == "locked":
            from tcode_agent.harness.engine import AgentHarnessEngine
            assert result.metadata["should_end_turn"] and result.metadata["computer_dispatched"]
            assert "已向应用发出操作" in AgentHarnessEngine._build_terminal_turn_response(None, result)
        if case in {"revoked", "timeout", "stale", "wrong_task", "wrong_window"}:
            assert result.metadata["should_end_turn"]
            from tcode_agent.harness.engine import AgentHarnessEngine
            assert "没有重复操作" in AgentHarnessEngine._build_terminal_turn_response(None, result)


@pytest.mark.parametrize("host", ["sheets", "wrong-sheet", "locked"], indirect=True)
def test_ordered_read_turn_with_real_host(desktop, host, monkeypatch, tmp_path, request):
    """No reader, retries or coordinate fallback. The real broker validates each fresh token."""
    from tcode_agent.agent.agent import Agent
    from tcode_agent.guard.outcome_guard import OutcomeValidationResult
    from tcode_agent.providers.base import ChatResponse, ToolDefinition
    from tcode_agent.session.manager import SessionManager
    from tcode_agent.types import AgentInfo

    mode = request.node.callspec.params["host"]
    monkeypatch.chdir(tmp_path)
    for key in ("TCODE_WORKDIR", "TCODE_CONFIG_ROOT"):
        monkeypatch.setenv(key, str(tmp_path))
    for key in ("TCODE_COMPUTER_LOOP", "TCODE_COMPUTER_READ_SEQUENCE"):
        monkeypatch.setenv(key, "1")
    monkeypatch.setattr(SessionManager, "_sessions", {})
    monkeypatch.setattr(SessionManager, "_lock", None)
    session = asyncio.run(SessionManager.create(workdir=str(tmp_path), agent_name="build"))
    instructions = "在 TestBoard 的 Board 窗口依次切到“East”和“West”，报告各自的 Total。禁止使用鼠标或键盘。"
    requests = []

    async def chat(*, messages, tools, **kwargs):
        requests.append(messages)
        assert not any(m.images for m in messages)
        if len(requests) == 1:
            return ChatResponse(content="", tool_calls=[{"id": "start", "function": {
                "name": "computer_discover", "arguments": dict(query="TestBoard", observe_if_unique=True,
                    read_sequence=[{"label": label, "visual_question": "Total?"} for label in ("East", "West")])
            }}], finish_reason="tool_calls")
        assert mode == "sheets" and len(requests) == 2 and not tools
        values = json.loads(messages[-1].content.split("\n", 1)[1])
        assert [(entry["verified_target"], entry["observed_table_rows"][1]["cells"]) for entry in values] == [
            ("East", ["127"]), ("West", ["254"])]
        return ChatResponse(content="East 127，West 254。", finish_reason="stop")

    provider = SimpleNamespace(name="fixture", provider_id="local", model="text", chat=chat)
    agent = Agent(AgentInfo(name="build", steps=8, permission={"*": "allow"}), provider, session.id, str(tmp_path))
    agent._next_computer_task_text = instructions
    tools = [ToolDefinition(t.id, t.description, t.parameters.model_json_schema(), provider_id="tcode.builtin")
             for t in (ComputerDiscoverTool(), ComputerElementActionTool(), computer.ComputerObserveTool())]
    monkeypatch.setattr(agent._engine, "_safe_get_tool_definitions", AsyncMock(return_value=tools))
    monkeypatch.setattr(agent._engine, "_validate_outcome_candidate", AsyncMock(return_value=OutcomeValidationResult("pass")))

    async def run():
        return [msg async for msg in agent._engine.run_stream(instructions)]

    messages = asyncio.run(run())
    result = messages[-1].content
    calls = [m.tool_calls[0] for m in messages if m.role == "tool"]
    assert len(requests) == (2 if mode == "sheets" else 1)
    assert len(calls) == {"locked": 1, "wrong-sheet": 2, "sheets": 3}[mode]
    assert {"locked": "屏幕已锁定", "wrong-sheet": "无法核实当前页", "sheets": "East 127，West 254"}[mode] in result
    for call in calls[1:]:
        timing = call.metadata["computer_timing"]
        assert timing["source"] == "read_sequence"
        step = timing["steps"][-1]
        assert step["native_table_hit" if mode == "sheets" else "navigation_veto"] == 1
        assert "vision_requests" not in step
    assert agent._computer_turn_vision is None


@pytest.mark.parametrize(("mode", "host"), [(mode, "reuse" if mode == "reuse" else 0) for mode in (
    "legacy", "auto", "stream", "batch", "handoff", "interrupted_tail", "catalog", "reuse")], indirect=["host"])
def test_full_turn_dispatch_and_feedback(desktop, host, monkeypatch, tmp_path, mode):
    from tcode_agent.agent.agent import Agent
    from tcode_agent.guard.outcome_guard import OutcomeValidationResult
    from tcode_agent.providers.base import ChatResponse, ToolDefinition
    from tcode_agent.session.manager import SessionManager
    from tcode_agent.types import AgentInfo

    monkeypatch.chdir(tmp_path)
    for key in ("TCODE_WORKDIR", "TCODE_CONFIG_ROOT"):
        monkeypatch.setenv(key, str(tmp_path))
    for key in ("TCODE_COMPUTER_LOOP", "TCODE_COMPUTER_FAST_MODEL", "TCODE_COMPUTER_STREAM"):
        monkeypatch.delenv(key, raising=False)
    if mode in {"legacy", "auto"}:
        monkeypatch.setenv("TCODE_COMPUTER_LOOP", "0")
    if mode == "legacy":
        monkeypatch.setenv("TCODE_COMPUTER_AUTO_OBSERVE", "0")
    stream = mode in {"stream", "interrupted_tail"}
    monkeypatch.setattr(SessionManager, "_sessions", {})
    monkeypatch.setattr(SessionManager, "_lock", None)
    session = asyncio.run(SessionManager.create(workdir=str(tmp_path), agent_name="build"))
    instructions = desktop.extra["computer_task_intent"]["text"]
    if mode == "reuse":
        instructions = "在 TestBoard 依次点击 Details、Settings、Tools、Style、Fonts"
    requests = []
    dispatched = asyncio.Event()
    receipts = []

    def propose(name, **args):
        return ChatResponse(content="", tool_calls=[{"id": f"call-{len(requests)}", "function": {
            "name": name, "arguments": args,
        }}], finish_reason="tool_calls")

    async def chat(*, messages, tools, on_text_delta=None, **kwargs):
        requests.append((len(tools), sum(len(m.content) for m in messages)))
        if len(requests) == 1:
            assert {"computer_discover", "computer_element_action", "computer_observe"} <= {t.name for t in tools}
            return propose("computer_discover", query="TestBoard", observe_if_unique=True)
        if mode in {"legacy", "auto"} or (mode in {"handoff", "interrupted_tail"} and tools):
            assert len(tools) == 3
            data = receipts[-1]
            if "apps" in data:
                return propose("computer_observe", operation="list_windows", target_ref=data["apps"][0]["target_ref"])
            if "windows" in data:
                return propose("computer_observe", operation="observe", target_ref=data["windows"][0]["target_ref"])
            if "elements" not in data:
                return propose("computer_observe", operation="observe", target_ref=data["target_ref"])
            row = data["elements"][0]
            if row["label"] == "Done":
                return ChatResponse(content="当前显示 Done。", finish_reason="stop")
            assert row["element_token"] in messages[-1].content
            return propose("computer_element_action", operation="click_element", element_id=row["element_token"],
                           target_ref=data["target_ref"], observation_ref=data["observation_ref"])
        assert not tools
        if mode == "reuse":
            row = receipts[-1]["elements"][0]
            assert row["element_token"] in messages[-1].content
            assert len(messages) == 3
            if row["label"] == "Done":
                return ChatResponse(content='{"op":"finish","answer":"当前显示 Done。"}', finish_reason="stop")
            return ChatResponse(content=json.dumps({"op": "click", "element": row["element_token"]}), finish_reason="stop")
        if len(requests) == 2:
            assert "frame-1" in messages[-1].content
            if mode == "handoff":
                return ChatResponse(content='{"op":"handoff"}')
            one = '{"op":"click","element":"frame-1"}\n'
            two = '{"op":"click","when":"Settings","role":"AXButton"}'
            if stream:
                await on_text_delta(one[:5])
                await on_text_delta(one[5:])
                # The first real tool result must arrive before the provider
                # produces the next command. No partial JSON should be exposed.
                await asyncio.wait_for(dispatched.wait(), timeout=8)
                if mode == "interrupted_tail":
                    return ChatResponse(content=one + two[:4], finish_reason="length")
                await on_text_delta(two)
            return ChatResponse(content=one + two, finish_reason="stop", usage={"total_tokens": 128})
        assert "frame-3" in messages[-1].content and "frame-1" not in messages[-1].content
        return ChatResponse(content='{"op":"finish","answer":"当前显示 Done。"}', finish_reason="stop")

    provider = SimpleNamespace(name="fixture", provider_id="local", model="text", supports_text_delta_stream=stream, chat=chat)
    agent = Agent(AgentInfo(name="build", steps=12, permission={"*": "allow"}), provider, session.id, str(tmp_path))
    agent._next_computer_task_text = instructions
    tools = [ToolDefinition(t.id, t.description, t.parameters.model_json_schema(), provider_id="tcode.builtin")
             for t in (ComputerDiscoverTool(), ComputerElementActionTool(), computer.ComputerObserveTool())]
    if mode != "catalog":
        monkeypatch.setattr(agent._engine, "_safe_get_tool_definitions", AsyncMock(return_value=tools))
    else:
        monkeypatch.setattr(agent._engine, "_safe_get_tool_definitions",
                            AsyncMock(wraps=agent._engine._safe_get_tool_definitions))
    monkeypatch.setattr(agent._engine, "_validate_outcome_candidate", AsyncMock(return_value=OutcomeValidationResult("pass")))

    async def run():
        outputs = []
        async for message in agent._engine.run_stream(instructions):
            if message.role == "tool":
                assert not message.tool_calls[0].error, message.content[:300]
                receipts.append(json.loads(message.content))
                if message.tool_calls[0].tool_name == "computer_element_action":
                    dispatched.set()
            outputs.append(message)
        return outputs

    messages = asyncio.run(run())
    calls = [m.tool_calls[0] for m in messages if m.role == "tool"]
    entries = [json.loads(line) for line in host.read_text().splitlines()]
    clicks = 5 if mode == "reuse" else 2
    expected = ["list_apps", "list_windows", "observe"] + ["click_element", "observe"] * clicks
    assert [e["operation"] for e in entries if e.get("status") == "completed_known"] == expected
    suffix = ":fixed-ax-index" if mode == "reuse" else ""
    assert [c.arguments["element_id"] for c in calls if c.tool_name == "computer_element_action"] == [
        f"frame-{i + 1}{suffix}" for i in range(clicks)]
    assert len(calls) == (7 if mode == "legacy" else 1 + clicks)
    measured = [c.metadata["computer_timing"] for c in calls if "observed_cycle_ms" in c.metadata["computer_timing"]]
    assert len(measured) == clicks and all(t["observed_cycle_ms"] >= t["total_ms"] - 1 for t in measured)
    assert len(requests) == {"legacy": 8, "auto": 4, "handoff": 5, "interrupted_tail": 4, "reuse": 7}.get(mode, 3)
    if mode in {"stream", "batch", "catalog"}:
        assert calls[1].metadata["computer_timing"]["source"] == ("stream" if stream else "decision")
        assert calls[2].metadata["computer_timing"]["source"] == "conditional"
        assert requests[1][1] < requests[0][1]
        assert agent.total_usage.total_tokens >= 128
        assert agent._engine._safe_get_tool_definitions.await_count == 1
    assert messages[-1].content == "当前显示 Done。"
    assert all('{"op":' not in m.content for m in messages if m.role == "assistant")
    assert agent._engine._computer_loop is None
    print("desktop-loop", mode, requests, [c.metadata["computer_timing"]["cycle_ms"] for c in calls])
