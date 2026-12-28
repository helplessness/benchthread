"""P0-3/9/11/12. Faults touch synthetic operations and disposable copies only."""

from __future__ import annotations

import json
import os
import shutil
import signal
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path

import pytest

from tcode_agent.maintenance.guard import Control
from tcode_agent.maintenance.paths import Blocked, digest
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


@pytest.mark.parametrize("legacy", [False, True])
def test_release_directory_change_preserves_only_identical_installed_templates(station, monkeypatch, legacy):
    from tcode_agent.maintenance import snapshot

    key = "templates-installed"
    previous = station.parent / "version1/workflow/templates"
    current = station.parent / "version2/workflow/templates"
    for root in (previous, current):
        root.mkdir(parents=True)
        (root / "bundle.txt").write_text("bundle v1")
    external = station.parent / "business"
    external.mkdir()

    def bundle(root):
        monkeypatch.setattr(snapshot, "__file__", str(root.parents[1] / "maintenance/snapshot.py"))
        with pytest.raises(Blocked, match="invalid_backup_root"):
            snapshot.with_templates(station, {key: external})
        return snapshot.with_templates(station, {"external": external})

    with Control(station).hold(create=True) as control:
        old = capture(control, freeze=False, extra=bundle(previous))
        assert not inspect_snapshot(control, old)["issues"]
        if legacy:
            control.change(scope={"installed_templates": None})
        shutil.rmtree(previous.parent.parent)
        bad = bundle(current)
        (current / "bundle.txt").write_text("different")
        assert "source_root_changed" in inspect_snapshot(control, capture(
            control, freeze=False, extra=bad))["issues"]
        (current / "bundle.txt").write_text("bundle v1")
        other = station.parent / "new-store"
        other.mkdir()
        for altered in ({**bad, "external": other}, {"external": external},
                        {**bad, key: shutil.copytree(current, station.parent / "untrusted")}):
            assert "source_root_changed" in inspect_snapshot(control, capture(
                control, freeze=False, extra=altered))["issues"]
        new = capture(control, freeze=True, extra=bundle(current))
        assert not inspect_snapshot(control, new)["issues"]
        assert verified(control, old)[1]["sources"][key] == str(previous)
        assert verified(control, new)[1]["sources"][key] == str(current)
        restored = restore_copy(control, station.parent / "new-copy")
        assert (restored / key / "bundle.txt").read_text() == "bundle v1"


def test_e73_independent_record_and_stale_snapshot(station):
    counts = Counter()

    def external(key):
        counts[key] += 1
        return receipt(key)

    def forbid(_):
        pytest.fail("duplicate work")

    with Control(station).hold(create=True) as c:
        queue = station / "requests.json"
        queue.write_text(json.dumps(["A", "B"]))
        s0 = capture(c, freeze=False)
        # The execution counter and protected records survive an earlier queue.
        external("B")
        queue.write_text(json.dumps(["A", "B", "Q1", "Q2", "Q3", "Q4"]))
        for key in ("B", "Q2", "Q3", "Q4"):
            c.change(action=("user", key, "dispatch", "intent", digest([key, "accepted"])))
            if key != "B":
                external(key)
            if key in {"Q3", "Q4"}:
                c.change(action=("user", key, "dispatch", "confirmed", digest(receipt(key))))
        for key, kind in [("file4", "publish"), ("use4", "charge"), ("ticket", "consume"),
                          ("old-grant", "revoke"), ("old-file", "delete")]:
            change = ("user", key, kind, "confirmed", "fact")
            c.change(action=change)
            with pytest.raises(Blocked, match="action_conflict"):
                c.change(action=change)
        latest = freeze(c)
        before = _files(latest)
        early = restore_copy(c, station.parent / "early", s0)
        assert not inspect_snapshot(c, s0)["boundary_match"]
        assert json.loads((early / "data/requests.json").read_text()) == ["A", "B"]
        grant = approval(10, A="proven_unsent", B="uncertain", Q1="proven_unsent",
                         Q2="uncertain", Q3="completed", Q4="published", X="revoked", Y="expired")
        r = Recovery(c)
        with pytest.raises(Blocked, match="copy_mismatch"):
            r.acquire(early, **grant)
        r.acquire(latest, **grant)
        assert c.state["mode"] == "R3"
        with pytest.raises(Blocked, match="old_request_frozen"):
            r.release_once("A", current_authorization=True, execute=forbid)
        assert r.check_copy(latest) == r.check_copy(latest)
        assert accept(r) == "reserved"
        assert r.execute_probe("test-1", external) == "confirmed"
        r.open_chat(latest)
        with pytest.raises(Blocked, match="probe_expired"):
            accept(r)
        for key in ("B", "Q2", "Q3", "Q4", "X", "Y", "unknown"):
            with pytest.raises(Blocked, match="old_request_frozen"):
                r.release_once(key, current_authorization=True, execute=forbid)
        for key in ("A", "Q1"):
            with pytest.raises(Blocked, match="old_request_frozen"):
                r.release_once(key, current_authorization=False, execute=forbid)
            assert r.release_once(key, current_authorization=True, execute=external) == "confirmed"
            assert r.release_once(key, current_authorization=True, execute=forbid) == "lookup_only"
            if key == "A":
                assert counts["Q1"] == 0
        assert counts == {key: 1 for key in ("A", "B", "Q1", "Q2", "Q3", "Q4", "test-1")}
        assert before == _files(latest)
        assert c.scope["profile"] == "chat"
    with Control(station).hold() as c:
        with pytest.raises(Blocked, match="already_open"):
            Recovery(c).acquire(latest, **grant)
        last = {row["action_id"]: row["phase"] for row in c.actions()}
        assert last["B"] == last["Q2"] == "intent"
        assert last["file4"] == last["use4"] == last["ticket"] == "confirmed"


