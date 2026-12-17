"""Observation delivery without a native driver, model call or local settings."""
import asyncio
import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tcode_agent.tools.builtin import computer
from tcode_agent.harness.prompt_builder import AgentPromptBuilder
from tcode_agent.providers.base import ChatMessage


@pytest.mark.parametrize(
    ("side_chat", "direct", "cancelled"),
    [(True, True, False), (True, True, True), (True, False, False), (False, True, False)],
)
def test_computer_intent_is_bound_to_direct_side_chat_turn(monkeypatch, side_chat, direct, cancelled):
    from tcode_agent.server import _shared as server

    message = "用计算器计算 7 + 5"
    parent = SimpleNamespace(id="parent", metadata={})
    child = SimpleNamespace(id="child", parent_id=parent.id, metadata={"side_question": side_chat},
                            agent_name="build", workdir=".", messages=[])
    agent = SimpleNamespace(agent_info=object(), messages=[],
                            set_permission_handler=lambda _: None, set_question_handler=lambda _: None,
                            set_agent_event_emitter=lambda _: None, set_next_user_input_images=lambda _: None)
    seen_intent = []

    async def run_stream(text, **kwargs):
        seen_intent.append(agent._next_computer_task_text)
        if cancelled:
            raise asyncio.CancelledError
        yield server.Message(role="assistant", content="12", id="answer")

    agent.run_stream = run_stream
    monkeypatch.setattr(server.SessionManager, "get", AsyncMock(side_effect=[child, parent]))
    monkeypatch.setattr(server, "_get_or_create_subagent_runtime_agent", AsyncMock(return_value=(agent, {})))
    monkeypatch.setattr(server, "_persist_live_session_messages", AsyncMock())
    monkeypatch.setattr(server, "_extract_subagent_details", lambda _: {})
    monkeypatch.setattr(server, "_update_worker_runtime_state", AsyncMock())
    monkeypatch.setattr(server.ServerState, "send_session_event", AsyncMock())
    monkeypatch.setattr(server.MCPManager, "initialize", AsyncMock())
    monkeypatch.setattr(server.SkillManager, "load", AsyncMock())
    monkeypatch.setattr(server, "computer_broker_client", object)
    finalize = AsyncMock()
    monkeypatch.setattr(server, "finalize_computer_task", finalize)

    result = asyncio.run(server._run_subagent_turn_background(
        child.id, parent.id, message, integrate_to_parent=False, direct_side_chat=direct,
    ))

    assert result["status"] == ("cancelled" if cancelled else "completed")
    assert seen_intent == [message if direct and side_chat else ""]
    if direct and side_chat:
        finalize.assert_awaited_once()
        assert finalize.await_args.args[0] == child.id
    else:
        finalize.assert_not_awaited()
    assert not server.ServerState.is_running(child.id)
    assert agent._next_computer_task_text == "" and agent._computer_task_intent is None


@pytest.mark.parametrize("require_image", [False, True])
@pytest.mark.parametrize("actionable", [False, True])
def test_observe_text_fallback_and_required_screenshot(monkeypatch, require_image, actionable):
    elements = [{"role": "AXButton", "label": "Save", "element_token": "fixture-token"}]
    observation = {"text_observation_available": True, "elements": elements,
                   "actionable_elements_available": actionable,
                   "coordinate_contract": {"coordinate_space": "normalized"}}
    if not require_image:
        observation["model_image"] = {"path": "/synthetic/capture.png"}
    request = AsyncMock(return_value={"status": "completed_known", "result": observation})
    monkeypatch.setattr(computer, "computer_broker_client", lambda: SimpleNamespace(request=request))
    monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1")
    monkeypatch.setenv("TCODE_COMPUTER_USE_ENABLED", "1")
    monkeypatch.setattr(computer.ConfigManager, "load", lambda *_: None)
    monkeypatch.setattr(computer.ConfigManager, "get_config_copy", lambda: {})
    monkeypatch.setattr(computer, "configured_model_supports_images", lambda *_: False)
    context = SimpleNamespace(session_id="fixture", call_id="observe",
                              extra={"provider": SimpleNamespace(provider_id="local", model="text")})
    result = asyncio.run(computer.ComputerObserveTool().execute({
        "operation": "observe", "target_ref": "window_" + "a" * 32, "require_image": require_image,
    }, context))
    request.assert_awaited_once()
    assert "require_image" not in request.await_args.args[1]
    assert result.metadata["model_images"] == []
    if require_image:
        assert result.error == "screenshot_unavailable" and result.metadata["retryable"] is False
        assert result.metadata["should_end_turn"] is not actionable
        assert "coordinate_contract" not in result.output
        assert json.loads(result.output)["elements"] == elements
    else:
        assert not result.error
        delivered = json.loads(result.output)
        assert delivered["elements"] == elements and delivered["image_attached_to_model_input"] is False
        assert "coordinate_contract" not in delivered and "/synthetic/capture.png" not in result.output


