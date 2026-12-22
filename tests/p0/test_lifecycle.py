"""P0-8/12 use actual entry points and published lifecycle callbacks."""

from __future__ import annotations

import asyncio
import contextvars
import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
from collections import Counter
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.dshlib import smoke
from tcode_agent.maintenance import runtime
from tcode_agent.maintenance.guard import Control
from tcode_agent.maintenance.paths import Blocked
from tcode_agent.maintenance.snapshot import _files, capture, restore_copy


_DELAY_PROJECTION = """
from pathlib import Path
import time
from tcode_agent.server.launcher import main
from tcode_agent.session.manager import SessionManager
original = SessionManager._load_from_disk
def block():
    entered=Path.home()/'entered'
    if not entered.exists():
        entered.touch()
        for _ in range(400):
            if (entered.parent/'release').exists():
                break
            time.sleep(.05)
        else:
            raise TimeoutError('projection barrier')
    return original()
SessionManager._load_from_disk=staticmethod(block)
main()
"""


@pytest.mark.skipif(os.name == "nt", reason="POSIX process group and signals")
def test_slow_cold_open_and_first_send_on_existing_and_new_sessions(station, monkeypatch):
    requests = Counter()
    real = smoke.SmokeRequestHandler._handle_openai

    def count(self, payload):
        last = payload["messages"][-1]
        # The read-only workflow selector can make its own model request.
        kind = "turn" if last.get("content") == "执行 DSH-002 WebSocket smoke" else "selector"
        requests[kind] += 1
        return real(self, payload)

    monkeypatch.setattr(smoke.SmokeRequestHandler, "_handle_openai", count)
    stub = smoke.StubServices()
    with closing(stub):
        stub.start()
        setup = smoke._prepare_environment(station, stub)
        first, _ = smoke._server_websocket_plugin_scenario(setup, stub, 120)
        assert first["plugin_loaded"] and first["session_persisted"] and first["llm_calls"] == sum(requests.values())
        assert requests["turn"] == 1 and requests["selector"] <= 1
        env = smoke._base_env(setup)
        env.update(TCODE_WORKDIR=str(setup.server_root), TCODE_MCP_CONFIG=str(setup.empty_mcp_config))
        port = smoke._reserve_loopback_port()
        base = f"http://127.0.0.1:{port}"
        with (station / "process.log").open("w") as output:
            proc = subprocess.Popen(
                [sys.executable, "-B", "-c", _DELAY_PROJECTION, "--port", str(port),
                 "--host", "127.0.0.1", "--workdir", str(setup.server_root)],
                cwd=smoke.PROJECT_ROOT, env=env, stdout=output, stderr=output, start_new_session=True,
            )
            try:
                for _ in range(2400):
                    if (station / "home/entered").exists() or proc.poll() is not None:
                        break
                    time.sleep(.05)
                assert (station / "home/entered").exists(), (station / "process.log").read_text()[-800:]
                # Uvicorn cannot accept list, GET or chat before the startup barrier.
                with socket.socket() as probe:
                    assert probe.connect_ex(("127.0.0.1", port)) != 0
                assert stub.state.openai_calls == first["llm_calls"]
                (station / "home/release").touch()
                health = smoke._wait_for_health(proc, base, 20)
                assert health["maintenance"]["dispatch_epoch"] == 2
                old = "dsh-002-websocket-smoke"
                assert old in json.dumps(smoke._json_request(base + "/api/sessions", timeout=5))
                before = smoke._json_request(base + "/api/sessions/" + old, timeout=5)
                assert before["messages"][-1]["content"] == smoke.SMOKE_RESPONSE
                assert stub.state.openai_calls == first["llm_calls"]
                for index, sid in enumerate([old, "fresh"]):
                    previous = requests.copy()
                    result = asyncio.run(smoke._websocket_turn(base, sid, 25, request_id=f"cold-{index}"))
                    assert result["terminal_message"] and requests["turn"] == 2 + index
                    assert requests["selector"] - previous["selector"] <= 1
                    data = smoke._json_request(base + "/api/sessions/" + sid, timeout=5)
                    assert sum(m.get("content") == smoke.SMOKE_RESPONSE for m in data["messages"]) == 2 - index
                print("projection_ready=1 early_connect=0 old_read_llm=0 first_old=1 first_new=1", dict(requests))
            finally:
                smoke._stop_process_group(proc, timeout=12)
        assert proc.returncode in (0, 143)


