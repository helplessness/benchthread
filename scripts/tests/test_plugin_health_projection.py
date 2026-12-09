import asyncio
import io
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tcode_agent.plugin_sdk.contracts import PluginHealth, PluginHealthStatus
from tcode_agent.plugin_sdk import worker
from tcode_agent.plugin_sdk.protocol import decode_message, request_message
from tcode_agent.plugin_sdk.worker import _health
from tcode_agent.plugins.lifecycle import normalize_plugin_health


def test_health_projection_reads_only_visible_samples_and_redacts_credentials():
    class Samples(tuple):
        def __iter__(self):
            for index, sample in enumerate(super().__iter__()):
                if index >= 32:
                    pytest.fail("health projection consumed a hidden sample")
                yield sample

    sample = {"latency_ms": 10, "Authorization": "fixture"}
    health = normalize_plugin_health({
        "status": "healthy",
        "summary": "fixture health",
        "details": {"samples": Samples([sample] * 64), "api_token": "fixture"},
    })
    assert health.to_dict()["status"] == "healthy"
    assert health.details == {
        "samples": [{"latency_ms": 10, "Authorization": "<redacted>"}] * 32,
        "api_token": "<redacted>",
    }


def test_isolated_health_limits_samples_before_serializing_to_host():
    class Samples(tuple):
        def __iter__(self):
            for index, value in enumerate(super().__iter__()):
                if index >= 128:
                    pytest.fail("worker consumed a sample outside the output budget")
                yield value

    class Details(dict):
        def items(self):
            for index, entry in enumerate(super().items()):
                if index >= 128:
                    pytest.fail("worker consumed a field outside the output budget")
                yield entry

    details = Details(samples=Samples(range(256)))
    details.update({f"detail_{i}": i for i in range(200)})
    state = SimpleNamespace(instance=SimpleNamespace(
        health=lambda: PluginHealth(PluginHealthStatus.HEALTHY, "fixture", details),
    ))
    payload = asyncio.run(_health(state))
    assert len(payload["details"]) == 128
    assert payload["details"]["samples"] == list(range(128))
    assert normalize_plugin_health(payload).details["samples"] == list(range(32))


def test_worker_encodes_each_success_once_and_reports_oversized_response(monkeypatch):
    encode = Mock(wraps=worker.encode_message)
    monkeypatch.setattr(worker, "encode_message", encode)
    output = io.BytesIO()

    async def run():
        health = PluginHealth(PluginHealthStatus.HEALTHY, "fixture")
        state = worker._WorkerState(
            bridge=worker._RpcBridge(), instance=SimpleNamespace(health=lambda: health),
        )
        state.bridge._output = output
        stop = asyncio.Event()
        await worker._handle_host_request(state, request_message("first", "health"), stop)
        assert encode.call_count == 1
        health = PluginHealth(PluginHealthStatus.HEALTHY, "fixture", {"rows": ["界" * 40_000] * 5})
        await worker._handle_host_request(state, request_message("large", "health"), stop)
        assert encode.call_count == 3
        health = PluginHealth(PluginHealthStatus.HEALTHY, "fixture")
        await worker._handle_host_request(state, request_message("last", "health"), stop)
        assert encode.call_count == 4

    asyncio.run(run())
    first, rejected, last = map(decode_message, output.getvalue().splitlines())
    assert first["id"] == "first" and first["ok"]
    assert rejected["id"] == "large" and not rejected["ok"]
    assert rejected["error"]["code"] == "worker.pluginworkerprotocolerror"
    assert last["id"] == "last" and last["ok"]