@pytest.mark.parametrize("capture", ["present", "deleted", "invalid", "service_change", "mismatched_ref"])
def test_required_capture_must_reach_actual_model_input(monkeypatch, tmp_path, capture):
    png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jgckAAAAASUVORK5CYII=")
    path = tmp_path / "capture.png"
    path.write_bytes(png)
    request = AsyncMock(return_value={"status": "completed_known", "result": {
        "screenshot_service_authorized": "local",
        "model_image": {"path": str(path), "mime_type": "image/png", "size": len(png)},
    }})
    monkeypatch.setattr(computer, "computer_broker_client",
                        lambda: SimpleNamespace(request=request, capture_root=str(tmp_path)))
    monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1")
    monkeypatch.setenv("TCODE_COMPUTER_USE_ENABLED", "1")
    monkeypatch.setattr(computer.ConfigManager, "load", lambda *_: None)
    monkeypatch.setattr(computer.ConfigManager, "get_config_copy", lambda: {})
    monkeypatch.setattr(computer, "configured_model_supports_images", lambda *_: True)
    context = SimpleNamespace(session_id="fixture", call_id="observe",
                              extra={"provider": SimpleNamespace(provider_id="local", model="vision")})
    result = asyncio.run(computer.ComputerObserveTool().execute({
        "operation": "observe", "target_ref": "window_" + "a" * 32, "require_image": True,
    }, context))
    assert "image_attached_to_model_input" not in json.loads(result.output)
    if capture == "deleted":
        path.unlink()
    elif capture == "invalid":
        path.write_bytes(b"not an image")

    builder = AgentPromptBuilder(SimpleNamespace(provider=context.extra["provider"]))
    if capture == "service_change":
        builder.agent.provider = SimpleNamespace(provider_id="different", model="vision")
    elif capture == "mismatched_ref":
        result.metadata["model_images"][0]["observation_ref"] = "obs_" + "a" * 32
    monkeypatch.setattr(builder, "_configured_image_input_support", lambda: True)
    tool_message = builder._tool_chat_message_for_prompt(SimpleNamespace(
        content=result.output, tool_calls=[{"tool_name": "computer_observe", "metadata": result.metadata}],
    ), tool_call_id="observe")
    original = [
        ChatMessage(role="user", content="核对截图"),
        ChatMessage(role="assistant", content="", tool_calls=[{
            "id": "observe", "function": {"name": "computer_observe", "arguments": {}},
        }]),
        tool_message,
        ChatMessage(role="user", content="内部合成提示"),
    ]
    expanded, required, missing = builder._assemble_tool_image_input(original, [tool_message])
    payload_images = [image for message in expanded for image in message.images or []]
    assert required and missing == (capture != "present")
    assert bool(payload_images) == (capture == "present")
    assert ("截图已装入" in tool_message.content) == (capture == "present")
    if payload_images:
        assert base64.b64decode(payload_images[0]["data_url"].split(",", 1)[1]) == png
    request.assert_awaited_once()


def test_desktop_action_image_supersedes_old_observation_and_survives_skipped_tail():
    builder = AgentPromptBuilder(SimpleNamespace())
    names = ["computer_observe", "computer_element_action", "computer_scroll"]
    images = [{"source": "computer_observation", "observation_ref": "obs_" + str(i) * 32} for i in range(2)]
    results = [ChatMessage(role="tool", content="done", tool_call_id=str(i),
                           images=[images[i]] if i < 2 else None, skipped_computer_step=i == 2)
               for i in range(3)]
    messages = [ChatMessage(role="assistant", content="", tool_calls=[
        {"id": str(i), "function": {"name": name, "arguments": {}}} for i, name in enumerate(names)
    ]), *results]
    expanded, _, _ = builder._assemble_tool_image_input(messages, results)
    assert [img for m in expanded for img in m.images or []] == [images[1]]
    tool = SimpleNamespace(tool_name="computer_element_action", state="error", error="stopped",
                           metadata={"requires_computer_image": True})
    msg = SimpleNamespace(tool_calls=[tool], content="prior result")
    builder._tool_model_images_for_prompt = lambda _: pytest.fail("superseded screenshot loaded")
    prior = builder._tool_chat_message_for_prompt(msg, tool_call_id="old", superseded_desktop=True)
    assert not prior.requires_computer_image and not prior.images and prior.is_error and "prior result" in prior.content


