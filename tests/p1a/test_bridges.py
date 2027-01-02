"""F05. Real Unix sockets, production clients, counting native substitutes."""
import asyncio
import json
import os
import socket
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tcode_agent.runtime import local_ipc
from tcode_agent.runtime.platform_capabilities.models import CapabilityGrant, PlatformCapabilitySnapshot
from tcode_agent.runtime.tool_bridge.session import PlatformBridgeRuntime
from tcode_agent.runtime.tool_bridge.transports.stdio_mcp import action_proof, forward_bridge_request

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Unix socket contract")


def paths(home, monkeypatch, long):
    name = home / ("长临时路径" * 12 if long else "tmp")
    name.mkdir(mode=0o700, exist_ok=True)
    monkeypatch.setattr(tempfile, "tempdir", str(name))
    monkeypatch.setenv("TMPDIR", str(name))
    return name


def check(path):
    path = Path(path)
    assert len(os.fsencode(path)) < 104 and path.name in {"broker.sock", "bridge.sock"}
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    return local_ipc.socket_identity(path)


async def send(path, packet):
    reader, writer = await local_ipc.connect_local(str(path))
    try:
        nonce = (await reader.readline()).strip().decode()
        writer.write(json.dumps(packet(nonce)).encode() + b"\n")
        await writer.drain()
        return json.loads(await reader.readline())
    finally:
        writer.close()


@pytest.mark.parametrize("long", [False, True])
def test_platform_bridge_isolation_and_restart(home, monkeypatch, long):
    async def scenario():
        first, second = PlatformBridgeRuntime(), PlatformBridgeRuntime()
        at = PlatformCapabilitySnapshot.timestamp
        snapshot = PlatformCapabilitySnapshot(snapshotId="snap", tenantId="tenant", userId="user",
            workspaceId="same", sessionId="same", runId="same", runtimeId="external-test", modelId="model",
            capabilities=[CapabilityGrant(capabilityId="job.submit", operations=["submit"])],
            issuedAt=at(time.time()), expiresAt=at(time.time() + 60), maxCalls=5)
        call = {"action": "call", "name": "job_submit", "arguments": {"safe": True}}
        first.tools.call = AsyncMock(return_value={"ok": True})
        second.tools.call = AsyncMock(return_value={"ok": True})
        context = SimpleNamespace(workdir=str(home))
        token, name = await first.issue(snapshot, context)
        path = Path(name)
        other, foreign = await second.issue(snapshot, context)
        initial, distinct = check(path), check(foreign)
        assert initial != distinct
        try:
            request_id = "e" * 32
            replay = {}
            def signed(nonce):
                replay.update({"key": first.tokens.token_id(token), "request": call, "request_id": request_id,
                               "proof": action_proof(token, nonce, request_id, call)})
                return replay

            assert (await send(path, signed))["ok"]
            assert not (await send(path, lambda _: replay))["ok"]
            assert not (await send(path, signed))["ok"]
            assert not (await forward_bridge_request(name, other, call))["ok"]
            assert not (await forward_bridge_request(foreign, token, call))["ok"]
            assert not (await forward_bridge_request(name, token, {**call, "name": "tcode_look_at"}))["ok"]
            assert (await forward_bridge_request(name, token, {"action": "list"}))["remaining_calls"] == 4
            first.revoke(token, "test")
            assert not (await forward_bridge_request(name, token, call))["ok"]
            reader, writer = await local_ipc.connect_local(name)
            assert await reader.readline()
            path.chmod(0o640)
            with pytest.raises(PermissionError):
                await local_ipc.connect_local(name)
            path.chmod(0o600)
            path.rename(path.with_suffix(".kept"))
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as replacement:
                replacement.bind(name)
                path.chmod(0o600)
                replaced = check(path)
                with pytest.raises(PermissionError):
                    await first.ensure_started()
                first.close()
                assert not await reader.readline()
                writer.close()
                assert check(path) == replaced and check(foreign) == distinct
                _, reopened = await first.issue(snapshot, context)
                assert reopened != name and not (await forward_bridge_request(reopened, token, call))["ok"]
                assert (await forward_bridge_request(foreign, other, {"action": "list"}))["ok"]
            path.unlink()
            path.with_suffix(".kept").unlink()
            path.parent.rmdir()
            assert first.tools.call.await_count == 1 and second.tools.call.await_count == 0
            print("platform", "long" if long else "short", "bytes", len(os.fsencode(name)),
                  "0700/0600, authorized=1, replay/foreign/wrong action/revoked/replaced/old=0")
        finally:
            first.close()
            second.close()

    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        paths(home if long else Path(tmp).resolve(), monkeypatch, long)
        asyncio.run(asyncio.wait_for(scenario(), timeout=12))
