"""F05. Real Unix sockets, production clients, counting native substitutes."""
import asyncio
import hmac
import json
import os
import shutil
import socket
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tcode_agent.browser.desktop import _send_request
from tcode_agent.runtime import local_ipc
from tcode_agent.runtime.computer import ComputerBrokerClient, ComputerBrokerConfig, ComputerBrokerError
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


# JSON on an inherited pipe only. No secrets in argv or the environment.
_NODE = r"""
const {ComputerBroker}=require('./desktop/computer.cjs');
const {DesktopBrowser}=require('./desktop/browser.cjs');
const readline = require('node:readline');
(async () => {
  const calls={computer:0, browser:0};
  const broker=new ComputerBroker({runtimeRoot:process.env.HOME, deferStorage:true, driver:{
    call:async tool=>{
      if (tool==='list_apps') { calls.computer++; return {apps:[]}; }
      if (tool!=='check_permissions') throw Error('unexpected call');
      return {accessibility:true,screen_recording:true,source:{attribution:'host',embedded:true,host_bundle_id:'com.tcode.desktop'},
              _driver_identity:{embedded:true,pid:77,generation:'fixture',host_bundle_id:'com.tcode.desktop',permission_mode:'standard',binary_path:''}};
    }
  }});
  const browser=new DesktopBrowser({background:true});
  browser.execute=async()=>{calls.browser++;return {ok:true}};
  await Promise.all([broker.start(),browser.start()]);
  await broker.refreshPermissions();
  console.log(JSON.stringify([broker.startupPayload(),browser.startupPayload()]));
  for await(const line of readline.createInterface({input:process.stdin})) {
    if(line==='rotate') {broker.rotateSession(); console.log('rotated');continue;}
    break;
  }
  await Promise.all([broker.stop(),browser.stop()]);
  console.log(JSON.stringify(calls));
})().catch(e=>{console.error(e.message);process.exit(1);});
"""


@pytest.mark.parametrize("long", [False, True])
def test_node_bridges_with_python_clients(home, monkeypatch, long):
    if not shutil.which("node"):
        pytest.skip("requires Node for the desktop side")

    async def scenario(root):
        process = await asyncio.create_subprocess_exec(
            "node", "-e", _NODE, stdin=-1, stdout=-1, cwd=Path(__file__).resolve().parents[2],
            env={"PATH": os.environ["PATH"], "HOME": str(root), "TMPDIR": os.environ["TMPDIR"]})
        try:
            cu, browser = json.loads(await process.stdout.readline())
            ca, ba = Path(cu["socket_path"]), Path(browser["socket_path"])
            check(ca)
            check(ba)
            assert ca != ba
            config = ComputerBrokerConfig(str(ca), cu["secret"])
            client = ComputerBrokerClient(config)
            args = {"task_id": "synthetic"}
            reply = await client.request("list_apps", args)
            assert reply["status"] == "completed_known", reply.get("error_code")
            for wrong in [browser["secret"], "a" * 64]:
                with pytest.raises(ComputerBrokerError):
                    await ComputerBrokerClient(ComputerBrokerConfig(str(ca), wrong)).request("list_apps", args)

            async def browser_call(key):
                reader, writer = await local_ipc.connect_local(str(ba))
                try:
                    await _send_request(reader, writer, {"args": {"action": "open"}}, key)
                    return json.loads(await reader.readline())
                finally:
                    writer.close()

            assert (await browser_call(browser["secret"]))["ok"]
            assert (await browser_call(cu["secret"]))["error"] == "unauthorized"
            for path in (ba, ca):
                path.chmod(0o666)
                with pytest.raises(PermissionError):
                    await local_ipc.connect_local(str(path))
                path.chmod(0o600)
            # An independent child gets only the address. A guessed credential
            # cannot reach the driver, even under the same uid.
            child = await asyncio.create_subprocess_exec(sys.executable, "-B", "-c", """
import socket,sys,json
with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as s:
    s.settimeout(3)
    s.connect(sys.argv[1])
    assert json.loads(s.recv(2048))["type"]=="challenge"
    s.sendall(b'{"type":"authenticate","protocol":1,"digest":"wrong"}\\n')
    assert not s.recv(2048)
""", str(ca), env={"HOME": str(home)})
            assert await child.wait() == 0
            reader, writer = await local_ipc.connect_local(str(ca))
            nonce = json.loads(await reader.readline())["nonce"]
            digest = hmac.digest(bytes.fromhex(cu["secret"]), ("1:" + nonce).encode(), "sha256").hex()
            process.stdin.write(b"rotate\n")
            assert await process.stdout.readline() == b"rotated\n"
            writer.write(json.dumps({"type": "authenticate", "protocol": 1, "digest": digest}).encode() + b"\n")
            assert not await reader.readline()
            writer.close()
            with pytest.raises(ComputerBrokerError):
                await client.request("list_apps", args)
            saved = ba.with_suffix(".saved")
            ba.rename(saved)
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as foreign:
                foreign.bind(str(ba))
                ba.chmod(0o600)
                obj = check(ba)
                process.stdin.write(b"stop\n")
                process.stdin.close()
                counts = json.loads(await process.stdout.readline())
                assert await process.wait() == 0 and counts == {"computer": 1, "browser": 1}
                assert check(ba) == obj and not ca.exists()
            ba.unlink()
            saved.unlink()
            ba.parent.rmdir()
            print("Node+Python", "long" if long else "short", len(os.fsencode(ca)), len(os.fsencode(ba)),
                  "0700/0600, allowed", counts, "extra native calls=0, replaced inode preserved")
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()

    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        root = paths(home if long else Path(tmp).resolve(), monkeypatch, long)
        asyncio.run(asyncio.wait_for(scenario(root), timeout=20))