def test_cached_callback_cannot_own_a_later_process_or_epoch(station):
    from tcode_agent.scheduled_tasks.service import ScheduledTaskService

    with runtime.running(station) as c:
        epoch = c.state["dispatch_epoch"]
        stale = contextvars.copy_context()
        assert stale.run(runtime.background_allowed)
    assert not stale.run(runtime.background_allowed)
    with runtime.running(station.parent / "unrelated") as other:
        assert epoch == other.state["dispatch_epoch"]
        assert not stale.run(runtime.background_allowed)
        assert stale.run(runtime.current) is None
        assert stale.run(runtime.child_options) == {}
        stale.run(runtime.stop_admission, failed=True)
        with pytest.raises(Blocked):
            stale.run(runtime.verify_epoch, epoch)
        scheduled = ScheduledTaskService(SimpleNamespace())
        assert stale.run(asyncio.run, scheduled.run_due_once()) == []
        with pytest.raises(RuntimeError, match="paused"):
            stale.run(asyncio.run, scheduled.execute_claim_and_wait({}))
        assert runtime.background_allowed()


def test_cancelled_projection_does_not_release_the_owner_before_io_drains(station):
    from tcode_agent.server.app import _owned_io

    entered = threading.Event()
    released = threading.Event()
    events = []

    def slow():
        entered.set()
        assert released.wait(8)
        events.append("finished")

    async def startup():
        with runtime.running(station):
            await _owned_io(slow)

    async def cancel():
        task = asyncio.create_task(startup())
        assert await asyncio.to_thread(entered.wait, 4)
        task.cancel()
        await asyncio.sleep(.03)
        try:
            assert not task.done()
            with pytest.raises(Blocked, match="owner_busy"), Control(station).hold():
                pytest.fail("overlapping owner")
        finally:
            released.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert events == ["finished"]

    asyncio.run(cancel())
    with Control(station).hold() as c:
        assert c.scope["dirty"] and c.state["dispatch_epoch"] == 1


def test_r4_invalidates_old_login_without_deleting_users(station, monkeypatch):
    from tcode_agent.maintenance.__main__ import _chat_probe
    from tcode_agent.server import auth

    monkeypatch.setenv("TCODE_BOOTSTRAP_EMAIL", "owner@example.test")
    password = secrets.token_urlsafe(24)
    monkeypatch.setenv("TCODE_BOOTSTRAP_PASSWORD", password)
    monkeypatch.setenv("TCODE_AUTH_REQUIRED", "1")
    with runtime.running(station):
        actor = auth.authenticate("owner@example.test", password)
        original = auth.create_login_session(actor)
    with runtime.running(station):
        assert auth.user_from_session_id(original).user_id == actor.user_id
    with Control(station).hold() as c:
        capture(c, freeze=True)
        cp = restore_copy(c, station.parent / "copy")
        _chat_probe(c, cp, "supervisor")
    monkeypatch.setenv("TCODE_AUTH_REQUIRED", "0")
    with runtime.running(station):
        assert auth.auth_required() and not runtime.background_allowed()
        before = _files(station)
        assert auth.user_from_session_id(original) is None
        assert _files(station) == before
        fresh = auth.create_login_session(auth.authenticate("owner@example.test", password))
        assert auth.user_from_session_id(fresh).user_id == actor.user_id
    with runtime.running(station):
        assert auth.user_from_session_id(fresh).user_id == actor.user_id
        assert auth.user_from_session_id(original) is None


