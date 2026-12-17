"""Desktop screenshots are read only by the explicitly authorized service."""
import asyncio
import base64
import hashlib
import json
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from tcode_agent.tools.builtin import computer, computer_vision


WINDOW = "target_" + "b" * 32
OBS = "obs_" + "c" * 32


@pytest.fixture
def split(monkeypatch, tmp_path):
    data = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jgckAAAAASUVORK5CYII=")
    root = tmp_path / "captures"
    root.mkdir()
    capture = root / "frame.png"
    capture.write_bytes(data)
    image = dict(path=str(capture), size=len(data), sha256=hashlib.sha256(data).hexdigest(), mime_type="image/png")
    config = {"vision_model": "kimi/kimi-k2.6", "provider": {
        "deepseek": {"models": {"planner": {"supports_images": False}}},
        "kimi": {"models": {"kimi-k2.6": {"supports_images": True}}},
    }}
    view = dict(model_image=image, target_ref=WINDOW, observation_ref=OBS, screenshot_service_authorized="kimi",
                coordinate_contract={"coordinate_space": "normalized"}, text_observation_available=True,
                elements=[{"role": "AXWindow", "label": "test"}])
    audit = {"status": "completed_known", "operation": "observe", "timing": {"host_ms": 5}}
    request = AsyncMock(return_value={"status": "completed_known", "result": view, "audit": audit})
    client = SimpleNamespace(request=request, capture_root=str(root), config=SimpleNamespace(background_only=True))
    monkeypatch.setattr(computer, "computer_broker_client", lambda: client)
    monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1")
    monkeypatch.setenv("TCODE_COMPUTER_USE_ENABLED", "1")
    monkeypatch.setattr(computer.ConfigManager, "load", lambda *_: None)
    monkeypatch.setattr(computer.ConfigManager, "get_config_copy", lambda: config)
    planner = SimpleNamespace(provider_id="deepseek", model="planner")
    ctx = SimpleNamespace(session_id="test", call_id="read", abort=None, extra={
        "provider": planner, "workdir": str(tmp_path),
        "computer_task_intent": {"task_id": "test", "text": "do not send the full task"}})
    response = SimpleNamespace(content="B17 = -39", tool_calls=[], finish_reason="stop")
    reader = SimpleNamespace(provider_id="kimi", model_ref="kimi/kimi-k2.6", close=AsyncMock(), chat=AsyncMock(return_value=response))
    factory = Mock(return_value=reader)
    monkeypatch.setattr(computer_vision, "create_provider", factory)
    def run(**args):
        return asyncio.run(computer.ComputerObserveTool().execute(
            {"operation": "observe", "target_ref": WINDOW, **args}, ctx))
    return SimpleNamespace(run=run, request=request, reader=reader, factory=factory, response=response,
                           capture=capture, data=data, root=root, tmp_path=tmp_path, image=image,
                           planner=planner, ctx=ctx, config=config, view=view)


def test_split_reader_no_image_to_planner_or_full_task_to_reader(split):
    result = split.run(visual_question="B17?")
    assert result.error is None
    out = json.loads(result.output)
    assert out["visual_readout"] == {"model": "kimi/kimi-k2.6", "text": "B17 = -39"}
    assert out["image_attached_to_model_input"] is False
    assert out["coordinate_contract"] == split.view["coordinate_contract"]
    assert not result.metadata["model_images"] and not result.metadata.get("requires_computer_image")
    assert str(split.capture) not in result.output and "base64" not in result.output
    payload = split.request.await_args.args[1]
    assert payload["screenshot_service"] == "kimi" and payload["screenshot_model"] == "kimi/kimi-k2.6"
    assert "visual_question" not in payload
    kwargs = split.reader.chat.await_args.kwargs
    assert "tools" not in kwargs and kwargs["extra_body"]["thinking"]["type"] == "disabled"
    system, user = kwargs["messages"]
    assert "do not send" not in system.content and user.content == "B17?"
    assert len(user.images) == 1 and user.images[0]["source"] == "computer_observation"
    assert base64.b64decode(user.images[0]["data_url"].split(",")[1]) == split.data
    assert result.metadata["computer_timing"]["steps"][0]["vision_ms"] >= 0
    assert result.metadata["computer_timing"]["steps"][0]["vision_requests"] == 1
    split.reader.close.assert_awaited_once()


