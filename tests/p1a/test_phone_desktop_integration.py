"""Existing local conversation and original tracker → isolated desktop → HTTPS and WSS.

Only the test interface and page fixture are substituted. No real user data, OS trust store,
LAN, second chat runtime, remote provider, accepted job, or separate Web account are involved.
"""
import asyncio
import json
import socket
import ssl

import httpx
import pytest
from fastapi import FastAPI
from websockets.asyncio.client import connect

from tcode_agent.runtime.shared_tracker import SharedTracker
from tcode_agent.server import _shared, workdirs
from tcode_agent.server.auth import desktop_local_user
from tcode_agent.server.desktop_api import desktop_router
from tcode_agent.server.desktop_launcher import DesktopGate
from tcode_agent.server.mobile import listener
from tcode_agent.server.mobile.controller import PhoneAccess
from tcode_agent.server.mobile.gateway import COOKIE, PROTOCOL
from tcode_agent.server.self_host import SiteTLS
from tcode_agent.server.state import ServerState
from tcode_agent.session.manager import SessionManager


def test_computer_mobile_reconnect_ownership_and_stop(home, desktop, monkeypatch):
    with desktop() as (root, owner, control):
        monkeypatch.setattr(ServerState, "_workdir", str(root))
        for key, initial in (("_loaded", False), ("_sessions", {}), ("_lock", None)):
            monkeypatch.setattr(SessionManager, key, initial)
        (home / ".tcode").mkdir(exist_ok=True)
        pair = SiteTLS(home, "127.0.0.1")
        assets = home / "public"
        (assets / "assets").mkdir(parents=True)
        (assets / "assets/test.js").write_text("// mobile static")
        (assets / "favicon.ico").write_bytes(b"mobile icon")
        (assets / "assets/brand-12345678.svg").write_text("<svg/>")
        (assets / "assets/other.svg").write_text("<svg/>")
        (assets / "phone.html").write_text(
            '<link rel="icon" href="/favicon.ico"><link rel="icon" href="/assets/brand-12345678.svg">'
            '<img src="/assets/other.svg"><script src="/assets/test.js"></script>'
        )
        monkeypatch.setattr(_shared, "frontend_dist", assets)

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            addr, port = sock.getsockname()
        origin = f"https://{addr}:{port}"

        def loopback_only(address, hostname, number):
            assert (address, hostname, number) == (addr, "", port)
            return addr, origin

        monkeypatch.setattr(listener, "lan_address", loopback_only)
        trusted = ssl.create_default_context(cafile=str(pair.ca))
        user = desktop_local_user()
        mobile = PhoneAccess(control, user)
        gate = DesktopGate(FastAPI(), token="fixture", port=18901, local_user=user)
        gate.app.include_router(desktop_router("fixture", mobile=mobile))
        native = {"Cookie": "tcode_desktop_gate=fixture", "X-TCode-Desktop-Native": "fixture",
                  "X-TCode-Dialog-User-Id": user.user_id, "X-TCode-Dialog-Tenant-Id": user.tenant_id}
        account = dict(user_id=owner.user_id, tenant_id=owner.tenant_id)
        workdir = str(workdirs.resolve_user_workdir_path(str(root), "demo", **account))
        scope = dict(**account, workspace_id="demo")
        startup = dict(address=addr, port=port, chain=str(pair.cert), key=str(pair.key))

        async def exercise():
            s = await SessionManager.create("existing", title="每周数字核对", workdir=workdir, **scope)
            s.add_message("user", "前两天合并统计")
            await SessionManager.update(s.id, messages=list(s.messages), **scope)
            await SessionManager.create("excluded", title="其他会话", workdir=workdir, **scope)
            workspace = dict(**scope, workspace_generation=1, session_id=s.id)
            SharedTracker.upsert_issue(dict(id="J-21", identifier="J-21", title="DO-NOT-EXPOSE",
                description="DO-NOT-EXPOSE", state="In Progress", status="running", session_id=s.id,
                execution_channel="bridge", workspace=workspace, submit_input={"workspace": workspace}), workdir)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gate), base_url=gate.origin,
                                         headers=native, trust_env=False) as desktop_client:
                async def act(action, expected=200, **data):
                    result = await desktop_client.post("/api/desktop/mobile", json={"action": action, "unlocked": True, **data})
                    assert result.status_code == expected, (action, result.text)
                    return result.json()

                choices = await act("choices")
                assert not choices["enabled"] and not (control.directory / "phone-lan.json").exists()
                entry = next(x for x in choices["choices"] if x["session"] == s.id)
                scope_wire = {key: entry[key] for key in ("workspace", "generation", "session", "created")}
                blocked = root / "private.key"
                blocked.write_bytes(b"just-a-test")
                await act("start", expected=400, selection=scope_wire, **{**startup, "key":str(blocked)})
                assert mobile.gateway is None and not (control.directory / "phone-lan.json").exists()
                await act("start", expected=410, selection={**scope_wire, "generation": 22}, **startup)
                assert mobile.gateway is None
                status = await act("start", selection=scope_wire, **startup)
                assert status["origin"] == origin
                invitation = status["invitation"].split("#invite=")[1]
                headers = {"Origin":origin, "X-TCode-Mobile": "1"}
                async with httpx.AsyncClient(base_url=origin, headers=headers, verify=trusted, trust_env=False) as phone:
                    async def request(action, expected=200, **data):
                        response = await phone.post("/mobile/" + action, json=data)
                        assert response.status_code == expected, (action, response.text)
                        return response.json()

                    assert (await phone.get("/assets/test.js")).text == "// mobile static"
                    assert (await phone.get("/favicon.ico")).content == b"mobile icon"
                    assert (await phone.get("/assets/brand-12345678.svg")).headers["content-type"] == "image/svg+xml"
                    assert (await phone.get("/assets/other.svg")).status_code == 404
                    assert (await phone.get("/desktop")).status_code == 404
                    claim = await request("pair", invite=invitation, name="iPhone")
                    await request("view", expected=401)
                    pending = (await act("status"))["pending"]
                    assert pending["code"] == claim["code"] and pending["session"] == "existing"
                    await act("decide", expected=409, id=status["pending"]["id"], approve=True)
                    await act("decide", id=pending["id"], approve=True)
                    assert (await request("poll", request=claim["request"]))["approved"]
                    await request("activate")
                    view = await request("view")
                    assert view["messages"][0]["text"] == "前两天合并统计"
                    assert "其他会话" not in str(view) and "DO-NOT-EXPOSE" not in str(view)
                    assert [j["identifier"] for j in view["tasks"]] == ["J-21"]
                    await request("view", expected=404, session="excluded")
                    assert (await act("status"))["devices"][0]["id"] == view["device"]
                    original_revision = s.current_revision
                    cookie = phone.cookies[COOKIE]

                    async def stream():
                        token = (await request("ticket"))["ticket"]
                        return await connect(origin.replace("https:", "wss:") + "/mobile/events",
                                             origin=origin, ssl=trusted, proxy=None,
                                             additional_headers={"Cookie": COOKIE + "=" + cookie},
                                             subprotocols=[PROTOCOL, token])

                    ws = await stream()
                    initial = json.loads(await asyncio.wait_for(ws.recv(), 3))["view"]
                    assert initial == view
                    await act("power", unlocked=False, suspended=False)
                    assert (await request("view"))["device"] == view["device"]
                    assert s.current_revision == original_revision
                    await act("power", unlocked=False, suspended=True)
                    await asyncio.wait_for(ws.wait_closed(), 3)
                    assert ws.close_code == 1012
                    assert ws.close_reason == "host-suspended"
                    await request("view", expected=503)
                    await act("power", unlocked=True, suspended=False)
                    s.add_message("assistant", "合计 27")
                    await SessionManager.update(s.id, messages=list(s.messages), **scope)
                    assert (await request("view"))["messages"][-1]["text"] == "合计 27"
                    # A clean desktop exit preserves only the original scope. Reopen requires explicit consent.
                    await mobile.shutdown()
                    saved = await act("status")
                    assert saved["enabled"] is False and saved["devices"][0]["session"] == s.id
                    await act("start", expected=409, **startup)
                    await act("start", restore=[view["device"]], **startup)
                    assert (await request("view"))["device"] == view["device"]
                    ws = await stream()
                    assert json.loads(await asyncio.wait_for(ws.recv(), 3))["view"]["session"] == s.id
                    await act("remove", id=view["device"])
                    await asyncio.wait_for(ws.wait_closed(), 3)
                    assert ws.close_code == 4401
                    await request("view", expected=401)
                    assert not (await act("stop"))["enabled"]
                    assert not (await act("status"))["devices"]
                    assert [m.content for m in s.messages] == ["前两天合并统计", "合计 27"]

        async def run():
            try:
                await exercise()
            finally:
                await mobile.shutdown(retain=False)
            with pytest.raises(OSError):
                await asyncio.open_connection(addr, port)

        asyncio.run(run())
