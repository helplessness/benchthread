"""Drive only the broker-owned AppKit fixture. No provider calls or image export."""
import asyncio
import json
import os
import statistics
import sys
from types import SimpleNamespace

from tcode_agent.runtime.computer import (
    configure_computer_broker,
    finalize_computer_task,
)
from tcode_agent.tools.base import ToolContext
from tcode_agent.tools.builtin.computer import (
    ComputerDiscoverTool,
    ComputerElementActionTool,
)


async def main():
    startup = json.loads(sys.stdin.readline())
    bundle = startup.pop("fixture_bundle")
    configure_computer_broker(startup)
    os.environ.update(TCODE_DESKTOP_MANAGED="1", TCODE_COMPUTER_USE_ENABLED="1", TCODE_COMPUTER_AUTO_OBSERVE="1")
    ctx = ToolContext(session_id="fixture", message_id="m", call_id="first", agent="build", abort=None, extra={
        "provider": SimpleNamespace(provider_id="fixture", model="offline"),
        "computer_task_intent": {"task_id": "fixture", "user_message_id": "m", "turn_id": "turn-m",
                                 "text": "测试专用窗口，按顺序后台点击 Action 0 到 Action 4。"}})
    times = []
    try:
        result = await ComputerDiscoverTool().execute({"query": bundle, "observe_if_unique": True}, ctx)
        print("[Computer timing] " + json.dumps(result.metadata["computer_timing"]), flush=True)
        for index in range(6):
            assert not result.error, result.error
            assert not result.metadata.get("computer_feedback_error"), result.metadata.get("computer_feedback_error")
            data = json.loads(result.output)
            matches = [e for e in data.get("elements", []) if e.get("role") == "AXButton"
                       and f"Action {index}" in [e.get("label"), e.get("title"), e.get("description")]]
            assert len(matches) == 1, (index, data.get("operation"), len(data.get("elements", [])))
            if index:
                timing = result.metadata["computer_timing"]
                times.append(timing["total_ms"])
                print("[Computer timing] " + json.dumps(timing), flush=True)
            elif not result.error:
                print("AX coverage", {key: data.get(key) for key in (
                    "progress_evidence", "truncated", "elements_complete", "degraded_reason", "frame_freshness"
                )}, "button enabled", matches[0].get("enabled"), flush=True)
            if index == 5:
                break
            ctx.call_id = f"test-{index}"
            result = await ComputerElementActionTool().execute({
                "operation": "click_element", "target_ref": data["target_ref"],
                "observation_ref": data["observation_ref"], "element_id": matches[0]["element_token"],
            }, ctx)
        print(f"PASS native background click + automatic feedback median={statistics.median(times)}ms n={len(times)}")
    finally:
        assert await finalize_computer_task("fixture", "turn-m")


asyncio.run(main())