def test_replaced_capture_while_reader_runs_never_delivers_stale_text(split):
    async def replace_frame(**kwargs):
        split.capture.write_bytes(split.data + b"new")
        return split.response
    split.reader.chat.side_effect = replace_frame
    result = split.run(visual_question="日期")
    assert result.error == "visual_readout_unavailable" and split.response.content not in result.output
    split.reader.chat.assert_awaited_once()
    split.reader.close.assert_awaited_once()


def test_text_observation_needs_no_auxiliary_request(split):
    result = split.run()
    assert result.error is None and not result.metadata["model_images"]
    assert "coordinate_contract" not in json.loads(result.output)
    assert split.request.await_args.args[1]["screenshot_service"] == "kimi"
    split.factory.assert_not_called()


def test_one_pixel_invalidates_only_the_selected_region(split):
    from PIL import Image
    state = computer_vision.TurnVision()
    split.ctx.extra["__computer_turn_vision__"] = state
    split.ctx.extra["computer_task_intent"].update(turn_id="one", text="请只读取窗口左上角的合计")
    split.request.return_value["audit"].update(epoch=1, generation=1, task_id=split.ctx.session_id)
    split.view.update(pid=11, window_id=22)
    img = Image.new("RGB", (128, 128), "white")
    img.paste("red", (64, 0, 128, 128))

    def read():
        img.save(split.capture)
        data = split.capture.read_bytes()
        split.image.update(sha256=hashlib.sha256(data).hexdigest(), size=len(data))
        return split.run(visual_question="合计是多少", visual_region=[0, 0, 0.5, 0.5])

    first = read()
    assert not first.error and json.loads(first.output)["visual_readout"]["region"] == [0, 0, .5, .5]
    assert "visual_region" not in split.request.await_args.args[1]
    request = split.reader.chat.await_args.kwargs["messages"][1].images[0]
    with Image.open(BytesIO(base64.b64decode(request["data_url"].partition(",")[2]))) as sent:
        assert sent.size == (192, 192) and sent.getextrema() == ((255, 255),) * 3
    img.putpixel((64, 20), (0, 0, 0))
    assert read().metadata["computer_timing"]["steps"][0]["vision_cache_hit"] == 1
    assert split.reader.chat.await_count == 1
    img.putpixel((63, 20), (254, 255, 255))
    assert not read().error and split.reader.chat.await_count == 2
    assert split.request.await_count == 3
    asyncio.run(state.close())


@pytest.mark.parametrize("case", ["whole", "coordinates", "broken", "no_reader"])
def test_never_expand_an_explicit_region_when_unavailable(split, case):
    split.ctx.extra["computer_task_intent"]["text"] = "只识别截图左半边的文字"
    if case == "no_reader":
        split.config.pop("vision_model")
    area = [0, 0, 1, 1] if case == "whole" else None
    result = split.run(visual_question="文字坐标" if case == "coordinates" else "文字是什么", visual_region=area)
    assert result.error in {"visual_region_unavailable", "visual_readout_unavailable"}
    assert not result.metadata["model_images"]
    split.reader.chat.assert_not_called()


@pytest.mark.parametrize("change", ["same", "new_bytes", "new_question", "new_turn", "epoch", "generation",
                                    "window", "settings", "semantics", "withdrawn", "revoked", "disabled"])
def test_identical_authorized_frame_reuse_has_a_strict_scope(split, monkeypatch, change):
    state = computer_vision.TurnVision()
    split.ctx.extra["__computer_turn_vision__"] = state
    intent = split.ctx.extra["computer_task_intent"]
    intent["turn_id"] = "one"
    audit = split.request.return_value["audit"]
    audit.update(epoch=1, generation=1, task_id=split.ctx.session_id)
    split.view.update(pid=11, window_id=22)
    question = "Read the total"
    monkeypatch.setenv("TCODE_COMPUTER_REUSE_VISION", "0" if change == "disabled" else "1")
    first = split.run(visual_question=question)
    assert not first.error
    split.view["observation_ref"] = "obs_" + "f" * 32
    if change == "new_bytes":
        data = split.data + b"changed"
        split.capture.write_bytes(data)
        split.image.update(sha256=hashlib.sha256(data).hexdigest(), size=len(data))
    if change == "new_question":
        question += " and the individual values"
    if change == "new_turn":
        intent["turn_id"] = "two"
    if change in ("epoch", "generation"):
        audit[change] += 1
    if change == "window":
        split.view["window_id"] += 1
    if change == "semantics":
        split.view["result_fingerprint"] = "different AX state"
    if change == "settings":
        split.config["provider"]["kimi"]["revision"] = 2
    if change == "withdrawn":
        split.view.pop("screenshot_service_authorized")
    if change == "revoked":
        split.capture.unlink()
    second = split.run(visual_question=question)
    assert split.request.await_count == 2  # Always a fresh host observation.
    assert bool(second.error) is (change in {"withdrawn", "revoked"})
    if change == "same":
        assert json.loads(second.output)["observation_ref"] == split.view["observation_ref"]
        assert second.metadata["computer_timing"]["steps"][0]["vision_cache_hit"] == 1
        assert "vision_requests" not in second.metadata["computer_timing"]["steps"][0]
    else:
        assert "vision_cache_hit" not in second.metadata["computer_timing"]["steps"][0]
    assert split.reader.chat.await_count == (1 if change in {"same", "withdrawn", "revoked"} else 2)
    asyncio.run(state.close())
    assert state.last is None and state.reader is None
    assert split.factory.call_count == split.reader.close.await_count


