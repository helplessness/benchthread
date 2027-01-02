"""P10 / P12 first read path — no system profile, external port, provider or real desktop login."""
from __future__ import annotations

import asyncio
import json

import pytest
from fastapi import HTTPException, WebSocket

from tcode_agent.server.mobile.access import BIND_SECONDS, INVITE_SECONDS, Bindings, Selection
from tcode_agent.server.mobile.controller import PhoneAccess
from tcode_agent.server.mobile.gateway import Gateway

ORIGIN = "https://phone.lan:8443"
OWNER = dict(channel="lan", origin=ORIGIN, user="alice", instance="install", cycle=0)
CONVERSATION = Selection("demo", 1, "chat-a", 1.0)


class Reader:
    def available(self):
        return True

    async def resolve(self, selection):
        assert selection == CONVERSATION

    async def snapshot(self, selection, **kwargs):
        await self.resolve(selection)
        return {"session": selection.session, "messages": [{"id": "m1", "text": "仅该设备可读"}]}


def pair(auth):
    token = auth.offer(CONVERSATION)
    waiting = auth.request(token, "iPhone")
    auth.decide(auth.info()["pending"]["id"], True)
    cookie = auth.poll(waiting["request"])
    return cookie, auth.activate(cookie)


@pytest.fixture
def bindings(home):
    path = home / "phones"
    path.mkdir(mode=0o700)
    return Bindings(path, OWNER)


def test_pairing_expiry_reject_loss_and_lock(bindings):
    auth = bindings
    now = [1000]
    auth.clock = lambda: now[0]
    token = auth.offer(CONVERSATION)
    now[0] += INVITE_SECONDS
    with pytest.raises(HTTPException):
        auth.request(token, "phone")
    token = auth.offer(CONVERSATION)
    first = auth.request(token, "iPad")
    assert auth.poll(first["request"]) is None
    with pytest.raises(HTTPException):
        auth.request(token, "Android")
    with pytest.raises(HTTPException):
        auth.decide("previous", True)
    auth.decide(auth.invite.handle, False)
    with pytest.raises(HTTPException):
        auth.poll(first["request"])
    proof = auth.request(auth.offer(CONVERSATION), "Android")["request"]
    auth.decide(auth.invite.handle, True)
    issued = auth.poll(proof)
    assert not auth.info()["devices"]
    with pytest.raises(HTTPException):
        auth.poll(proof)
    assert auth.poll(proof, issued) == issued
    auth.lock(True)
    with pytest.raises(HTTPException):
        auth.activate(issued)
    auth.lock(False)
    cookie, device = pair(auth)
    auth.lock(True)
    assert auth.identify(cookie) == device
    with pytest.raises(HTTPException):
        auth.offer(CONVERSATION)
    now[0] += BIND_SECONDS
    with pytest.raises(HTTPException):
        auth.identify(cookie)


def test_revoked_during_read_and_suspension(bindings):
    cookie, device = pair(bindings)
    gateway = Gateway(bindings, Reader(), {})
    access = PhoneAccess(None, None)
    access.gateway = gateway

    async def run():
        await access._power(dict(suspended=True, unlocked=False))
        with pytest.raises(HTTPException):
            await gateway.snapshot(device)
        await access._power(dict(suspended=False, unlocked=False))
        assert (await gateway.snapshot(device))["session"] == CONVERSATION.session
        # Authenticate a real receive-only ASGI stream. Only the negotiated
        # connection can reference a prefix. A new connection must start full.
        async def stream(delta):
            gateway.reader = Reader()
            options = {"sync": "delta", "focus": device.focus} if delta else {}
            ticket = json.loads((await gateway.action("ticket", options, cookie)).body)["ticket"]
            incoming = asyncio.Queue()
            incoming.put_nowait({"type": "websocket.connect"})
            frames = []

            async def send(message):
                if message["type"] != "websocket.send":
                    return
                frames.append(json.loads(message["text"]))
                if len(frames) == 1:
                    async def newer(*args, **kwargs):
                        return {"session": CONVERSATION.session, "messages": [
                            {"id": "m1", "text": "仅该设备可读"}, {"id": "m2", "text": "下一条"}]}
                    gateway.reader.snapshot = newer
                    gateway.updates[device.id].set()
                else:
                    incoming.put_nowait({"type": "websocket.disconnect", "code": 1000})

            ws = WebSocket({"type": "websocket", "scheme": "wss", "path": "/mobile/events",
                            "subprotocols": ["tcode-phone-v1", ticket], "query_string": b"",
                            "headers": [(b"host", b"phone.lan:8443"), (b"origin", ORIGIN.encode()),
                                        (b"cookie", ("__Host-tcode-phone=" + cookie).encode())]},
                           incoming.get, send)
            await asyncio.wait_for(gateway.events(ws), 3)
            with pytest.raises(HTTPException):
                bindings.consume(device, ticket)
            assert frames[0]["type"] == "view"
            return frames[1]

        newer = await stream(True)
        assert newer["type"] == "delta" and newer["sequence"] == 2 and newer["keep"] == 1
        assert [m["id"] for m in newer["view"]["messages"]] == ["m2"]
        legacy = await stream(False)
        assert legacy["type"] == "view" and len(legacy["view"]["messages"]) == 2

        async def revoke(*args, **kwargs):
            bindings.revoke(device.id)
            return {"session": "secret"}
        gateway.reader.snapshot = revoke
        with pytest.raises(HTTPException):
            await gateway.snapshot(device)
        assert bindings.identify(cookie, required=False) is None
    asyncio.run(run())