@pytest.mark.parametrize("failure", ["before_stores", "schedule", "messaging", "none", "chat"])
def test_lifespan_interruptions_release_only_registered_services_once(station, monkeypatch, failure):
    import importlib

    server = importlib.import_module("tcode_agent.server.app")
    from tcode_agent.runtime import async_watcher
    from tcode_agent.runtime.sandbox import base
    from tcode_agent.server import artifact_services_api, feishu_runtime
    from tcode_agent.session.manager import SessionManager

    calls = Counter()
    monkeypatch.setenv("TCODE_SITE_PROFILE", "chat" if failure == "chat" else "full")
    monkeypatch.setenv("TCODE_AUTH_REQUIRED", "0")
    monkeypatch.setattr(server.ServerState, "_workdir", None)
    monkeypatch.setattr(base, "strict_isolation_enabled", lambda: False)
    for name in ("_sessions", "_loaded", "_lock"):
        monkeypatch.setattr(SessionManager, name, getattr(SessionManager, name))

    def count(name):
        assert runtime.current() is not None
        calls[name] += 1
        if name == failure:
            raise InterruptedError(name)

    def record(name):
        def save(*_args, **_kwargs):
            count(name)
        return save

    def async_record(name):
        async def save(*_args, **_kwargs):
            await asyncio.sleep(0)
            count(name)
        return save

    monkeypatch.setattr(artifact_services_api, "load_artifact_services", record("before_stores"))
    monkeypatch.setattr(server, "guidance_runtime",
                        SimpleNamespace(start=record("guidance"), close=async_record("stop_guidance")))
    monkeypatch.setattr(server, "ensure_auth_store", record("auth"))
    monkeypatch.setattr(SessionManager, "_load_from_disk", staticmethod(record("projection")))
    monkeypatch.setattr(server, "load_research_settings",
                        lambda: SimpleNamespace(enabled=False, routing_active=False))
    monkeypatch.setattr(server, "schedule_plugin_startup", record("plugin"))
    monkeypatch.setattr(server, "wait_for_plugin_startup", async_record("wait_plugin"))
    monkeypatch.setattr(server, "_resume_interrupted_workspace_purges", record("purge"))
    monkeypatch.setattr(server.SharedTracker, "ensure_initialized", record("tracker"))
    monkeypatch.setattr(server, "_async_issue_auto_resume_loop", async_record("reconcile"))
    monkeypatch.setattr(async_watcher, "start_watcher", async_record("watch"))
    monkeypatch.setattr(async_watcher, "stop_watcher", async_record("stop_watch"))
    monkeypatch.setattr(server.workflow_api, "recover_desktop_workflows_on_startup", record("workflow"))

    def get_schedule():
        count("construct")
        return SimpleNamespace(start=async_record("schedule"), stop=async_record("stop_schedule"),
                               set_executor=record("executor"), set_completion_notifier=record("notifier"))

    monkeypatch.setattr(server, "get_scheduled_task_service", get_schedule)
    monkeypatch.setattr(server.goal_api, "goal_service",
                        SimpleNamespace(start=async_record("goal"), stop=async_record("stop_goal")))
    monkeypatch.setattr(feishu_runtime, "start_feishu", async_record("messaging"))
    monkeypatch.setattr(feishu_runtime, "stop_feishu", async_record("stop_messaging"))
    monkeypatch.setattr(server.feishu_api, "start_managed_feishu", async_record("managed"))
    monkeypatch.setattr(server.feishu_api, "stop_managed_feishu", async_record("stop_managed"))

    async def run():
        life = server.app.router.lifespan_context(server.app)
        try:
            async with life:
                assert calls["projection"] == 1
                assert runtime.background_allowed() == (failure != "chat")
                await asyncio.sleep(0)
                count("ready")
        finally:
            await life.gen.aclose()

    if failure in {"none", "chat"}:
        asyncio.run(run())
        assert calls["ready"] == 1
    else:
        with pytest.raises(InterruptedError, match=failure):
            asyncio.run(run())
        assert not calls["ready"]
    if failure in {"before_stores", "chat"}:
        assert calls["construct"] == calls["stop_schedule"] == 0
    if failure == "chat":
        assert calls == Counter(auth=1, projection=1, ready=1)
    for key in ("guidance", "schedule", "goal", "messaging", "managed"):
        assert calls["stop_" + key] == calls[key] <= 1, key
    assert not (station / ".tcode/scheduled_tasks.sqlite").exists()
    with Control(station).hold() as c:
        assert c.scope["dirty"] == (failure not in {"none", "chat"})
    print(f"lifespan={failure} callbacks={dict(calls)}")