def test_failed_reader_is_not_cached_and_never_suppresses_a_fresh_read(split):
    state = computer_vision.TurnVision()
    split.ctx.extra["__computer_turn_vision__"] = state
    split.ctx.extra["computer_task_intent"]["turn_id"] = "one"
    split.request.return_value["audit"].update(epoch=1, generation=1, task_id=split.ctx.session_id)
    split.reader.chat.side_effect = [TimeoutError("no answer"), split.response]
    assert split.run(visual_question="read the total").error == "visual_readout_unavailable"
    assert state.last is None and state.reader is None
    assert not split.run(visual_question="read the total").error
    assert split.reader.chat.await_count == 2
    asyncio.run(state.close())


@pytest.mark.parametrize("case", ["different_service", "different_target", "wrong_ref", "digest", "outside",
                                  "symlink", "unknown", "missing", "managed", "unavailable", "text_reader"])
def test_no_implicit_or_unbound_transfer(split, case):
    if case == "different_service":
        split.view["screenshot_service_authorized"] = "deepseek"
    elif case == "different_target":
        split.view["target_ref"] = "target_" + "d" * 32
    elif case == "wrong_ref":
        split.view["observation_ref"] = "stale"
    elif case == "digest":
        split.capture.write_bytes(b"A" * len(split.data))
    elif case == "outside":
        path = split.tmp_path / "outside.png"
        path.write_bytes(split.data)
        split.image["path"] = str(path)
    elif case == "symlink":
        path = split.root / "link"
        path.symlink_to(split.capture)
        split.image["path"] = str(path)
    elif case == "unknown":
        split.config["vision_model"] = "other/vlm"
    elif case == "missing":
        del split.config["vision_model"]
    elif case == "managed":
        split.planner._web_managed = True
    elif case == "unavailable":
        split.capture.unlink()
    elif case == "text_reader":
        split.config["provider"]["kimi"]["models"]["kimi-k2.6"]["supports_images"] = False
    result = split.run(require_image=True)
    assert result.error and not result.metadata["model_images"] and result.metadata["should_end_turn"]
    split.factory.assert_not_called()
    assert str(split.capture) not in result.output


@pytest.mark.parametrize("case", ["truncated", "provider_changed", "model_changed", "exception", "tools"])
def test_reader_cannot_issue_actions_or_claim_incomplete_results(split, case):
    if case == "truncated":
        split.response.finish_reason = "length"
    elif case == "provider_changed":
        split.reader.provider_id = "wrong"
    elif case == "model_changed":
        split.reader.model_ref = "kimi/other"
    elif case == "exception":
        split.reader.chat.side_effect = TimeoutError("sensitive response")
    elif case == "tools":
        split.response.tool_calls = [{"function": {"name": "computer_press_key"}}]
    result = split.run(require_image=True)
    assert result.error == "visual_readout_unavailable" and not result.metadata["model_images"]
    assert "sensitive" not in result.output and "B17" not in result.output
    if case in {"provider_changed", "model_changed"}:
        split.reader.chat.assert_not_called()
    split.reader.close.assert_awaited_once()
    split.request.assert_awaited_once()


@pytest.mark.parametrize("revoked", [False, True])
def test_connection_retry_bound_to_existing_capture(split, revoked):
    def flaky(**kwargs):
        if split.reader.chat.await_count == 1:
            if revoked:
                split.capture.unlink()
            raise computer_vision.ProviderConnectionError("offline")
        return split.response
    split.reader.chat.side_effect = flaky
    result = split.run(require_image=True)
    split.request.assert_awaited_once()
    assert split.reader.chat.await_count == (1 if revoked else 2)
    assert result.metadata["computer_timing"]["steps"][0]["vision_requests"] == (1 if revoked else 2)
    assert bool(result.error) is revoked
    if not revoked:
        assert split.reader.chat.await_args_list[0] == split.reader.chat.await_args_list[1]
        assert "B17 = -39" in result.output
    split.reader.close.assert_awaited_once()