@pytest.mark.parametrize('latest_present', [True, False])
def test_reobserving_requires_latest_capture_not_superseded_image(latest_present):
    builder = AgentPromptBuilder(SimpleNamespace())
    messages, results = [], []
    for index in range(2):
        call_id = f'observe-{index}'
        messages.append(ChatMessage(role='assistant', content='', tool_calls=[{
            'id': call_id, 'function': {'name': 'computer_observe', 'arguments': {}},
        }]))
        image = {'source': 'computer_observation', 'data_url': 'data:image/png;base64,fixture'}
        result = ChatMessage(role='tool', content='observed', tool_call_id=call_id,
                             images=[image] if index == 0 or latest_present else [],
                             requires_computer_image=True)
        messages.append(result)
        results.append(result)
    expanded, required, missing = builder._assemble_tool_image_input(messages, results)
    assert required and missing is not latest_present
    assert sum(len(m.images or []) for m in expanded) == int(latest_present)


@pytest.mark.parametrize("visual", [False, True])
def test_single_wait_call_keeps_twenty_minutes_of_progress_local(monkeypatch, visual):
    elapsed = 0
    calls = []

    async def sleep(seconds):
        nonlocal elapsed
        elapsed += seconds

    async def request(operation, payload):
        assert operation == "observe" and payload["target_ref"] == target
        calls.append(bool(payload.get("local_wait_probe")))
        current = "1/3" if elapsed >= 1200 else "0/3"
        data = {"elements": [{"label": "cat.jpg, 昨天, 3/3"}, {"label": f"cat.jpg, 今天, {current}"}]}
        if not calls[-1]:
            data.update(model_image={"path": "/fixture/result.png"}, screenshot_service_authorized="local")
        return {"status": "completed_known", "result": data}

    target = "target_" + "a" * 32
    monkeypatch.setattr(computer.asyncio, "sleep", sleep)
    monkeypatch.setattr(computer, "computer_broker_client",
                        lambda: SimpleNamespace(request=request, capture_root="/fixture"))
    monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1")
    monkeypatch.setenv("TCODE_COMPUTER_USE_ENABLED", "1")
    monkeypatch.setattr(computer.ConfigManager, "load", lambda *_: None)
    monkeypatch.setattr(computer.ConfigManager, "get_config_copy", lambda: {})
    monkeypatch.setattr(computer, "configured_model_supports_images", lambda *_: True)
    context = SimpleNamespace(session_id="fixture", call_id="wait", abort=None, report_progress=AsyncMock(),
                              extra={"provider": SimpleNamespace(provider_id="local", model="vision")})
    result = asyncio.run(computer.ComputerObserveTool().execute({
        "operation": "observe", "target_ref": target, "require_image": visual,
        "wait_for": {"anchors": ["cat.jpg", "今天"], "progress_at_least": 1},
    }, context))
    assert elapsed >= 1200 and calls.count(True) > 40
    assert calls == [True] * calls.count(True) + ([False] if visual else [])
    context.report_progress.assert_awaited_once()
    assert len(result.metadata["model_images"]) == int(visual)
    if not visual:
        assert result.metadata["computer_local_wait"] == "matched" and result.metadata["should_end_turn"]
        assert "1/3" in result.output


def test_wait_rejects_ambiguous_cards_and_partial_status():
    condition = computer.ComputerWaitCondition(anchors=["cat"], text="完成", failure_text=["失败"])
    assert condition.check([{"label": "cat, 未完成"}])[0] == "pending"
    assert condition.check([{"label": "cat, 完成"}])[0] == "matched"
    assert condition.check([{"label": "cat, 失败"}])[0] == "failed"
    assert condition.check([{"label": "cat, 完成"}, {"label": "cat, 未完成"}])[0] == "unavailable"
    assert condition.check([])[0] == "unavailable"


def test_stop_during_local_wait(monkeypatch):
    event = asyncio.Event()
    async def progress(_):
        event.set()
    client = SimpleNamespace(request=AsyncMock(return_value={"status": "completed_known",
        "result": {"elements": [{"label": "job, 0/2"}]}}))
    parsed = computer.ComputerParameters(operation="observe", target_ref="target_" + "b"*32,
        require_image=True, wait_for={"anchors": ["job"], "progress_at_least": 2})
    result = asyncio.run(computer.ComputerTool()._wait_locally(client, {}, parsed,
        SimpleNamespace(abort=event, report_progress=progress)))
    assert result.metadata["computer_local_wait"] == "cancelled"
    client.request.assert_awaited_once()


