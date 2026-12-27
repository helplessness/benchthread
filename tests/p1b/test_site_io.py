"""Deterministic back-pressure and live-read checks for a shared workbench."""
import asyncio
import io
import logging
import sqlite3
import threading
from types import SimpleNamespace


def test_only_named_web_access_logging_is_deferred(monkeypatch):
    from tcode_agent.server import _shared, server_discovery
    from tcode_agent.server.access_log import SiteAccessHandler

    monkeypatch.setattr(server_discovery, "configured", lambda: False)
    ordinary = _shared.uvicorn_log_config()["handlers"]["access"]
    assert ordinary["class"] == "logging.StreamHandler"
    monkeypatch.setattr(server_discovery, "configured", lambda: True)
    config = _shared.uvicorn_log_config()
    handler = config["handlers"]["access"]
    assert handler["()"] is SiteAccessHandler and "class" not in handler
    assert handler["filters"] == ordinary["filters"]
    assert config["handlers"]["default"]["class"] == "logging.StreamHandler"
    assert _shared.uvicorn_log_config(desktop=True)["handlers"]["access"]["class"] == ordinary["class"]


def test_slow_log_preserves_order_bounds_backlog_and_reports_overflow():
    from tcode_agent.server.access_log import SiteAccessHandler

    writing, release = threading.Event(), threading.Event()
    main = threading.get_ident()

    class Stream(io.StringIO):
        def write(self, value):
            assert threading.get_ident() != main
            writing.set()
            assert release.wait(5)
            return super().write(value)

    stream = Stream()
    handler = SiteAccessHandler(stream, capacity=2)
    handler.setFormatter(logging.Formatter("ok %(message)s"))
    try:
        for i in range(6):
            record = logging.LogRecord("uvicorn.access", 20, __file__, 0, "entry %s", (i,), None)
            handler.handle(record)
            if not i:
                assert writing.wait(3)
        assert stream.getvalue() == ""
    finally:
        release.set()
        handler.close()
    handler.close()
    lines = stream.getvalue().splitlines()
    assert [s for s in lines if s.startswith("ok ")] == ["ok entry 0", "ok entry 1", "ok entry 2"]
    assert any("dropped=3" in s for s in lines)


def test_notification_page_uses_one_live_read_and_keys_by_session(tmp_path, monkeypatch):
    from tcode_agent.session import notification_reads as reads
    from tcode_agent.runtime import async_completion as bell

    monkeypatch.setattr(reads.SessionSQLiteStore, "db_path", lambda: tmp_path / "sessions.sqlite")
    path = tmp_path / "notification-reads.sqlite"
    sessions = [SimpleNamespace(id=str(i), metadata={bell.ASYNC_COMPLETION_EVENTS_KEY: [
        {"id": "same", "src": str(i), "task_context": "not on wire"}]}) for i in range(630)]

    async def visible(*args, **kwargs):
        return sessions

    monkeypatch.setattr(bell, "_notification_sessions", visible)
    assert len(asyncio.run(bell.list_completion_events())) == len(sessions)
    assert not path.exists()
    reads.record_reads([("1", "same", "t1")])
    writer = sqlite3.connect(path)
    main, connections = threading.get_ident(), []
    connect = reads.connect

    def counted(name, **kw):
        connections.append((name, threading.get_ident()))
        return connect(name, **kw)

    try:
        writer.execute("pragma journal_mode=WAL")
        writer.execute("INSERT INTO reads VALUES ('602','same','t2')")
        writer.commit()
        monkeypatch.setattr(reads, "connect", counted)
        events = asyncio.run(bell.list_completion_events())
        assert len(connections) == 1 and "?mode=ro" in connections[0][0] and connections[0][1] != main
        assert len(events) == 630 and not any("task_context" in e for e in events)
        assert {e["src"]: e["read_at"] for e in events if e["read_at"]} == {"1":"t1", "602":"t2"}
        assert len(asyncio.run(bell.list_completion_events(unread_only=True))) == 628
        assert "read_at" not in sessions[1].metadata[bell.ASYNC_COMPLETION_EVENTS_KEY][0]
    finally:
        writer.close()


def test_board_and_workbench_validate_actor_off_loop(monkeypatch):
    from tcode_agent.server import site_identity, symphony_api, workbench
    from tcode_agent.server.compute import sessions

    main = threading.get_ident()
    actor = SimpleNamespace(device="", user=SimpleNamespace(tenant_id="t", user_id="u"))
    calls = []

    def check(name, result):
        def run(*args, **kwargs):
            assert threading.get_ident() != main
            calls.append(name)
            return result
        return run

    async def body():
        return b'{}'

    request = SimpleNamespace(headers={"content-type": "application/json"}, body=body)
    monkeypatch.setattr(symphony_api, "configured", lambda: True)
    monkeypatch.setattr(site_identity, "actor", check("board access", actor))
    monkeypatch.setattr(sessions, "board_issues", check("board", []))
    assert asyncio.run(symphony_api.list_symphony_local_issues(
        request, workspace_id="w", filter_session_ids="", after=0)) == []
    monkeypatch.setattr(workbench, "_access", check("request", actor))
    monkeypatch.setattr(workbench, "Command", SimpleNamespace(
        validate_python=lambda _: workbench.Jobs.model_construct(after=0, limit=3)))
    monkeypatch.setattr(sessions, "job_summaries", check("page", []))
    monkeypatch.setattr(workbench, "_identity", check("recheck", {}))
    assert asyncio.run(workbench.command(request)) == {"result": []}
    assert calls == ["board access", "board", "request", "page", "recheck"]