@pytest.mark.parametrize("reason", ["one_slot", "no_disk", "lost_headroom"])
def test_full_capacity_never_evicts_old_work(station, reason):
    with Control(station).hold(create=True) as c:
        copy = freeze(c)
        grant = approval(1 if reason == "one_slot" else 2)
        for _ in range(2):
            r = Recovery(c)
            r.acquire(copy, **grant)
            with pytest.raises(Blocked, match="capacity_unavailable"):
                accept(r, storage_available=reason != "no_disk",
                       additional_used=int(reason == "lost_headroom"))
            assert c.state["mode"] == "R0"
            assert c.actions() == []
        with pytest.raises(Blocked, match="probe_conflict"):
            Recovery(c).acquire(copy, **approval(3))
        with pytest.raises(Blocked, match="unconfirmed_outcome"):
            r.settle_frozen("old", receipt("old"))


def test_single_slot_reclaimed_only_against_original_settlement(station):
    with Control(station).hold(create=True) as c:
        copy = freeze(c)
        grant = approval(1, old="uncertain")
        r = Recovery(c)
        r.acquire(copy, **grant)
        with pytest.raises(Blocked, match="capacity_unavailable"):
            accept(r)
        for bad in ({}, receipt("other"), {**receipt("old"), "settled": False}):
            with pytest.raises(Blocked, match="unconfirmed_outcome"):
                r.settle_frozen("old", bad)
        assert r.settle_frozen("old", receipt("old")) == "confirmed"
        assert r.settle_frozen("old", receipt("old")) == "lookup_only"
        with pytest.raises(Blocked, match="receipt_conflict"):
            r.settle_frozen("old", {**receipt("old"), "execution_id": "other"})
        r.acquire(copy, **grant)
        assert accept(r) == "reserved"
    with Control(station).hold() as c:
        r = Recovery(c)
        r.acquire(copy, **grant)
        assert accept(r) == "reserved"
        assert r.execute_probe("test-1", receipt) == "confirmed"
        assert Counter((a["kind"], a["phase"]) for a in c.actions()) == {
            ("consume", "confirmed"): 1, ("accept", "confirmed"): 1,
            ("dispatch", "intent"): 1, ("dispatch", "confirmed"): 1,
        }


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


@pytest.mark.parametrize("at", ["off", "freeze", "r3", "reserved", "dispatched", "decided", "released"])
def test_actual_abrupt_exit_barriers(station, child, at):
    # The witness is outside both data and control copies and never replayed.
    witness = station.parent / "witness"
    with Control(station).hold(create=True) as c:
        original = c.approval.read_bytes()
    child(at, code="""
import os, signal, sys
from pathlib import Path
from tcode_agent.maintenance.guard import Control
from tcode_agent.maintenance.recovery import Recovery
from tcode_agent.maintenance import snapshot

def cut(label):
    if label == sys.argv[1]:
        os.kill(os.getpid(), signal.SIGKILL) if os.name != "nt" else os._exit(137)

with Control(os.environ['TCODE_WORKDIR']).hold() as c:
    if sys.argv[1] == "off":
        snapshot._copy = lambda *a: cut("off")
    snapshot.capture(c, freeze=True)
    cut("freeze")
    copy = snapshot.restore_copy(c, c.root.parent / "copy")
    r = Recovery(c)
    r.acquire(copy, probe="test-1", subject="operator", reviewer="supervisor",
              limit=2, frozen={"old":"proven_unsent"})
    cut("r3")
    r.accept_probe(request_id="test-1", subject="operator", payload={"amount":1}, storage_available=True)
    cut("reserved")
    def dispatch(key):
        with (c.root.parent / "witness").open("a") as f:
            f.write(key + "\\n")
            f.flush()
            os.fsync(f.fileno())
        cut("dispatched")
        return {"id":key, "settled":True, "terminal":True, "execution_id":"exec-" + key}
    r.execute_probe("test-1", dispatch)
    cut("decided")
    r.open_chat(copy)
    r.release_once("old", current_authorization=True, execute=dispatch)
    cut("released")
""", expect=-signal.SIGKILL if os.name != "nt" else 137)
    with Control(station).hold() as c:
        assert original != c.approval.read_bytes()
        if at == "released":
            assert c.scope["profile"] == "chat"
            assert witness.read_text().splitlines() == ["test-1", "old"]
            with pytest.raises(Blocked, match="already_open"):
                Recovery(c).acquire(station.parent / "copy", **approval())
            return
        with pytest.raises(Blocked, match="maintenance_active"):
            c.require_normal()
        if at in {"off", "freeze"}:
            assert c.state["mode"] == ("OFF" if at == "off" else "R0")
            return
        r = Recovery(c)
        copy = station.parent / "copy"
        r.acquire(copy, **approval())
        if at in {"decided", "dispatched"}:
            assert accept(r) == "lookup_only"
            assert witness.read_text().splitlines() == ["test-1"]
            assert r.confirm_probe("test-1", receipt("test-1")) == "confirmed"
        else:
            assert not witness.exists()
            assert accept(r) == "reserved"
            assert r.execute_probe("test-1", receipt) == "confirmed"
        assert len([a for a in c.actions() if a["kind"] == "accept"]) == 1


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


def test_restore_refuses_another_reserved_station_without_writing_it(station):
    foreign = station.parent / "other"
    with Control(foreign).hold(create=True):
        (foreign / "marker").write_text("unchanged")
    before = _files(foreign)
    with Control(station).hold(create=True) as c:
        capture(c, freeze=True)
        with pytest.raises(Blocked, match="invalid_control_backup"):
            restore_copy(c, foreign / "copy")
    assert before == _files(foreign)