def test_residual_timer_and_message_callbacks_on_chat_restart_and_r0(station, monkeypatch):
    from tcode_agent.runtime.async_watcher import start_watcher
    from tcode_agent.scheduled_tasks.store import ScheduledTaskStore
    from tcode_agent.scheduled_tasks.service import ScheduledTaskService
    from tcode_agent.server import feishu_api, feishu_runtime as bot, goal_mode, workflow_api, _shared
    from tcode_agent.swarm.observability import SwarmTraceStore as Swarm
    from tcode_agent.workflow.registry import WorkflowTemplateRegistry as Templates

    sent = []
    executed = []
    owner = dict(tenant_id="org", user_id="a", workspace_id="lab")
    cfg = bot.FeishuConfig(app_id="cli_fixture", bot_id="ou_local", users={"ou_person": bot.Binding(**owner)})
    message = dict(sender_id="ou_person", sender_type="user", chat_type="p2p",
                   chat_id="oc_test", message_id="om_one", content="fixture")
    db = station / ".tcode/feishu-cli_fixture.sqlite"

    async def send(chat, text, key):
        sent.append(key)

    async def execute(task):
        executed.append(task["id"])
        return "fixture"

    def service():
        return bot.FeishuService(cfg, bot.Store(db), backend=object(), transport=SimpleNamespace(send=send))

    monkeypatch.setattr(Templates, "template_root", staticmethod(lambda: station / "templates"))
    monkeypatch.setenv("TCODE_RESEARCH_ENABLED", "0")
    with runtime.running(station):
        link = service()
        link.receive(message)
        link.receive(message)
        assert len(link.store.rows("SELECT * FROM inbox")) == 1
        conversation = link.store.rows("SELECT * FROM conversations")[0]
        link.store.notify(conversation, "positive", "sent")
        asyncio.run(link.deliver())
        assert sent == [bot.stable_id("positive:0")]
        link.store.notify(conversation, "waiting", "unsent")
        asyncio.run(link.close())
        asyncio.run(link.close())
        schedule = ScheduledTaskStore(station / ".tcode/scheduled_tasks.sqlite")
        schedule.ensure_initialized()
        spec = {"schedule_type": "once", "schedule": {}, "next_run_at": 1}
        schedule.create_task(dict(spec, id="positive"), **owner)
        timer = ScheduledTaskService(schedule)
        timer.set_executor(execute)

        async def tick():
            assert len(await timer.run_due_once()) == 1
            await asyncio.gather(*timer._inflight)
            await timer.stop()

        asyncio.run(tick())
        assert executed == ["positive"]
        schedule.create_task(dict(spec, id="waiting"), **owner)
        Swarm.start(run_id="multi", session_id="s", workdir=str(station),
                    topology="test", bus_backend="local", agent_names=["m"], max_rounds=1)
        Swarm.append_event("multi", kind="note", payload={"state": "started"}, workdir=str(station))

    async def fire():
        # Use real dispatch functions. No transport or scheduler should start.
        await link.dispatch()
        await link.deliver()
        await link.observe()
        await link.backfill()
        link.receive(dict(message, message_id="om_late"))
        await bot.start_feishu()
        await feishu_api.start_managed_feishu()
        pending = ScheduledTaskService(schedule)
        pending.set_executor(execute)
        await pending.start()
        assert not pending.running
        assert await pending.run_due_once() == []
        with pytest.raises(RuntimeError, match="paused"):
            await pending.dispatch_now("waiting", tenant_id="org", user_id="a")
        assert not await _shared._run_async_issue_auto_resume_once()
        assert not workflow_api.recover_desktop_workflows_on_startup(str(station))
        await start_watcher(workdir=str(station))
        await goal_mode.GoalModeService().tick()
        with pytest.raises(RuntimeError, match="paused"):
            Swarm.append_event("multi", kind="note", workdir=str(station))
        with pytest.raises(RuntimeError, match="paused"):
            Templates.save_template({})
        with pytest.raises(RuntimeError, match="paused"):
            Templates.delete_template("kept")

    monkeypatch.setenv("TCODE_SITE_PROFILE", "chat")
    monkeypatch.setenv("TCODE_FEISHU_CONFIG", str(station / "unavailable.json"))
    monkeypatch.setenv("TCODE_ASYNC_WATCHER_ENABLED", "1")
    monkeypatch.setenv("TCODE_MANAGED_JOB_PROTOCOL", "1")
    # A connected callback retained by the old event queue must also be harmless.
    link = service()
    try:
        for phase in ("requested", "no_flags"):
            with runtime.running(station) as c:
                assert c.scope["profile"] == "chat"
                before = _files(station)
                asyncio.run(fire())
                assert _files(station) == before
            monkeypatch.delenv("TCODE_SITE_PROFILE", raising=False)
        assert link.store.rows("SELECT id FROM outbox WHERE status='pending'") == [
            {"id": bot.stable_id("waiting:0")}
        ]
    finally:
        asyncio.run(link.close())
    with Control(station).hold() as c:
        capture(c, freeze=True)
        before = _files(station)
        asyncio.run(fire())
        assert before == _files(station)
    assert sent == [bot.stable_id("positive:0")] and executed == ["positive"]
    print("sent=1 timer=1 residual_delivery=0 residual_run=0 chat_restarts=2 R0_changes=0")


