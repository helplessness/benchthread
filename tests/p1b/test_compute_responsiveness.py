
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

    def track(lease, job, *, complete):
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
