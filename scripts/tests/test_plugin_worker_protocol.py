import asyncio
import json
from types import SimpleNamespace

import pytest

from tcode_agent.plugin_sdk import worker
from tcode_agent.plugins.isolation import IsolatedPluginWorker
from tcode_agent.plugin_sdk.protocol import (
    MAX_PROTOCOL_LINE_BYTES,
    PluginWorkerProtocolError,
    decode_message,
    encode_message,
    request_message,
    response_message,
)


def test_tool_visibility_legacy_and_malformed_worker_descriptors():
    remote = SimpleNamespace(_tools=[{"name": "example"}])
    assert IsolatedPluginWorker.tool_definitions(remote)[0].agents == ()
    for invalid in ("build", "", None, ["*"], ["ok", 1], {}, ["build"] * 65):
        remote._tools[0]["agents"] = invalid
        with pytest.raises(ValueError, match="tool agents"):
            IsolatedPluginWorker.tool_definitions(remote)


def test_worker_wire_encoding_matches_json_and_respects_total_bytes(monkeypatch):
    source = request_message("fixture", "echo", {"text": '界😀\r\n\t"\\' * 900, "items": [True, 1.25, None]})
    expected = json.dumps(source, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
    assert encode_message(source) == expected
    assert decode_message(expected) == source
    assert decode_message("\ufeff" + expected.decode()) == source

    message = request_message("fixture", "echo", {"text": ""})
    room = MAX_PROTOCOL_LINE_BYTES - len(encode_message(message))
    message["params"]["text"] = "界" * (room // 3) + "a" * (room % 3)
    assert len(encode_message(message)) == MAX_PROTOCOL_LINE_BYTES

    original = json.JSONEncoder.encode
    def check_chunk(encoder, value):
        if isinstance(value, str):
            assert len(value) <= 4096
        return original(encoder, value)

    monkeypatch.setattr(json.JSONEncoder, "encode", check_chunk)
    message["params"]["text"] += "a"
    with pytest.raises(PluginWorkerProtocolError, match="exceeds protocol limit"):
        encode_message(message)
    with pytest.raises(PluginWorkerProtocolError, match="exceeds protocol limit"):
        decode_message(json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n")


def test_artifact_worker_request_keeps_values_and_rejects_oversize_or_implicit_conversion():
    class Bridge(worker._RpcBridge):
        def __init__(self):
            super().__init__()
            self.sent = []

        async def write(self, message):
            self.sent.append(decode_message(encode_message(message)))
            self.resolve(response_message(message["id"], result={"accepted": True}))

    async def run():
        bridge = Bridge()
        params = {"capability": "artifacts.publish_json", "arguments": {"document": {"text": ""}}}
        room = 192 * 1024 - len(json.dumps(params, ensure_ascii=False).encode())
        params["arguments"]["document"]["text"] = "界" * (room // 3) + "a" * (room % 3)
        token = worker._CURRENT_HOST_REQUEST_ID.set("fixture-parent")
        try:
            assert await bridge.request("capability.invoke", params, timeout=1) == {"accepted": True}
            assert bridge.sent[0]["params"] == params
            assert bridge.sent[0]["parent_id"] == "fixture-parent"

            params["arguments"]["document"]["text"] += "a"
            with pytest.raises(ValueError, match="exceeds 192 KiB"):
                await bridge.request("capability.invoke", params, timeout=1)

            for invalid in ({"items": ("value",)}, {10: "non-string key"}):
                params["arguments"]["document"] = invalid
                with pytest.raises(TypeError, match="JSON-native"):
                    await bridge.request("capability.invoke", params, timeout=1)
            assert len(bridge.sent) == 1
            assert not bridge._pending
        finally:
            worker._CURRENT_HOST_REQUEST_ID.reset(token)

    asyncio.run(run())
