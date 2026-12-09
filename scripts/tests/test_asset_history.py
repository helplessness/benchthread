import sqlite3
from contextlib import closing

from tcode_agent.runtime import asset_history


def test_history_reads_closed_and_live_runs_while_writer_holds_lock(tmp_path, monkeypatch):
    root = tmp_path / "workspace #1"
    root.mkdir()
    report = root / "report.txt"
    report.write_text("first\n", encoding="utf-8")
    asset_history.begin(root, "session", "closed")
    report.write_text("second\n", encoding="utf-8")
    asset_history.finish(root, "closed")
    asset_history.begin(root, "session", "live")
    report.write_text("third\n", encoding="utf-8")

    connect = sqlite3.connect
    with closing(connect(asset_history._database_path(root))) as writer:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("UPDATE runs SET session = 'uncommitted' WHERE id = 'closed'")
        before_count = writer.execute("SELECT COUNT(*) FROM blobs").fetchone()[0]

        def connect_with_short_timeout(*args, **kwargs):
            kwargs["timeout"] = 0.05
            return connect(*args, **kwargs)

        monkeypatch.setattr(asset_history.sqlite3, "connect", connect_with_short_timeout)
        page = asset_history.list_runs(root, "session", offset=1, limit=1)
        assert page["total"] == 2 and [row["id"] for row in page["runs"]] == ["closed"]
        closed = asset_history.history(root, "closed", "report.txt")
        assert not closed["live"] and "-first\n+second" in closed["diff"]
        live = asset_history.history(root, "live", "report.txt")
        assert live["live"] and "-second\n+third" in live["diff"]
        assert writer.execute("SELECT COUNT(*) FROM blobs").fetchone()[0] == before_count
        writer.rollback()

    asset_history.finish(root, "live")
    report.write_text("fourth\n", encoding="utf-8")
    archived = asset_history.history(root, "live", "report.txt")
    assert not archived["live"] and archived["diff"] == live["diff"]


def test_live_preview_respects_blob_quota_without_persisting_content(tmp_path, monkeypatch):
    monkeypatch.setattr(asset_history, "MAX_STORE", 6)
    report = tmp_path / "report.txt"
    report.write_text("first\n", encoding="utf-8")
    asset_history.begin(tmp_path, "session", "fixture")
    report.write_text("second\n", encoding="utf-8")

    preview = asset_history.history(tmp_path, "fixture", "report.txt")

    assert "unavailable" in preview and "diff" not in preview
    with asset_history.connect(tmp_path, write=False) as db:
        assert db.execute("SELECT COUNT(*) FROM blobs").fetchone()[0] == 1
