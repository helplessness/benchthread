"""Real image files and the chat tool pipeline, with a local provider substitute."""
import asyncio
import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tcode_agent.providers.base import ChatResponse
from tcode_agent.tools.base import ToolContext
from tcode_agent.tools.builtin import look_at


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def sample(station, monkeypatch):
    station.mkdir()
    monkeypatch.setenv("TCODE_WORKSPACE_IO_GUARD", "1")
    # Distinct images with identical dimensions for order and replacement checks.
    red = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC"
    blue = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGNgYPgPAAEDAQAIicLsAAAAAElFTkSuQmCC"
    for name, color in [("a", red), ("b", blue)]:
        (station / f"{name}.png").write_bytes(base64.b64decode(color))
    provider = SimpleNamespace(
        chat=AsyncMock(return_value=ChatResponse(content="图1红，图2蓝", finish_reason="stop",
                                                reported_model="reader", usage={"total_tokens": 31})),
        close=AsyncMock(), _model="reader",
    )
    config = {"model": "main/text", "vision_model": "vision/reader", "provider": {
        "main": {"models": {"text": {"supports_images": False}}},
        "vision": {"models": {"reader": {"supports_images": True}}},
    }}
    monkeypatch.setattr(look_at.ConfigManager, "load", lambda *_: config)
    monkeypatch.setattr(look_at.ConfigManager, "get_config_copy", lambda: config)
    monkeypatch.setattr(look_at, "create_provider", lambda **_: provider)
    cache = {}
    context = ToolContext(session_id="s", message_id="m", agent="build", abort=asyncio.Event(),
                          extra={"workdir": str(station), "__image_observations__": cache})
    return SimpleNamespace(config=config, provider=provider, context=context, cache=cache,
                           root=station, tool=look_at.LookAtTool())


PAIR = {"paths": ["/workspace/a.png", "/workspace/b.png"], "question": "两个颜色？"}


@pytest.mark.anyio
async def test_permission_change_and_cancellation_block_cached_observations(sample):
    await sample.tool.execute(PAIR, sample.context)
    check = AsyncMock(return_value=False)
    sample.context.extra["__permission_ask__"] = check
    blocked = await sample.tool.execute(PAIR, sample.context)
    check.assert_awaited_once_with("read", PAIR["paths"])
    assert blocked.metadata["vision_status"] == "unavailable"
    assert "图1红" not in blocked.output
    check.return_value = True
    sample.context.abort.set()
    with pytest.raises(asyncio.CancelledError):
        await sample.tool.execute(PAIR, sample.context)
    sample.provider.chat.assert_awaited_once()
