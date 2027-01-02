"""P0-3/9/11/12. Faults touch synthetic operations and disposable copies only."""

from __future__ import annotations

import os
import sqlite3

import pytest

from tcode_agent.maintenance.guard import Control
from tcode_agent.maintenance.paths import Blocked
from tcode_agent.maintenance.recovery import Recovery
from tcode_agent.maintenance.snapshot import (
    _files, capture, immutable, inspect_snapshot, restore_copy, verified,
)


def freeze(control):
    token = capture(control, freeze=True)
    assert inspect_snapshot(control)["boundary_match"]
    return restore_copy(control, control.root.parent / token)


def approval(limit=2, **frozen):
    return dict(probe="test-1", subject="operator", limit=limit,
                frozen=frozen or {"old": "proven_unsent"}, reviewer="supervisor")


def accept(recovery, **changes):
    args = dict(request_id="test-1", subject="operator", payload={"amount": 1},
                storage_available=True)
    return recovery.accept_probe(**{**args, **changes})


def receipt(key):
    return {"id": key, "terminal": True, "settled": True, "execution_id": "exec-" + key}


def test_probe_no_replay_after_lost_reply_and_stale_owner(station, child):
    executions = []
    grant = approval()
    c = Control(station)
    with c.hold(create=True):
        copy = freeze(c)
        previous = Recovery(c)
        epoch = previous.acquire(copy, **grant)
        result = child(code="""
import os
from tcode_agent.maintenance.guard import Control
with Control(os.environ['TCODE_WORKDIR']).hold():
    raise AssertionError()
""", expect=1)
        assert "owner_busy" in result.stderr
        for wrong in (dict(subject="user"), dict(request_id="other")):
            with pytest.raises(Blocked, match="probe_not_authorized"):
                accept(previous, **wrong)
        assert accept(previous) == accept(previous) == "reserved"
        with pytest.raises(Blocked, match="request_conflict"):
            accept(previous, payload={"amount": 2})
    with c.hold():
        with pytest.raises(Blocked, match="stale_epoch"):
            accept(previous)
        r = Recovery(c)
        assert r.acquire(copy, **grant) > epoch
        with pytest.raises(Blocked, match="stale_epoch"):
            previous.execute_probe("test-1", receipt)
        assert accept(r) == "reserved"

        def lost(key):
            executions.append(key)
            raise ConnectionError()

        with pytest.raises(ConnectionError):
            r.execute_probe("test-1", lost)
        assert r.execute_probe("test-1", lost) == "lookup_only"
        assert executions == ["test-1"]
    with Control(station).hold() as reopened:
        r = Recovery(reopened)
        r.acquire(copy, **grant)
        assert accept(r) == "lookup_only"
        with pytest.raises(Blocked, match="review_required"):
            r.open_chat(copy)
        for bad in ({}, receipt("other"), {**receipt("test-1"), "settled": False}):
            with pytest.raises(Blocked, match="unconfirmed_outcome"):
                r.confirm_probe("test-1", bad)
        assert r.confirm_probe("test-1", receipt("test-1")) == "confirmed"
        with pytest.raises(Blocked, match="receipt_conflict"):
            r.confirm_probe("test-1", {**receipt("test-1"), "execution_id": "different"})
        (station / "changed").touch()
        with pytest.raises(Blocked, match="live_root_changed"):
            r.open_chat(copy)
        assert reopened.state["admission"] != "normal"


def test_wal_evidence_not_changed_and_lost_member_blocks_restore(station, child):
    with Control(station).hold(create=True) as c:
        child(code="""
import os, sqlite3
db = sqlite3.connect(os.path.join(os.environ["TCODE_WORKDIR"], "demo.sqlite"))
assert db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
db.execute("CREATE TABLE proof(value)")
db.execute("INSERT INTO proof VALUES('last commit')")
db.commit()
os._exit(24)
""", expect=24)
        start = _files(station)
        assert "demo.sqlite-wal" in start
        with pytest.raises(Blocked, match="database_not_sealed"):
            with immutable(station / "demo.sqlite"):
                pass
        copy = freeze(c)
        assert start == _files(station)
        original = _files(copy)
        for _ in range(2):
            with immutable(copy / "data/demo.sqlite") as db:
                assert db.execute("SELECT * FROM proof").fetchone()[0] == "last commit"
                with pytest.raises(sqlite3.OperationalError):
                    db.execute("DELETE FROM proof")
        assert original == _files(copy)
        with pytest.raises(Blocked, match="unsafe_restore_target"):
            restore_copy(c, station / "overwrite")
        sealed, _ = verified(c)
        (sealed.parent / "raw/data/demo.sqlite-wal").unlink()
        with pytest.raises(Blocked, match="snapshot_incomplete"):
            inspect_snapshot(c)
        assert start == _files(station)


@pytest.mark.parametrize("item", ["file", "foreign", "manifest", "hardlink", "symlink", "orphan-log"])
def test_corrupt_or_foreign_recovery_input_never_opens(station, item):
    with Control(station).hold(create=True) as c:
        (station / "asset").write_bytes(b"test")
        if item in {"hardlink", "symlink", "orphan-log"}:
            if item == "hardlink":
                os.link(station / "asset", station / "linked")
            elif item == "symlink":
                (station / "linked").symlink_to(station / "asset")
            else:
                (station / "test.sqlite-wal").write_bytes(b"orphan")
            with pytest.raises(Blocked):
                capture(c, freeze=True)
            assert c.state["mode"] == "OFF"
            return
        copy = freeze(c)
        if item == "file":
            (copy / "data/asset").unlink()
        elif item == "foreign":
            with Control(station.parent / "foreign").hold(create=True) as foreign:
                copy = freeze(foreign)
        else:
            sealed, _ = verified(c)
            (sealed.parent / "manifest.json").write_text("{}")
        with pytest.raises(Blocked):
            Recovery(c).acquire(copy, **approval())
        assert c.state["mode"] == "R0"


def test_dispatch_evidence_wins_over_unsent_declaration_across_approvals(station):
    with Control(station).hold(create=True) as c:
        c.change(action=("first-owner", "B", "dispatch", "intent", "independent-record"))
        copy = freeze(c)
        r = Recovery(c)
        with pytest.raises(Blocked, match="prior_dispatch"):
            r.acquire(copy, **approval(3, B="proven_unsent"))
        r.acquire(copy, **approval(3, B="uncertain", A="proven_unsent"))
        accept(r)
        with pytest.raises(Blocked, match="recovery_in_progress"):
            capture(c, freeze=True)
        r.execute_probe("test-1", receipt)
        r.open_chat(copy)
        with pytest.raises(Blocked, match="old_request_frozen"):
            r.release_once("A", current_authorization="false", execute=receipt)
        r.release_once("A", current_authorization=True, execute=receipt)
        again = freeze(c)
        with pytest.raises(Blocked, match="prior_dispatch"):
            Recovery(c).acquire(again, **{**approval(3, A="proven_unsent"), "subject": "another"})
