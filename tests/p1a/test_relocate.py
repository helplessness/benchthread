"""K10. Exercises the real maintenance command. Use only temporary, private roots."""
import json
import os
import subprocess
import sys

import pytest

from tcode_agent.desktop_scope import scope
from tcode_agent.maintenance.guard import Control
from tcode_agent.maintenance.paths import Blocked
from tcode_agent.maintenance.relocate import move
from tcode_agent.maintenance.snapshot import _files, capture, verified
from tcode_agent.server import workdirs
from tcode_agent.session import SessionEventStore, SessionSQLiteStore as Store
from tcode_agent.session.manager import SessionManager
from test_drafts import change, read, page


def migrate(old, new, expected=""):
    command = [sys.executable, "-B", "-m", "tcode_agent.maintenance", "move-desktop",
               "--entry", "desktop", "--workdir", str(old), "--destination", str(new),
               "--reviewer", "local-owner-K10"]
    result = subprocess.run(command, env=dict(os.environ), capture_output=True, text=True, timeout=45)
    if expected:
        assert result.returncode == 2 and json.loads(result.stderr.strip().splitlines()[-1])["reason_code"] == expected, result.stderr
    else:
        assert result.returncode == 0, result.stderr
        data = json.loads(result.stdout)
        assert data["admission"] == "normal"
        return data


def seed(root, actor, sid="session"):
    directory = root / "workdirs" / actor.tenant_id / actor.user_id / actor.workspace_id
    owner = dict(tenant_id=actor.tenant_id, user_id=actor.user_id, workspace_id=actor.workspace_id)
    row = dict(id=sid, workdir=str(directory), title="offline", messages=[], **owner,
               metadata={"config_snapshot_workdir": str(directory), "workspace_generation": 1})
    SessionEventStore.record_snapshot(sid, snapshot=row, owner=owner, workdir=str(root))
    Store.upsert(row, str(root))
    request = page(actor)
    change(request, read(request, actor.workspace_id, sid=sid), "save", text="text " + sid)
    return directory


def test_offline_move_with_drafts_and_events(home, desktop, monkeypatch):
    target = home / "new volume"
    with desktop() as (root, actor, control):
        path = seed(root, actor)
        reference = scope(path)
        migrate(root, target, "owner_busy")
        control.change(action=("case", "block", "revoke", "confirmed", "k10"))
    with Control(root).hold() as held:
        s0 = capture(held, freeze=False)
        sealed, _ = verified(held, s0)
        before = _files(sealed)
    with desktop() as (_, owner, _):
        assert actor == owner
        second = workdirs.WorkspaceContext(owner.tenant_id, owner.user_id, "second")
        workdirs.create_user_workdir(str(root), "second", tenant_id=owner.tenant_id, user_id=owner.user_id)
        seed(root, second, "later")
    original = _files(root)
    migrate(root, home, "move_invalid_target")
    report = migrate(root, target)
    assert report["snapshot"] != s0 and report["counts"]["sessions"] == 2
    assert _files(root) == original and before == _files(sealed)
    assert _files(target / ".tcode/session_events") == _files(root / ".tcode/session_events")
    with pytest.raises(Blocked):
        with desktop():
            pytest.fail("retired root acquired")
    with desktop(target.name) as (_, owner, moved):
        assert scope(target / path.relative_to(root)) == reference
        assert owner == actor
        assert moved.actions()[0]["kind"] == "revoke"
        monkeypatch.setattr(SessionManager, "_loaded", False)
        monkeypatch.setattr(SessionManager, "_sessions", {})
        SessionManager._load_from_disk()
        for name, sid in (("demo", "session"), ("second", "later")):
            session = SessionManager._sessions[sid]
            directory = target / "workdirs" / actor.tenant_id / actor.user_id / name
            assert session.workdir == session.metadata["config_snapshot_workdir"] == str(directory)
            assert read(page(owner), name, sid=sid)["text"] == "text " + sid
        print("K10", report["counts"], "S0 + 1 session, two drafts, original event bytes equal, active roots=1")


def test_interrupted_cutover_requires_same_receipt(home, desktop, monkeypatch):
    with desktop() as (root, owner, _):
        seed(root, owner)
    target = home / "moved"
    original = Control.change

    def fail(self, **kw):
        if self.root == target and kw.get("admission") == "normal":
            raise OSError("cutover")
        return original(self, **kw)

    with monkeypatch.context() as m:
        m.setattr(Control, "change", fail)
        with Control(root).hold() as owner, pytest.raises(OSError, match="cutover"):
            move(owner, target, "local-owner-K10")
    for path in (root, target):
        with Control(path).hold(inspect_only=True) as control, pytest.raises(Blocked):
            control.require_normal()
    with Control(root).hold() as owner, pytest.raises(Blocked, match="receipt"):
        move(owner, target, "other")
    migrate(root, target)
    print("interrupted takeover: both closed, different approval denied, original receipt resumed")
