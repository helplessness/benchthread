"""Real desktop session, tracker, claim DB, foreground capacity and guidance.
Only the model transport is controlled. Never use a real profile or credential.
"""
from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx

from tcode_agent.providers.base import ChatResponse
from tcode_agent.runtime.guidance_store import GuidanceSQLiteStore
from tcode_agent.runtime.shared_tracker import SharedTracker
from tcode_agent.server import workdirs
from tcode_agent.server.mobile import reply
from tcode_agent.server.mobile.access import Bindings
from tcode_agent.server.mobile.gateway import COOKIE, Gateway
from tcode_agent.server.mobile.workspace import DesktopReader, selected
from tcode_agent.server.state import ServerState
from tcode_agent.session.manager import SessionManager

ORIGIN = "https://device.example.test:18443"


class Controlled:
    name = "offline-fixture"
    supports_text_delta_stream = True
    model = "text"
    model_ref = "fixture/text"

    def __init__(self):
        self.calls = []
        self.answers = asyncio.Queue()
        self.cancelled = 0
        self.start = asyncio.Event()

    async def chat(self, messages, tools, on_text_delta):
        assert not tools
        prompt = [m.content for m in messages]
        assert "SECRET" not in str(prompt)
        self.calls.append(prompt)
        self.start.set()
        await on_text_delta("正在核对")
        try:
            result = await self.answers.get()
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        return result if isinstance(result, ChatResponse) else ChatResponse(result, finish_reason="stop")


def identifier():
    return uuid.uuid4().hex


async def until(predicate, timeout=12):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(.015)


def pair(bindings, s, access):
    claim = bindings.request(bindings.offer(selected(s), access), "Android")
    bindings.decide(bindings.invite.handle, True, access)
    cookie = bindings.poll(claim["request"])
    return cookie, bindings.activate(cookie)


def add_result(session, scope, *, key="EXEC-42", summary="合计 27，平均 13.5", state="completed"):
    workspace = dict(**scope, workspace_generation=1, session_id=session.id,
                     tool="numbers", task_type="total", job_id="local-result-42")
    SharedTracker.upsert_issue(dict(id=key, identifier=key, title="SECRET", description="SECRET",
                                   state="Done", status=state, execution_channel="bridge",
                                   session_id=session.id, workspace=workspace,
                                   submit_input={"workspace": workspace}), session.workdir)
    event = dict(id="result-" + key, kind="async_completion", identifier=key,
                 session_id=session.id, job_id="local-result-42", status=state, can_continue=True,
                 target_server="numbers", target_tool="total", origin_turn_id=session.messages[0].id,
                 result_summary=summary, delivery_status="delivered", continuation_status="available",
                 task_context={"session_id": session.id, "request": "总计并给出算式", "model_context": "SECRET"},
                 result_receipt=dict(job_id="local-result-42", status="completed", validated=True,
                                     rejected_artifact_count=0, target_is_error=False))
    session.metadata["async_completion_events"] = [event]
    return event


@asynccontextmanager
async def fixture(desktop, monkeypatch, *, permission="continue", agent_name="general"):
    with desktop() as (root, actor, control):
        monkeypatch.setattr(ServerState, "_workdir", str(root))
        for name in ("sessions", "agents", "providers", "_running", "turn_tasks", "active_chat_request_ids",
                     "recent_chat_request_ids", "guidance_tasks"):
            monkeypatch.setattr(ServerState, name, {})
        for key, initial in (("_loaded", False), ("_sessions", {}), ("_lock", None)):
            monkeypatch.setattr(SessionManager, key, initial)
        scope = dict(tenant_id=actor.tenant_id, user_id=actor.user_id, workspace_id="demo")
        directory = str(workdirs.resolve_user_workdir_path(str(root), "demo", tenant_id=actor.tenant_id,
                                                          user_id=actor.user_id))
        s = await SessionManager.create("already-here", title="核对合计", workdir=directory, agent_name=agent_name, **scope)
        s.add_message("user", "12 与 15 的总数？")
        s.add_message("assistant", "总计 27")
        s.add_message("tool", "SECRET")
        add_result(s, scope)
        await SessionManager.update(s.id, messages=list(s.messages), metadata=dict(s.metadata), **scope)
        mock = Controlled()
        monkeypatch.setattr(reply, "_resolve_provider_selection", lambda **kw: {"provider": {"models": {"text": {}}}})
        monkeypatch.setattr(reply, "create_provider", lambda **kw: mock)
        auth = Bindings(control.directory, dict(origin=ORIGIN, channel="lan", user=actor.user_id,
                                                tenant=actor.tenant_id, cycle=0))
        gateway = Gateway(auth, DesktopReader(control, actor), {})
        cookie, device = pair(auth, s, permission)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway.app), base_url=ORIGIN,
                                     headers={"Origin": ORIGIN, "X-TCode-Mobile": "1"}, trust_env=False) as client:
            async def post(action, expected=200, as_cookie=cookie, **payload):
                response = await client.post("/mobile/" + action, json=payload,
                                             headers={"Cookie": COOKIE + "=" + as_cookie})
                assert response.status_code == expected, (action, response.text)
                return response.json()

            async def send(action, request=None, expected=200, as_device=device, **options):
                return await post(action, expected, request=request or identifier(), device=as_device.id, **options)

            async def current():
                await until(lambda: gateway.turns.get(s.id) and gateway.turns[s.id].wait)
                return (await post("view"))["reply"]

            async def idle():
                await until(lambda: not gateway.turns and not ServerState.get_guidance_task(s.id))

            try:
                yield SimpleNamespace(**locals())
            finally:
                if gateway.actions:
                    await gateway.actions.close()
                await idle()
                auth.close(retain=False)