def test_wait_timeout_cancels_the_only_pending_read(monkeypatch):
    cancelled = []
    async def slow_read(*_):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(True)
    monkeypatch.setattr(computer, "computer_broker_client", lambda: SimpleNamespace(request=slow_read))
    monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1")
    monkeypatch.setenv("TCODE_COMPUTER_USE_ENABLED", "1")
    context = SimpleNamespace(session_id="wait", call_id="timeout", extra={}, abort=None)
    result = asyncio.run(computer.ComputerObserveTool().execute({
        "operation": "observe", "target_ref": "target_" + "a"*32,
        "wait_for": {"anchors": ["job"], "text": "ready", "timeout_seconds": 1},
    }, context))
    assert cancelled == [True]
    assert result.metadata["computer_local_wait"] == "timeout"
    assert result.metadata["should_end_turn"] and not result.metadata["model_images"]


def test_local_text_wait_limits_multiline_matches_to_task_card():
    condition = computer.ComputerWaitCondition(anchors=["cat.jpg", "17:36"], progress_at_least=1,
                                              region=(0.10, 0.10, 0.55, 0.48))
    def line(text, x, y):
        return {"text": text, "x": x, "y": y, "w": .15, "h": .03}
    lines = [line("cat.jpg", .15, .15), line("17:36", .15, .20), line("0／3", .15, .25),
             line("3/3", .70, .25)]
    data = {"elements": [{"label": "查看任务"}], "local_wait_lines": lines}
    assert condition.check_receipt(data)[0] == "pending"
    lines[2]["text"] = "1/3"
    assert condition.check_receipt(data)[0] == "matched"
    lines.append(line("cat.jpg", .15, .32))
    assert condition.check_receipt(data)[0] == "unavailable"
    lines.clear()
    assert condition.check_receipt(data)[0] == "unavailable"


@pytest.mark.parametrize("local_wait", [False, True])
def test_bounded_computer_wait_survives_idle_watchdog(monkeypatch, local_wait):
    from tcode_agent.server.stream_activity import StreamActivityTracker

    now = [0.]
    activity = StreamActivityTracker(clock=lambda: now[0])
    async def request(operation, payload):
        now[0] = 1200 if local_wait else 600
        assert activity.idle_seconds() == 0
        assert activity.elapsed_seconds() == now[0]
        if local_wait:
            return {"status": "completed_known", "result": {"elements": [{"label": "job, 1/1"}]}}
        return {"status": "rejected", "error_code": "approval_expired"}

    monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1")
    monkeypatch.setenv("TCODE_COMPUTER_USE_ENABLED", "1")
    monkeypatch.setattr(computer, "computer_broker_client", lambda: SimpleNamespace(request=request))
    ctx = SimpleNamespace(session_id="task", call_id="observe", abort=None,
                          extra={"__computer_stream_wait__": activity.wait_for_computer})
    args = {"operation": "observe", "target_ref": "target_" + "a"*32}
    if local_wait:
        args["wait_for"] = {"anchors": ["job"], "progress_at_least": 1}
    result = asyncio.run(computer.ComputerObserveTool().execute(args, ctx))
    assert result.metadata["should_end_turn"] and not result.metadata["model_images"]
    if local_wait:
        assert result.metadata["computer_local_wait"] == "matched"
    else:
        assert result.metadata["execution_skipped"] and "授权请求已到期" in result.output
    now[0] += 601
    assert activity.idle_seconds() == 601
    with activity.wait_for_computer(5):
        now[0] += 6
        assert activity.idle_seconds() >= 600


def test_detail_view_heading_remains_bound_to_same_progress_caption():
    condition = computer.ComputerWaitCondition(anchors=["候选画像"], text="已完成")
    heading = {"text": "候选画像", "x": .04, "y": .18, "w": .15, "h": .05}
    caption = {"text": "透明水彩／ 1024 × 1024／ 正在生成 0/3", "x": .04, "y": .238, "w": .34, "h": .026}
    lines = [heading, caption]
    bound, total = condition.bind_progress_caption(lines)
    assert total == 3
    for status, expected in [("正在生成 1/3", "pending"), ("未完成 3 张", "unavailable"),
                             ("已完成 3 张", "matched")]:
        caption["text"] = "透明水彩／ 1024 × 1024／ " + status
        assert bound.check_receipt({"local_wait_lines": lines}, total)[0] == expected
    caption["text"] = "另一项任务／ 已完成 3 张"
    assert bound.check_receipt({"local_wait_lines": lines}, total)[0] == "unavailable"
    caption["text"] = "透明水彩／ 正在生成 1/3"
    assert condition.bind_progress_caption(lines + [dict(caption, x=.6)]) == (condition, None)
