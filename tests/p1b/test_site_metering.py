"""Station receipt recovery, with only the outbound provider boundary replaced."""
from contextlib import contextmanager
import json
import sqlite3
from types import SimpleNamespace

import pytest

from tcode_agent.server import site_metering as meter


def decision(rid="hold"):
    return SimpleNamespace(reservation=dict(reservation_id=rid, request_digest="digest"),
                           grant=SimpleNamespace(issuer="issuer", audience="station"))


@pytest.fixture
def store(tmp_path, monkeypatch):
    path = tmp_path / "site.sqlite3"

    @contextmanager
    def open_db(*, write=False):
        db = sqlite3.connect(path, timeout=0.2)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            with db:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield db
        finally:
            db.close()

    monkeypatch.setattr(meter, "model_store", open_db)
    monkeypatch.setattr(meter, "site", lambda: SimpleNamespace(instance="station"))
    monkeypatch.setenv("TCODE_SITE_TEST_CREDITS", "1")
    monkeypatch.setenv("TCODE_SITE_RESOURCE_POLICY", "separate")
    return open_db


def messages(store):
    with store() as db:
        return [(row["operation"], json.loads(row["body"]), row["sent"])
                for row in db.execute("SELECT * FROM site_credit_outbox ORDER BY seq")]


@pytest.mark.parametrize("started", [True, False])
def test_restart_never_replays_a_model_or_guesses_its_usage(store, started):
    key = meter.model_execution(("tenant", "user", "message"))
    assert key != meter.model_execution(("other", "user", "message"))
    with store(write=True) as db:
        meter.bind(db, decision(), key, run="old")
        db.execute("UPDATE site_credit_links SET approved=1,started=?", (int(started),))
    meter.recover_models("old")
    assert len(messages(store)) == 1
    meter.recover_models("fresh")
    meter.recover_models("fresh")
    (_, _, _), (op, payload, sent) = messages(store)
    assert not sent and payload["execution_id"] == key
    if started:
        assert op == "model.completed" and payload["resource_usage_status"] == "unknown"
        assert payload["metrics"] == {"executions": None}
    else:
        assert op == "release" and payload["reason"] == "confirmed_unstarted"