@pytest.mark.parametrize("cancelled", [True, False])
def test_readout_only_on_approved_action_feedback(split, cancelled, monkeypatch):
    monkeypatch.setenv("TCODE_COMPUTER_AUTO_OBSERVE", "1")
    split.ctx.abort = asyncio.Event()
    question = "B17?"
    reads = []
    def check_read(ctx, args):
        reads.append(args)
        return True
    split.ctx.extra["__computer_read_allowed__"] = check_read
    def broker(op, payload):
        assert "visual_question" not in payload and "require_image" not in payload
        assert payload["screenshot_service"] == "kimi"
        audit = dict(task_id="test", operation=op, status="completed_known", epoch=1, generation=2)
        if op == "click_element":
            if cancelled:
                split.ctx.abort.set()
            audit["action_id"] = "a" * 32
            return dict(executed=True, outcome_known=True, status="completed_known", audit=audit,
                        result={"target_ref": WINDOW, "action_receipt": {"verification": "pending"}})
        assert op == "observe" and payload["feedback_for"] == "a" * 32
        return dict(status="completed_known", audit=audit, result=split.view)
    split.request.side_effect = broker
    result = asyncio.run(computer.ComputerElementActionTool().execute({
        "operation":"click_element", "target_ref": WINDOW, "observation_ref":"obs_"+"e"*32,
        "element_id":"nav:option", "visual_question": question,
    }, split.ctx))
    assert not result.error and not result.metadata.get("model_images")
    assert [c.args[0] for c in split.request.await_args_list] == (["click_element"] if cancelled else ["click_element","observe"])
    if cancelled:
        split.factory.assert_not_called()
        assert not reads
    else:
        assert reads[0]["require_image"] and reads[0]["visual_question"] == question
        assert json.loads(result.output)["visual_readout"]["text"] == "B17 = -39"
        split.reader.chat.assert_awaited_once()


@pytest.mark.parametrize("case", ["full", "explicit", "missing", "empty", "incomplete", "no_shape", "truncated",
                                  "no_header", "different_table", "denied", "reader_fails", "stale", "broken_guard",
                                  "clipped", "duplicate", "hidden", "english_image"])
