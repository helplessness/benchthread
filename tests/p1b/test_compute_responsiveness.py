
"""Slow station storage must not stall Web identity checks or outlive shutdown."""

import asyncio
import json
import threading
import time
from contextvars import ContextVar
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from tcode_agent.server.compute import completions, worker
from tcode_agent.server.compute.dispatch import Dispatcher


def test_client_reads_skip_cancel_scan_but_cancel_always_rechecks_capabilities():
    from tcode_agent.server.compute import mcp_api
    from tcode_agent.server.compute.catalog import Rejected

    actor = SimpleNamespace(permissions={"cancel"})
    main = threading.get_ident()
    scans = []
    actions = ["cancel"]

    def targets(who, *, existing):
        assert existing and actor is who and threading.get_ident() != main
        scans.append(list(actions))
        return {"targets": [{"actions": list(actions)}]}

    service = SimpleNamespace(targets=targets, job=lambda who, key: key)

    async def run():
        assert "cancel_job" in await mcp_api.methods(actor, service)
        actions.clear()
        assert await mcp_api.invoke(service, actor, "get_job", {"execution_id": "exec-test"}) == "exec-test"
        assert scans == [["cancel"]]
        with pytest.raises(Rejected) as blocked:
            await mcp_api.invoke(service, actor, "cancel_job", {})
        assert blocked.value.status == 403 and scans == [["cancel"], []]

    asyncio.run(run())


@pytest.mark.parametrize("name", ["submitTool", "cancelTool"])
@pytest.mark.parametrize("plan", ["ok", "during_discovery", "during_call"])
def test_each_command_reserves_time_after_discovery(monkeypatch, name, plan):
    from tcode_agent.server.compute import gateway as m

    events = []

    async def run():
        # Advance the real event loop's deadlines without a timing race on slow CI.
        loop = asyncio.get_running_loop()
        clock, offset = loop.time, 0
        monkeypatch.setattr(loop, "time", lambda: clock() + offset)

        async def elapse(seconds):
            nonlocal offset
            offset += seconds
            await asyncio.sleep(0)
            await asyncio.sleep(0)

        class Client:
            async def __aenter__(self):
                await elapse(2)
                return self

            async def __aexit__(self, *exc):
                return False

            async def list_tools(self):
                events.append("discover")
                await elapse(10 if plan == "during_discovery" else 5)
                return []

            async def call_tool(self, method, args, **kwargs):
                events.append(method)
                await elapse(11 if plan == "during_call" else 5)
                return {"job_id": "job-1"}

        async def intent():
            events.append("intent")

        monkeypatch.setattr(m.protocol, "_client", lambda *a, **kw: Client())
        monkeypatch.setattr(m.protocol, "_unwrap", lambda v: v)
        monkeypatch.setattr(m, "verify_methods", lambda *_: None)
        target = SimpleNamespace(
            mapping={"url": "https://example.org/mcp", "rules": {}, "execution": {name: "command"}},
            credential=lambda: "example", discovered=False, config={},
        )
        gateway = object.__new__(m.Gateway)
        return await gateway.invoke(target, {}, 10000, name, {}, before=intent)

    if plan == "ok":
        assert asyncio.run(run()) == {"job_id": "job-1"}
    else:
        with pytest.raises(TimeoutError):
            asyncio.run(run())
    assert events == (["discover"] if plan == "during_discovery" else ["discover", "intent", "command"])


def test_station_client_initialization_stays_inside_the_discovery_budget(monkeypatch):
    from tcode_agent.server import job_protocol as protocol

    manager = SimpleNamespace(_resolve_header_environment=lambda raw: raw)
    monkeypatch.setattr(protocol, "_client_dependencies", lambda: (
        lambda transport, **kw: kw, lambda url, **kw: kw, manager, lambda _: {},
    ))
    endpoint = {"url": "https://mcp.example.org/mcp"}
    assert protocol._client(endpoint, timeout=30, station=True)["init_timeout"] == 30
    assert protocol._client(endpoint, timeout=290, station=True)["init_timeout"] == 30
    assert protocol._client(endpoint, timeout=40)["init_timeout"] == 20
    local = {"url": "http://127.0.0.1:8080/mcp"}
    assert protocol._client(local, timeout=40, station=True)["init_timeout"] == 20


def test_plain_station_poll_avoids_ca_disk_io_and_keeps_redirects_off(monkeypatch):
    import ssl
    import httpx
    from tcode_agent.server import job_protocol as protocol

    manager = SimpleNamespace(_resolve_header_environment=lambda raw: raw)
    monkeypatch.setattr(protocol, "_client_dependencies", lambda: (
        lambda transport, **kw: transport, lambda url, **kw: kw, manager, lambda _: {},
    ))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **options: options)

    def options(url):
        transport = protocol._client({"url": url}, station=True)
        return transport["httpx_client_factory"](follow_redirects=True, trust_env=True)

    plain = options("http://127.0.0.1:8000/mcp")
    assert not plain["follow_redirects"] and not plain["trust_env"]
    assert plain["verify"].verify_mode == ssl.CERT_REQUIRED and plain["verify"].check_hostname
    assert plain["verify"].cert_store_stats()["x509_ca"] == 0
    from tcode_agent.providers.site_transport import StationTransport
    remote = options("https://mcp.example.org/mcp")
    assert "verify" not in remote and isinstance(remote["transport"], StationTransport)
    assert not remote["follow_redirects"] and not remote["trust_env"]
    with pytest.raises(ValueError):
        options("https://127.0.0.1:8000/mcp")
    assert "httpx_client_factory" not in protocol._client({"url":"https://example.test/mcp"})


