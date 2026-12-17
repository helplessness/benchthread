"""The visual model sees one authorized frame, not a transcript or local path."""
import asyncio
import base64
from io import BytesIO
from types import SimpleNamespace as NS

import pytest

from tcode_agent.browser import vision
from tcode_agent.providers.base import ChatResponse
from tcode_agent.types import Usage
from tcode_agent.tools.builtin import computer_vision

REF = "kimi/kimi-k2.6"
IMAGE = b"\xff\xd8\xffabc"


@pytest.fixture
def context(tmp_path, monkeypatch):
    monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1")
    monkeypatch.setattr(vision.ConfigManager, "get_config_copy", lambda: {})
    monkeypatch.setattr(computer_vision, "reader_for", lambda *_: REF)
    calls, closed = [], []
    async def close():
        closed.append(True)
    def create(path, ref, **opts):
        assert path == str(tmp_path) and ref == REF and opts["single_attempt"]
        return NS(model_ref=ref, provider_id="kimi", close=close)
    async def chat(**kwargs):
        assert kwargs["_desktop_provider"].model_ref == REF and kwargs["_desktop_stage"] == "browser_vision"
        assert kwargs["tools"] == [] and kwargs["extra_body"]["thinking"]["type"] == "disabled"
        sys, request = kwargs["messages"]
        assert not sys.images and len(request.images) == 1 and "PRIVATE_CHAT" not in request.content
        assert request.images[0]["source"] == "browser_observation"
        calls.append(base64.b64decode(request.images[0]["data_url"].partition(",")[2]))
        return ChatResponse(content="Example", usage={"prompt_tokens": 40, "completion_tokens": 10, "total_tokens": 50})
    monkeypatch.setattr(vision, "create_provider", create)
    a = NS(messages=[NS(role="user", id="u", content="PRIVATE_CHAT 请识别截图的文字")],
           agent_info=NS(name="browser", native=True), provider=NS(model_ref="deepseek/deepseek-v4-flash"),
           workdir=str(tmp_path), session_id="s", _abort_event=asyncio.Event(), _engine=NS(_browser_vision_cache={}),
           _prompt_builder=NS(_provider_chat=chat), total_usage=Usage())
    return a, dict(view={"url": "https://example.org/", "page_revision": 2, "http_status": 200, "restricted": False,
                         "elements": [], "viewport": {}}, image=IMAGE, session="s", question="图中的文字"), calls, closed


@pytest.mark.parametrize("change", ["session", "message", "turn", "wrapper"])
def test_browser_reading_from_a_superseded_task_is_never_reused(context, change):
    a, args, calls, closed = context
    previous = a._prompt_builder._provider_chat

    async def chat(**kwargs):
        result = await previous(**kwargs)
        if change == "session":
            a.session_id = "other"
        elif change == "message":
            a.messages[0].content = "不要识别"
        elif change == "turn":
            a._engine._browser_vision_cache = {}
        return result

    a._prompt_builder._provider_chat = chat
    if change == "wrapper":
        a._browser_envelope = (a.messages[0].content, "读取标题")
    with pytest.raises(ValueError):
        asyncio.run(vision.read_screenshot(a, **args))
    assert not a._engine._browser_vision_cache
    assert len(calls) == len(closed) == (0 if change == "wrapper" else 1)


def test_cache_matches_actual_bytes_across_revisions_not_questions_or_sessions(context):
    a, args, calls, closed = context
    async def run():
        assert await vision.read_screenshot(a, **args) == ("Example", False)
        args["view"]["page_revision"] += 1
        assert await vision.read_screenshot(a, **args) == ("Example", True)
        args["question"] = "图中的其他文字"
        assert await vision.read_screenshot(a, **args) == ("Example", False)
        args["session"] = "new"
        assert await vision.read_screenshot(a, **args) == ("Example", False)
        args["image"] = IMAGE + b"2"
        assert await vision.read_screenshot(a, **args) == ("Example", False)
        assert calls == [IMAGE, IMAGE, IMAGE, IMAGE + b"2"]
        assert len(closed) == 4 and a.total_usage.total_tokens == 200
    asyncio.run(run())


def test_local_region_binds_view_and_does_not_send_adjacent_text(context):
    from PIL import Image
    a, args, calls, _ = context
    a.messages[0].content = "请只识别截图右半边的文字"
    args["view"]["document_id"] = "first"

    def frame(left, right="white"):
        bitmap = Image.new("RGB", (320, 96), left)
        bitmap.paste(right, (160, 0, 320, 96))
        out = BytesIO()
        bitmap.save(out, format="PNG")
        return out.getvalue()

    async def run():
        args["image"] = frame("red")
        assert await vision.read_screenshot(a, **args) == ("Example", False)
        assert args["view"]["visual_region"] == [.5, 0, 1, 1]
        with Image.open(BytesIO(calls[0])) as img:
            assert img.format == "PNG" and img.size == (480, 288)
            assert img.getextrema() == ((255, 255),) * 3
        args["image"] = frame("blue")
        assert await vision.read_screenshot(a, **args) == ("Example", True)
        assert len(calls) == 1
        args["view"]["viewport"]["y"] = 1
        assert await vision.read_screenshot(a, **args) == ("Example", False)
        args["view"]["document_id"] = "second"
        assert await vision.read_screenshot(a, **args) == ("Example", False)
        args["image"] = frame("blue", "black")
        assert await vision.read_screenshot(a, **args) == ("Example", False)
        for region in ((0, 0, 1, 1), (.51, .1, .52, .2), (.6, 0, 1.5, 1)):
            with pytest.raises(ValueError):
                await vision.read_screenshot(a, **args, region=region)
        assert len(calls) == 4
    asyncio.run(run())


@pytest.mark.parametrize("case", ["cancel", "negative", "negative_bie", "implicit", "invalid", "login", "no_kimi", "untrusted_agent", "unknown_page"])
def test_disallow_unbound_frames(context, monkeypatch, case):
    a, args, calls, _ = context
    if case == "cancel":
        a._abort_event.set()
    elif case == "negative":
        a.messages[0].content = "请勿截图"
    elif case == "negative_bie":
        a.messages[0].content = "先别截图"
    elif case == "implicit":
        a.messages[0].content = "打开网页"
    elif case == "invalid":
        args["image"] = b"bad"
    elif case == "login":
        args["view"]["restricted"] = True
    elif case == "no_kimi":
        monkeypatch.setattr(computer_vision, "reader_for", lambda *_: "other/other")
    elif case == "untrusted_agent":
        a.agent_info.native = False
    elif case == "unknown_page":
        args["view"]["http_status"] = None
    with pytest.raises(asyncio.CancelledError if case == "cancel" else ValueError):
        asyncio.run(vision.read_screenshot(a, **args))
    assert not calls