def test_device_scope_does_not_upgrade_on_reconnect(desktop, monkeypatch):
    async def exercise():
        async with fixture(desktop, monkeypatch, permission="view") as f:
            view = await f.post("view")
            assert view["access"] == "view" and "version" not in view["tasks"][0]
            for kind in ("send", "steer", "queue", "stop", "continue", "receipt"):
                await f.send(kind, expected=403)
            assert not f.mock.calls and not f.gateway.turns
    asyncio.run(exercise())


def test_steer_queue_stop_and_replay(desktop, monkeypatch):
    async def exercise():
        async with fixture(desktop, monkeypatch) as f:
            v = await f.post("view")
            rid = identifier()
            draft = dict(revision=str(v["revision"]), message="核对计算", request=rid)
            receipt = await f.send("send", **draft)
            assert receipt["status"] == "accepted"
            await until(f.mock.start.is_set)
            assert f.mock.calls[0][-2:] == ["总计 27", "核对计算"]
            assert (await f.send("send", **draft))["message"] == receipt["message"]
            await f.send("send", expected=409, **{**draft, "message": "改写"})
            target = await f.current()
            a, q, stop = identifier(), identifier(), identifier()
            await f.send("steer", a, reply=target, message="列出算式")
            await until(lambda: len(f.mock.calls) == 2)
            assert "列出算式" in f.mock.calls[1][-1] and f.mock.cancelled == 1
            assert (await f.send("receipt", a))["status"] == "merged"
            assert (await f.send("queue", q, reply=target, message="下一轮求平均"))["status"] == "queued"
            assert (await f.post("view"))["queued"] == 1
            direct = GuidanceSQLiteStore.claim_next_queue(session_id=f.s.id, owner=f.gateway.turns[f.s.id].port.owner,
                    workdir=str(f.root), new_turn_id="foreign", owner_id="worker")
            assert direct is None
            assert (await f.send("stop", stop, reply=target))["status"] == "stopping"
            await until(lambda: len(f.mock.calls) == 3)
            assert f.mock.calls[-1][-1] == "下一轮求平均" and f.mock.cancelled == 2
            assert target != await f.current()
            await f.send("stop", stop, reply=target)
            await f.send("stop", expected=409, reply=target)
            await f.send("steer", expected=409, reply=target, message="已过期")
            assert (await f.send("receipt", q))["status"] == "consumed"
            f.mock.answers.put_nowait("平均 13.5")
            await f.idle()
            done = await f.post("view")
            assert not done["active"] and len(f.mock.calls) == 3
            assert [x["text"] for x in done["messages"]][-4:] == ["核对计算", "列出算式", "下一轮求平均", "平均 13.5"]
            assert f.s.messages[-1].content == "平均 13.5"
            assert (await f.send("send", **draft))["status"] == "stopped"
    asyncio.run(exercise())


def test_authorization_race_and_recovery(desktop, monkeypatch):
    async def exercise():
        async with fixture(desktop, monkeypatch) as f:
            pair2, other = pair(f.auth, f.s, "chat")
            view = await f.post("view")
            first = dict(message="只发一次", request=identifier(), revision=str(view["revision"]))
            replies = await asyncio.gather(*(f.send("send", **first) for _ in range(5)))
            assert len({r["message"] for r in replies}) == 1
            await until(f.mock.start.is_set)
            assert len(f.mock.calls) == 1
            target = await f.current()
            await f.send("receipt", first["request"], expected=409, as_device=other, as_cookie=pair2)
            await f.send("continue", expected=403, as_device=other, as_cookie=pair2)
            await f.send("stop", expected=409, reply=target, as_cookie=pair2)
            second = identifier()
            await f.send("queue", second, as_device=other, as_cookie=pair2, reply=target, message="撤权后不得执行")
            await f.post("logout", as_cookie=pair2)
            await f.post("receipt", 401, as_cookie=pair2, device=other.id, request=second)
            assert not f.mock.cancelled
            f.mock.answers.put_nowait("收到。")
            await f.idle()
            assert len(f.mock.calls) == 1
            assert (await f.send("receipt", first["request"]))["status"] == "completed"
            assert sum(m.content == first["message"] for m in f.s.messages) == 1
            assert not any("撤权" in m.content for m in f.s.messages)
            await f.send("send", expected=409, message="旧页面", revision=first["revision"])
            v = await f.post("view")
            await f.send("send", message="本轮撤回", revision=str(v["revision"]))
            await until(lambda: len(f.mock.calls) == 2)
            await f.gateway.remove(f.device.id)
            await f.idle()
            assert f.mock.cancelled == 1
            assert f.s.messages[-1].role == "user"
    asyncio.run(exercise())