def test_board_queries_do_not_wait_for_sqlite_on_the_web_loop():
    from starlette.datastructures import QueryParams

    from tcode_agent.server.compute.api import perform

    async def exercise():
        main = threading.get_ident()
        owner = ContextVar("reader")
        actor = object()
        owner.set(actor)

        def read(who, *args, **kwargs):
            assert threading.get_ident() != main
            assert who is owner.get() is actor
            return args, kwargs

        service = SimpleNamespace(jobs=read, events=read, job=read, action=read, targets=read)
        request = SimpleNamespace(method="GET", query_params=QueryParams())
        assert await perform(service, actor, request, "jobs") == (((), dict(q="", after=0, limit=30)), 200)
        assert await perform(service, actor, request, "jobs/one/events") == ((("one", 0), {}), 200)
        assert await perform(service, actor, request, "jobs/one") == ((("one",), {}), 200)
        assert await perform(service, actor, request, "requests/id") == ((("id",), {"request": True}), 200)
        assert await perform(service, actor, request, "targets") == (((None,), {}), 200)
        assert await perform(service, actor, request, "jobs/one/actions/test") == ((("one", "test"), {}), 200)

        def artifact(who, key):
            read(who)
            return {"result_available": True, "artifact": key}

        service.job = artifact
        assert await perform(service, actor, request, "jobs/one/artifacts") == ("one", 200)

    asyncio.run(exercise())


def test_shutdown_drains_slow_claim_without_starting_another_job(monkeypatch):
    async def notices(_):
        await asyncio.Future()

    monkeypatch.setattr(completions, "notify_sessions", notices)

    async def exercise():
        entered = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()
        owner = ContextVar("owner")
        owner.set("current")
        trace = []

        def claim():
            if trace:
                return None
            trace.append(("claim", owner.get(None)))
            loop.call_soon_threadsafe(entered.set)
            release.wait(2)
            trace.append("committed")
            return {"execution_id": "held"}

        async def work(lease):
            trace.append("unexpected dispatch")

        service = SimpleNamespace(enabled=True, paused=False, claim=claim, work=work)
        task = asyncio.create_task(Dispatcher.run(service))
        try:
            await asyncio.wait_for(entered.wait(), 4)
            assert trace == [("claim", "current")]
            service.enabled = False
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done() and "committed" not in trace
        finally:
            service.enabled = False
            release.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert task.cancelled() and trace == [("claim", "current"), "committed"]

    asyncio.run(exercise())


def test_poll_keeps_mcp_on_the_loop_and_moves_the_commit_off_it():
    main = threading.get_ident()
    seen = []

    async def invoke(target, context, timeout, method, arguments):
        assert method == "statusTool" and threading.get_ident() == main
        return dict(status="running", job_id="original")

    def track(lease, job, *, complete, observed_active):
        assert observed_active and job["observed"] == "running"
        seen.append((lease["execution_id"], job["remote_id"], complete, threading.get_ident() != main))

    service = SimpleNamespace(
        gateway=SimpleNamespace(invoke=invoke, update=lambda old, **changes: {**old, **changes}),
        current=lambda lease: lease, clock=lambda: 1, track=track, expired=lambda *args: False,
    )
    job = dict(remote_id="original", status="running", send_phase="ack", started_ms=0, run_deadline_ms=100)
    spec = dict(request=dict(parameters={}, inputs=[]), mapping=dict(rules={}), target=dict(tool="test", actions=[]),
                limits=dict(network_ms={"query": 50}, run_origin="intent"))
    lease = dict(execution_id="held", tenant_id="t", user_id="u", workspace_id="w", run_id="run",
                 target_id="test", target_version="1", stop_origin=None)
    asyncio.run(Dispatcher.follow(service, lease, None, spec, job))
    assert seen == [("held", "original", True, True)]


def test_worker_rotation_checks_authority_outside_web_loop(monkeypatch):
    async def exercise():
        main = threading.get_ident()
        checked = []
        execution = "exec-" + "0" * 32

        async def body():
            assert threading.get_ident() == main
            return json.dumps(dict(execution=execution, gateway="job", stamp=int(time.time()))).encode()

        def active(key, *, lookup):
            checked.append((key, lookup, threading.get_ident() != main))
            raise HTTPException(403)

        monkeypatch.setattr(worker, "_active", active)
        with pytest.raises(HTTPException) as exc:
            await worker.renew(SimpleNamespace(body=body), "invalid")
        assert exc.value.status_code == 403
        assert checked == [(execution, False, True)]

    asyncio.run(exercise())
