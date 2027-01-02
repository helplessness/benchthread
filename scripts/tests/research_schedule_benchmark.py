"""W02/W19. Run explicitly under pytest in a sealed prior tree and the current one.

Only the counted loopback fixture may be used. The simulated-day benchmark exercises
every scheduled check and counts SQLite statements without logging statement text.
"""

import asyncio
import json
import os
import sqlite3
import time
from collections import Counter
from contextvars import ContextVar
from pathlib import Path

import pytest
from test_research_runtime import counted as counted  # noqa: PLC0414
from test_research_runtime import enable_lab
from test_research_runtime import lab_account as lab_account  # noqa: PLC0414

from tcode_agent.research import schema
from tcode_agent.server import research_runtime

lane = ContextVar("benchmark_lane", default="worker")


def record(result):
    dest = Path(os.environ["RESEARCH_SCHEDULE_RESULTS"])
    assert schema.SCHEMA_VERSION == int(os.environ["RESEARCH_SCHEDULE_VERSION"])
    assert Path(schema.__file__).resolve().is_relative_to(Path.cwd())
    item = dict(version=schema.SCHEMA_VERSION, **result)
    with dest.open("a", encoding="utf-8") as out:
        out.write(json.dumps(item) + "\n")
    print(item, flush=True)


@pytest.fixture
def meter(counted, monkeypatch):
    original = sqlite3.connect
    stats = Counter()

    def connect(path, *a, **kw):
        db = original(path, *a, **kw)
        name = Path(str(path).split("?")[0]).name
        if "research" in name:
            role = lane.get()
            stats[role + "_connections"] += 1

            def trace(_):
                stats[role + "_sql"] += 1

            db.set_trace_callback(trace)
        return db

    monkeypatch.setattr(sqlite3, "connect", connect)
    return stats


def test_W02_whole_day(counted, monkeypatch, meter):
    s = counted
    enable_lab(s)
    now = [time.time()]
    monkeypatch.setattr(time, "time", lambda: now[0])
    start = now[0]

    async def run():
        await research_runtime.tick()
        if schema.SCHEMA_VERSION == 29:
            meter.clear()
            for i in range(2880):
                now[0] += 30
                row = await research_runtime.tick()
                assert row and row[0] == ["idle", "idle"], row
                if i % 240 == 239:
                    print("periods", i + 1, dict(meter), flush=True)
            assert meter["worker_sql"] >= 2880
            return 2880
        from tcode_agent.server.research_schedule import ResearchSchedule

        worker = ResearchSchedule(s.root, clock=lambda: now[0])

        async def settle():
            while True:
                worker.drain()
                if not worker.running:
                    return
                await asyncio.gather(*worker.running.values())

        worker.signal(s.account.owner, "recompute")
        await settle()
        meter.clear()
        calls = 0
        while (t := worker.queue.next_at()) and t <= start + 86400:
            assert t > now[0]
            now[0] = t
            calls += 1
            await settle()
        assert calls == 72 and meter["worker_sql"] == 0
        return calls

    periods = asyncio.run(run())
    assert not s.calls
    record(
        {
            "mode": "idle",
            "scheduled": periods,
            "worker_sql": meter["worker_sql"],
            "worker_connections": meter["worker_connections"],
            "requests": len(s.calls),
        }
    )


async def _wait_for(f, seconds=16):
    async with asyncio.timeout(seconds):
        while not f():
            await asyncio.sleep(0.025)


async def _host(s, assets, stats, stack):
    import secrets
    import socket

    import uvicorn
    from fastapi import FastAPI, HTTPException
    from fastapi.responses import FileResponse, RedirectResponse
    from fastapi.staticfiles import StaticFiles

    from tcode_agent.server import auth, auth_api, research_api, sessions_api

    app = FastAPI(docs_url=None, redoc_url=None)
    app.include_router(research_api.router)
    nonce = secrets.token_urlsafe(32)

    @app.get("/start/{token}")
    async def start(token: str):
        if not secrets.compare_digest(token, nonce):
            raise HTTPException(404)
        response = RedirectResponse("/desktop.html?project=unselected")
        response.set_cookie(
            auth.auth_cookie_name(), auth.create_login_session(s.user), httponly=True, samesite="strict"
        )
        return response

    @app.get("/desktop.html")
    def page():
        return FileResponse(assets / "tests/acceptance/research-control.html")

    @app.middleware("http")
    async def client_access(request, call_next):
        client = request.url.path.startswith("/api/")
        token = lane.set("client" if client else "static")
        try:
            response = await call_next(request)
            if request.url.path == "/api/async-completions" and "include_research" in request.query_params:
                stats["probes"] += 1
            if request.url.path == "/api/research/notices":
                stats["inboxes"] += 1
            return response
        finally:
            lane.reset(token)

    app.add_api_route("/api/auth/me", auth_api.auth_me, methods=["GET"])
    app.add_api_route("/api/async-completions", sessions_api.list_async_completions, methods=["GET"])
    app.mount("/", StaticFiles(directory=assets))
    sock = stack.enter_context(socket.socket())
    sock.bind(("127.0.0.1", 0))
    origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
    server = uvicorn.Server(
        uvicorn.Config(app, log_level="error", access_log=False, host="127.0.0.1", lifespan="off")
    )
    driver = asyncio.create_task(server.serve(sockets=[sock]))

    async def close():
        server.should_exit = True
        await asyncio.wait_for(driver, 4)

    stack.push_async_callback(close)
    await _wait_for(lambda: server.started)
    return {"origin": origin, "start": origin + "/start/" + nonce}