@pytest.mark.skipif(os.name == "nt", reason="POSIX deployment script")
def test_supervised_stop_during_health_poll_and_crash_on_restart(station):
    """A healthy server may receive TERM before the shell's next health poll."""
    import signal
    import urllib.request

    home = station.parent
    cfg = home / "config"
    cfg.mkdir()
    (cfg / "tcode.json").write_text("{}")
    harness = home / "instrument"
    harness.mkdir()
    # This is the Python-only CI job. The server can serve its checked-in UI.
    # Never let the development wrapper install dependencies into the checkout.
    npm = harness / "npm"
    npm.write_text("""#!/bin/sh
case "$*" in
  'install'|'run build') test -f ../tcode_agent/server/static/index.html ;;
  *) exit 1 ;;
esac
""")
    npm.chmod(0o700)
    (harness / "sitecustomize.py").write_text("""
import os, signal, sys
from pathlib import Path
if os.environ.get("TCODE_OWNER_FD"):
    if "tcode_agent.server.launcher" in sys.orig_argv:
        (Path.home() / "server-pid").write_text(str(os.getpid()))
        (Path.home() / "server-group").write_text(str(os.getpgrp()))
    if "-c" in sys.orig_argv and "urllib.request" in sys.orig_argv[sys.orig_argv.index("-c")+1]:
        (Path.home() / "poll").touch()
        # Queue TERM while Bash is waiting for a *failed* foreground command.
        # This fixes the interrupted status at 1 even on a fast machine.
        marker = Path.home() / "stop-in-poll"
        if marker.exists() and int(marker.read_text() or 0) == os.getppid() == os.getpgrp():
            os.kill(os.getpgrp(), signal.SIGTERM)
        os._exit(1)
""")
    env = {k: v for k, v in os.environ.items() if k in {"PATH", "HOME", "TMPDIR", "LANG", "USER"}
           or k.startswith("TCODE_")}
    env.update(
        PATH=str(harness) + os.pathsep + env["PATH"],
        PYTHON_BIN=sys.executable, PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1",
        PYTHONPATH=os.pathsep.join([str(harness), *[s for s in sys.path if s]]),
        TCODE_CONFIG_ROOT=str(cfg), TCODE_WORKER_LOG_DIR=str(station / "logs"),
        TCODE_TRACKER_API_TOKEN_FILE=str(station / "tmp/tracker.token"),
        TCODE_BOOTSTRAP_PASSWORD=secrets.token_urlsafe(24), TCODE_SITE_PROFILE="full",
        TCODE_ASYNC_WATCHER_ENABLED="0", TCODE_RESEARCH_ENABLED="false",
        TCODE_AUTH_REQUIRED="1", TCODE_SANDBOX_ENABLED="false",
        TCODE_USER_WORKDIRS_ROOT=str(station / "workdirs"),
    )
    client = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    pid_file = home / "server-pid"
    stop_in_poll = home / "stop-in-poll"
    for stop in ("clean", "failed-poll", "crash"):
        stop_in_poll.unlink(missing_ok=True)
        pid_file.unlink(missing_ok=True)
        (home / "poll").unlink(missing_ok=True)
        port = smoke._reserve_loopback_port()
        cmd = ["bash", "scripts/start_web.sh", "--workdir", str(station), "--port", str(port)]
        with (home / "web.log").open("w") as output:
            proc = subprocess.Popen(cmd, env=env, stdout=output, stderr=output,
                                    cwd=smoke.PROJECT_ROOT, start_new_session=True)
            try:
                for _ in range(1200):
                    if proc.poll() is not None:
                        pytest.fail(f"web supervisor exited {proc.returncode}")
                    if (home / "poll").exists() and pid_file.exists():
                        try:
                            with client.open(f"http://127.0.0.1:{port}/api/health", timeout=2) as res:
                                assert json.load(res)["maintenance"]["profile"] == "full"
                                break
                        except OSError:
                            pass
                    time.sleep(.1)
                else:
                    pytest.fail("web health timeout")
                pid = int(pid_file.read_text())
                assert os.getpgid(pid) == int((home / "server-group").read_text())
                assert os.getpgid(pid) != os.getpgrp()
                if stop == "crash":
                    os.kill(pid, signal.SIGKILL)
                elif stop == "failed-poll":
                    stop_in_poll.write_text(str(os.getpgid(pid)))
                else:
                    proc.terminate()
                result = proc.wait(35)
                print("web_supervisor", stop, "exit", result)
                assert (result != 0) == (stop == "crash")
                with pytest.raises(ProcessLookupError):
                    os.killpg(int((home / "server-group").read_text()), 0)
            finally:
                if proc.poll() is None:
                    smoke._stop_process_group(proc, timeout=12)
    before = _files(station)
    result = subprocess.run(cmd, env=env, cwd=smoke.PROJECT_ROOT, capture_output=True, timeout=30)
    assert result.returncode and b"unclean_shutdown" in result.stderr
    assert _files(station) == before


@pytest.mark.skipif(os.name == "nt", reason="POSIX deployment group")
def test_wrapper_leaving_background_child_cannot_publish_clean_exit(station):
    from tcode_agent.maintenance.deployment import supervise

    project = station.parent
    script = project / "scripts/start_web.sh"
    script.parent.mkdir()
    script.write_text("""#!/bin/bash
set -eu
(
  trap 'touch "$HOME/stopped"; exit 0' TERM
  touch "$HOME/started"
  for _ in {1..100}; do sleep .1; done
) &
while ! test -f "$HOME/started"; do sleep .05; done
exit 0
""")
    with pytest.raises(Blocked, match="deployment_interrupted"), runtime.running(station):
        supervise(project, SimpleNamespace(host="127.0.0.1", port=0))
    assert (project / "stopped").is_file()
    with pytest.raises(Blocked, match="unclean_shutdown"), runtime.running(station):
        pytest.fail("wrapper left child work behind")