def test_single_frame_table_backup_never_replays_or_bypasses_permission(split, monkeypatch, case):
    monkeypatch.setenv("TCODE_COMPUTER_AUTO_OBSERVE", "1")
    split.ctx.extra["computer_task_intent"]["text"] = "请用截图读取数量" if case == "explicit" else "查看数量"
    if case == "english_image":
        split.ctx.extra["computer_task_intent"]["text"] = "Read the numbers from an image of the window."
    split.ctx.extra["__computer_read_allowed__"] = lambda ctx, args: case != "denied"
    def check_guard(view, audit, digest):
        if case == "broken_guard":
            raise ValueError("unverified")
        return case != "stale"
    split.ctx.extra["__computer_read_guard__"] = check_guard
    cells = [
        {"role":"AXTable", "element_index":1, "label":"Table 1, 2 rows, 1 column"},
        {"role":"AXRow", "element_index":2, "parent_index":1, "label":"1"},
        {"role":"AXCell", "element_index":3, "parent_index":2, "label":"数量"},
        {"role":"AXRow", "element_index":4, "parent_index":1, "label":"2"},
        {"role":"AXCell", "element_index":5, "parent_index":4, "value":0},
        {"role":"AXColumn", "element_index":6, "parent_index":1, "label":"A"},
    ]
    if case == "empty":
        cells[4]["value"] = " "
    if case == "clipped":
        cells[4]["content_truncated"] = True
    if case == "duplicate":
        cells[4]["element_index"] = cells[2]["element_index"]
    if case == "hidden":
        cells[4]["hidden"] = True
    if case in ("missing", "reader_fails", "stale", "broken_guard"):
        cells.pop(4)
    if case == "no_header":
        cells.pop(2)
    if case == "incomplete":
        cells[0]["label"] = "Table 1, 200 rows, 1 column"
    if case == "no_shape":
        cells[0]["label"] = "table"
    if case == "truncated":
        cells[4]["label"] = "value" * 1000
    if case == "different_table":
        cells.append({"role":"AXTable","element_index":7})
    split.view["elements"].extend(cells)
    if case == "reader_fails":
        split.reader.chat.side_effect = TimeoutError("offline")
    def dispatch(op, args):
        assert not {"table_question", "visual_question", "prefer_table"} & set(args)
        audit = dict(task_id="test", operation=op, status="completed_known", epoch=9, generation=3)
        if op == "click_element":
            audit["action_id"] = "a"*32
            return dict(executed=True, outcome_known=True, status="completed_known", audit=audit,
                        result={"target_ref":WINDOW, "action_receipt":{"verification":"pending"}})
        assert op == "observe" and args["feedback_for"] == "a"*32
        return dict(status="completed_known", audit=audit, result=split.view)
    split.request.side_effect = dispatch
    result = asyncio.run(computer.ComputerElementActionTool().execute({
        "operation": "click_element", "target_ref":WINDOW, "observation_ref":"obs_"+"e"*32,
        "element_id":"nav:tab", "table_question":"读取数量",
    }, split.ctx))
    assert [c.args[0] for c in split.request.await_args_list] == (
        ["click_element"] if case == "denied" else ["click_element", "observe"])
    if case == "denied":
        split.factory.assert_not_called()
        assert result.metadata["computer_verification_pending"]
    elif case in ("stale", "broken_guard"):
        split.factory.assert_not_called()
        assert result.metadata["computer_dispatched"] and result.metadata["should_end_turn"]
        assert result.metadata["computer_feedback_error"] == "navigation_unverified"
        assert result.metadata["computer_timing"]["steps"][-1]["navigation_veto"] == 1
        assert not result.metadata["retryable"]
    elif case == "full":
        split.factory.assert_not_called()
        picture = json.loads(result.output)
        assert picture["observed_table_rows"][1]["cells"] == [0]
        assert "coordinate_contract" not in picture
        assert result.metadata["computer_timing"]["steps"][-1]["native_table_hit"] == 1
    elif case == "reader_fails":
        assert result.metadata["should_end_turn"] and not result.metadata["retryable"]
        assert result.metadata["computer_feedback_error"] == "visual_readout_unavailable"
    else:
        split.reader.chat.assert_awaited_once()
        assert split.reader.chat.await_args.kwargs["messages"][-1].content == "读取数量"
        assert json.loads(result.output)["visual_readout"]["text"] == "B17 = -39"


@pytest.mark.parametrize("code", ["background_only", "foreground_required", "background_unavailable"])
def test_background_only_stops_on_driver_escalation_without_replaying_the_action(split, code):
    split.request.return_value = {
        "status": "rejected", "error_code": code, "executed": False, "outcome_known": True,
        "result": {"escalation": {"recommended": "foreground"}},
        "audit": {"operation": "click_element", "status": "rejected", "error_code": code},
    }
    result = asyncio.run(computer.ComputerElementActionTool().execute({
        "operation": "click_element", "target_ref": WINDOW, "observation_ref": OBS,
        "element_id": "nav:option", "visual_question": "Which tab is selected?",
    }, split.ctx))
    assert result.error == code
    assert result.metadata["should_end_turn"] and not result.metadata["retryable"]
    assert "request_foreground_grant" not in result.output
    split.request.assert_awaited_once()
    assert split.request.await_args.args[0] == "click_element"
    assert split.request.await_args.args[1]["delivery_mode"] == "background"
    split.factory.assert_not_called()


def test_rows_stay_aligned_and_native_debug_actions_are_not_sent():
    rows = [{"element_index": 0, "role": "AXTable", "label": "A"},
            {"element_index": 1, "parent_index": 0, "role": "AXRow", "label": "17"},
            {"element_index": 2, "parent_index": 1, "role": "AXCell", "label": "B17",
             "actions": ["AXPress", "Name:private\nTarget:0xabcd"]},
            {"element_index": 3, "parent_index": 1, "role": "AXCell", "value": 0},
            {"element_index": 4, "parent_index": 1, "role": "AXCell", "label": "-39"},
            {"element_index": 5, "parent_index": 99, "role": "AXCell", "label": "unbound"}]
    result = computer.observation_output({"elements": rows, "truncated": True})
    assert result["observed_table_rows"] == [{"table": "A", "row": "17", "cells": ["B17", 0, "-39"]}]
    assert result["elements"][2]["actions"] == ["AXPress"]
    assert result["truncated"] and len(rows[2]["actions"]) == 2