async def _window(config, desktop, stack):
    import shutil
    import subprocess
    import tempfile

    src = Path(__file__).resolve().parents[2]
    directory = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="tcode-research-r12.")))
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("TCODE_", "RESEARCH_", "FEISHU_", "LARK_", "OPENAI_", "ANTHROPIC_", "ELECTRON_"))
    }
    env["TCODE_DESKTOP_SHOW_TEST_UI"] = "0"
    configfile = directory / "electron-ui.json"
    configfile.write_text(json.dumps(config))
    ready, stop = directory / "ready", directory / "stop"
    args = [
        "node",
        str(Path(__file__).with_name("research_schedule_window.cjs")),
        str(configfile),
        str(ready),
        str(stop),
    ]

    def launch(argv):
        proc = subprocess.Popen(argv, cwd=src, env=env, stdout=subprocess.DEVNULL)

        def close():
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(4)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(5)

        stack.callback(close)
        return proc

    if desktop:
        profile = directory / "electron"
        profile.mkdir()
        shutil.copy(src / "desktop/vendor/preview-input.node", directory)
        exe = src / "desktop/node_modules/electron/dist/Electron.app/Contents/MacOS/Electron"
        electron = launch(
            [
                str(exe),
                "desktop/scripts/research-controls.cjs",
                "--start-hidden",
                "--fixture-dir=" + str(directory),
                "--disable-background-networking",
                "--no-first-run",
            ]
        )
        port = profile / "DevToolsActivePort"
        trace = directory / "electron-fixture.log"
        await _wait_for(lambda: (trace.is_file() and port.is_file()) or electron.poll() is not None)
        assert electron.poll() is None
        args.append(str(port))
    client = launch(args)
    await _wait_for(lambda: ready.exists() or client.poll() is not None, 25)
    assert ready.exists() and client.poll() is None

    async def finish():
        stop.touch()
        assert await asyncio.to_thread(client.wait, 8) == 0
        if desktop:
            assert await asyncio.to_thread(electron.wait, 8) == 0
            rows = list(map(json.loads, trace.read_text().splitlines()))
            assert rows[0]["native"] == False and rows[-1]["visible"] == rows[-1]["focused"] == False

    stack.push_async_callback(finish)


@pytest.mark.parametrize("mode", ["none", "web", "desktop"])
def test_W19_polling_real_ordinary_jobs(counted, meter, mode):
    from contextlib import AsyncExitStack

    from tcode_agent.research.autonomy import UpdateAutonomy
    from tcode_agent.scheduled_tasks import (
        ScheduledTaskService,
        ScheduledTaskStore,
        normalize_task_spec,
    )
    from tcode_agent.server import research_access

    s = counted
    enable_lab(s)
    research_access.change(
        s.account, UpdateAutonomy(action="disable", operation_id="disable", expected_revision=1)
    )
    scope = {"tenant_id": s.user.tenant_id, "user_id": s.user.user_id, "workspace_id": "lab"}
    store = ScheduledTaskStore(s.root / "ordinary.sqlite")
    service = ScheduledTaskService(store, poll_interval=0.1, max_concurrency=4)
    delays = []
    received = []
    original = store.claim_due

    def measure(**kwargs):
        claims = original(**kwargs)
        delays.extend(time.time() - r["task"]["next_run_at"] for r in claims)
        return claims

    store.claim_due = measure

    async def execute(task):
        received.append(task["id"])
        return "checked"

    async def run():
        if schema.SCHEMA_VERSION == 29:
            service.set_research_tick(research_runtime.tick)
        else:
            from tcode_agent.server.research_schedule import serve

            service.set_research_tick(research_runtime.tick, serve)
        service.set_executor(execute)
        async with AsyncExitStack() as stack:
            if mode != "none":
                assets = Path(os.environ["RESEARCH_WEB_ASSETS"])
                config = await _host(s, assets, meter, stack)
                for _ in range(2 if mode == "desktop" else 1):
                    await _window(config, mode == "desktop", stack)
            tasks = []
            for i in range(12):
                spec = normalize_task_spec(
                    {
                        "instruction": f"check {i}",
                        "schedule_type": "daily",
                        "schedule": {"time": "06:00"},
                        "timezone": "UTC",
                        "source_session_id": "isolated",
                    }
                )
                tasks.append(store.create_task(spec, **scope)["id"])
            await service.start()
            stack.push_async_callback(service.stop)
            await _wait_for(lambda: service._research_task and service._research_task.done())
            await asyncio.sleep(0.35)
            meter.clear()
            now = time.time()
            with store._connect() as db, db:
                db.executemany(
                    "UPDATE scheduled_tasks SET next_run_at=? WHERE id=?",
                    (
                        (now + offset + 0.035 * i, key)
                        for i, (key, offset) in enumerate(zip(tasks, [0.2] * 4 + [15] * 4 + [30] * 4))
                    ),
                )
            await _wait_for(lambda: len(received) == len(tasks), 36)
            await asyncio.sleep(3.2)
            assert len(delays) == len(set(received)) == len(tasks)
            assert set(received) == set(tasks)
            assert not s.calls
            assert mode == "none" or meter["probes"] >= 1
            counts = dict(meter)
            data = {
                "mode": mode,
                "tasks": len(received),
                "delays": [round(x, 6) for x in delays],
                "worker_sql": meter["worker_sql"],
                "client_sql": meter["client_sql"],
                "probes": meter["probes"],
                "inboxes": meter["inboxes"],
                "requests": len(s.calls),
            }
            token = lane.set("user")
            try:
                from tcode_agent.research.notifications import NoticeInbox

                await asyncio.to_thread(NoticeInbox(**s.opts).list)
                data.update(user_sql=meter["user_sql"])
            finally:
                lane.reset(token)
            record(data)
            if schema.SCHEMA_VERSION >= 30:
                assert not data["worker_sql"] and not data["client_sql"], counts

    asyncio.run(run())
