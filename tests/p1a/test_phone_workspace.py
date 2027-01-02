"""Phone grants with the real desktop lifecycle. Only transport and model output are controlled."""
import asyncio
import json
from pathlib import Path

from test_phone_actions import fixture, until
from tcode_agent.server.mobile.gateway import COOKIE
from tcode_agent.providers.base import ChatResponse
from tcode_agent.server.mobile.access import Options
from tcode_agent.server.mobile.workspace import selected


def grant(f, *, access="agent", **kwargs):
    options = Options(**kwargs)
    auth = f.auth
    claim = auth.request(auth.offer(selected(f.s), access, options), "Android")
    auth.decide(auth.invite.handle, True, access, options)
    cookie = auth.poll(claim["request"])
    return cookie, auth.activate(cookie)


def test_real_agent_through_computer_broker(desktop, monkeypatch, tmp_path):
    """Synthetic tool call, normal Agent and signed broker, no physical window or pointer."""
    import shutil
    import pytest
    from tcode_agent.runtime import computer

    if not shutil.which("node"):
        pytest.skip("desktop broker needs Node")

    async def run():
        async with fixture(desktop, monkeypatch, agent_name="build") as f:
            path = Path(__file__).parent / "fixtures" / "phone-window.cjs"
            proc = await asyncio.create_subprocess_exec("node", str(path), str(tmp_path),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
            try:
                config = json.loads(await asyncio.wait_for(proc.stdout.readline(), 6))
                monkeypatch.setattr(computer, "_client", None)
                computer.configure_computer_broker(config)
                monkeypatch.setenv("TCODE_COMPUTER_USE_ENABLED", "1")
                cookie, device = grant(f, computer=True, screen=True)
                auth = dict(as_device=device, as_cookie=cookie)

                async def chat(messages, tools=None, **kwargs):
                    f.mock.calls.append([tool.name for tool in tools or ()])
                    if len(f.mock.calls) == 1:
                        return ChatResponse("", tool_calls=[{
                            "id":"discover-only", "type":"function", "function":{
                                "name":"computer_discover",
                                "arguments":{"query":"Test window", "observe_if_unique":True}
                            }
                        }], finish_reason="tool_calls")
                    await asyncio.wait_for(f.mock.answers.get(), 8)
                    return ChatResponse("已查看获准窗口。", finish_reason="stop")

                monkeypatch.setattr(f.mock, "chat", chat)
                view = await f.post("view", as_cookie=cookie)
                await f.send("send", revision=str(view["revision"]),
                             message="请用电脑操作查看 Test window 这个窗口。", **auth)
                await until(lambda: f.mock.calls)
                assert "computer_discover" in f.mock.calls[0], f.mock.calls[0]
                assert (await f.post("computer", as_cookie=cookie))["state"] == "ready"
                active = {}
                for _ in range(60):
                    # Match the WebSocket reader on an advancing model trace.
                    snapshot = await f.client.post("/mobile/view", json={}, headers={"Cookie":COOKIE+"="+cookie})
                    if snapshot.status_code == 409 and snapshot.json().get("detail") == "会话已更新":
                        await asyncio.sleep(.05)
                        continue
                    assert snapshot.status_code == 200, snapshot.text
                    active = snapshot.json()
                    if active.get("waitingWindow") or len(f.mock.calls) > 1 or not active["active"]:
                        break
                    await asyncio.sleep(.05)
                assert active.get("waitingWindow"), (active, [m.content[-160:] for m in f.s.messages])
                item = {"reply": active["reply"]}
                await f.post("frame", 409, **item, as_cookie=cookie)
                proc.stdin.write(b"grant\n")
                await proc.stdin.drain()
                await until(lambda: len(f.mock.calls) == 2 or not f.gateway.turns)
                live = await f.post("view", as_cookie=cookie)
                assert live.get("hasFrame") and not live["waitingWindow"], live
                response = await f.client.post("/mobile/frame", json=item, headers={"Cookie":COOKIE+"="+cookie})
                assert response.status_code == 200 and response.content.startswith(b"\x89PNG")
                proc.stdin.write(b"revoke\n")
                await proc.stdin.drain()
                await asyncio.sleep(.04)
                await f.post("frame", 409, **item, as_cookie=cookie)
                f.mock.answers.put_nowait("ok")
                await f.idle()
                await f.post("frame", 409, **item, as_cookie=cookie)
                proc.stdin.write(b"finish\n")
                await proc.stdin.drain()
                proc.stdin.close()
                assert await asyncio.wait_for(proc.wait(), 5) == 0
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
    asyncio.run(run())
