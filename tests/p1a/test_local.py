from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi import HTTPException

from tcode_agent.maintenance.guard import Control
from tcode_agent.maintenance.paths import Blocked
from tcode_agent.server import desktop_identity, project_files, project_roots
from tcode_agent.server.auth import CurrentUserContext
from tcode_agent.server.desktop_launcher import DesktopGate, configure_environment


def fingerprint(root):
    return {str(p.relative_to(root)): (p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest())
            for p in root.rglob("*") if p.is_file()}


def test_new_repeat_and_other_root(home, desktop):
    with desktop() as (root, owner, control):
        assert owner.user_id.endswith(control.state["instance_id"])
        instance = control.state["instance_id"]
        assert control.state["dispatch_epoch"] == 1
    with desktop() as (_, reopened, second):
        assert reopened == owner
        assert second.state["instance_id"] == instance and second.state["dispatch_epoch"] == 2
    with desktop("other") as (_, foreign, other):
        assert foreign.user_id != owner.user_id and foreign.workspace_id == owner.workspace_id
        assert other.state["dispatch_epoch"] == 1
    print("stable identity, 2 launches, 2 distinct owners")


@pytest.mark.parametrize("kind", ["unknown", "missing", "wrong-db", "corrupt", "legacy", "wrong-owner", "link"])
def test_no_automatic_claim(home, desktop, kind):
    root = home / "instance"
    if kind in {"unknown", "legacy"}:
        root.mkdir()
        path = root / ("config" if kind == "unknown" else ".tcode")
        path.mkdir()
        (path / "auth.sqlite").write_bytes(b"previous data")
    else:
        with desktop() as (_, owner, control):
            pass
        db = root / ".tcode/auth.sqlite"
        if kind == "missing":
            db.unlink()
        elif kind == "corrupt":
            db.write_bytes(b"corrupt")
        elif kind == "wrong-owner":
            with sqlite3.connect(db) as connection:
                connection.execute("UPDATE desktop_identity SET uid=-9")
            connection.close()
        else:
            with desktop("other") as (other, _, _):
                pass
            foreign = other / ".tcode/workspaces.sqlite3"
            if kind == "wrong-db":
                os.environ["TCODE_WORKSPACE_STATE_DB"] = str(foreign)
            else:
                db.unlink()
                db.symlink_to(foreign)
    before = fingerprint(root)
    with pytest.raises(Blocked):
        with desktop():
            pytest.fail("untrusted root admitted")
    assert fingerprint(root) == before


@pytest.mark.parametrize("point", ["before-rename", "after-rename", "after-confirm", "before-port"])
def test_killed_while_initializing(home, desktop, point):
    root = home / "instance"
    code = """
import os, signal, sys
from contextlib import ExitStack
from pathlib import Path
from tcode_agent.server import desktop_identity as ident, desktop_launcher as launcher
from tcode_agent.maintenance.runtime import running
root=Path(sys.argv[1])
point=sys.argv[2]
launcher.configure_environment(root.parent, root, None)
def die():
    os.kill(os.getpid(), signal.SIGKILL)
rename = Path.rename
def hook(path, target):
    if path.name.startswith('.creating-'):
        if point == 'before-rename': die()
        rename(path,target)
        if point == 'after-rename': die()
    else: return rename(path, target)
Path.rename=hook
def prepare(owner, background):
    if point == 'after-confirm':
        ident.prepare(owner)
        die()
    launcher.bind_socket=lambda _: die()
    launcher._prepare(owner, background, ExitStack(), negotiate=False)
with running(root, desktop=prepare):
    raise AssertionError('past the expected interruption')
"""
    result = subprocess.run([sys.executable, "-B", "-c", code, str(root), point],
                            capture_output=True, env=dict(os.environ), timeout=25)
    assert result.returncode == -signal.SIGKILL, result.stderr[-500:]
    with Control(root).hold(inspect_only=True) as c:
        expected = c.state["instance_id"]
        assert c.state["dispatch_epoch"] == 0 and not c.scope["dirty"]
    assert not (root / "config").exists()
    assert not (root / ".tcode/desktop-port.json").exists()
    with desktop() as (_, user, c):
        assert user.user_id.endswith(expected)
        assert c.state["dispatch_epoch"] == 1
        assert len(list(root.rglob("auth.sqlite"))) == 1
        print(point, "SIGKILL -> same initialization, committed=1, epochs=0->1")


def test_physical_root_exclusion(home, desktop):
    with desktop() as (root, _, control):
        alias = home / "alias"
        alias.symlink_to(root, target_is_directory=True)
        before = fingerprint(root)
        result = subprocess.run([sys.executable, "-B", "-m", "tcode_agent.server.desktop_launcher"],
            cwd=Path(__file__).resolve().parents[2], env={**os.environ, "TCODE_DESKTOP_RUNTIME":str(alias)},
            text=True, capture_output=True, input="", timeout=15)
        assert result.returncode != 0 and "Blocked" in result.stderr
        assert fingerprint(root) == before and control.state["dispatch_epoch"] == 1
        assert desktop_identity.verify(control)
        print("second process refused before port and scheduler", result.stderr.splitlines()[-1])


def test_valid_and_denied_transport():
    principal = CurrentUserContext("local-a", "local", "")
    calls = []
    async def app(scope, receive, send):
        calls.append(scope.get("state", {}).get("current_user"))

    async def probe(*, gate="new", origin="http://127.0.0.1:8421", host="127.0.0.1:8421",
                    tracker="", path="/api/auth/me", ws=False, method="GET", extra=(), query=b""):
        seen = []
        async def send(message):
            seen.append(message)
        headers = [(b"host",host.encode()),(b"cookie",f"tcode_desktop_gate={gate}; tcode_auth_session=web".encode()),
                   (b"x-tracker-token",tracker.encode()), *extra]
        if origin:
            headers.append((b"origin",origin.encode()))
        n = len(calls)
        await DesktopGate(app,token="new",port=8421,tracker_token="job",local_user=principal)(
            {"type": "websocket" if ws else "http","method":method,"path":path,"headers":headers,"query_string":query}, None, send)
        return seen[0].get("status",seen[0].get("code")) if seen else (calls[n] if len(calls)>n else "missing")

    async def run():
        for opts in ({"gate":""},{"origin":"http://127.0.0.1:8422"},{"gate":"old"},{"host":"local:8421"},
                     {"gate":"", "tracker":"job"},{"extra":[(b"origin",b"https://other.test")]},
                     {"gate":"", "tracker":"bad","path":"/api/tracker/tasks"}):
            assert await probe(**opts) == 403
            assert await probe(**opts,ws=True) == 1008
        worker = dict(gate="", tracker="job", path="/api/tracker/tasks")
        assert await probe(**worker) is None
        assert await probe(**worker, query=b"workspace_id=demo&user_id=local-a&tenant_id=local") is None
        for key in (b"x-tenant-id", b"x-tcode-tenant-id", b"x-user-id", b"x-tcode-user-id"):
            assert await probe(**worker, extra=[(key, b"foreign")]) == 403
        for query in (b"user_id=foreign", b"tenant_id=other", b"user_id=foreign&user_id=local-a",
                      b"user_id=local-a&%75ser_id=other"):
            assert await probe(**worker, query=query) == 403
        assert await probe(method="POST",origin="") == 403
        assert await probe(ws=True,origin="") == 1008
        assert await probe() == await probe(ws=True) == principal
        for path in ("login","logout","password","desktop-password","desktop-accounts","local-workspace"):
            assert await probe(path="/api/auth/"+path,method="POST") == 404
        assert calls == [None, None, principal, principal]
        print("worker scope=tracker only, accepted local HTTP/WS=2, account mutations=0")
    asyncio.run(run())


def test_restore_cannot_resurrect_grants(home, desktop):
    roots = [home / k for k in ("first","next","remove")]
    for directory in roots:
        directory.mkdir()
        (directory / "data.txt").write_text(directory.name)
    with desktop() as (root, scope, ctrl):
        def current():
            return project_roots.inventory(root, scope)
        first = project_roots.attach(root, scope, str(roots[0]), "rw", primary=True)
        second, removed = [project_roots.attach(root, scope, str(x), "rw") for x in roots[1:]]
        assert current()["default_id"] == first["root_id"]
        old = root / ".tcode/workspaces.sqlite3"
        with sqlite3.connect(old) as source, sqlite3.connect(home / "previous") as target:
            source.backup(target)
        source.close()
        target.close()
        initial = current()["revision"]
        project_roots.update(root, scope, "primary", access="ro", expected_version=(1, initial))
        with pytest.raises(HTTPException):
            project_files.publish_bound(root, scope, first, "data.txt", b"stale")
        with pytest.raises(project_roots.ProjectRevisionConflict):
            project_roots.update(root, scope, "primary", access="rw", expected_version=(1, initial))
        project_roots.update(root, scope, second["root_id"], make_default=True)
        project_roots.unlink(root, scope, removed["root_id"])
        final = current()
        assert len(ctrl.actions()) == 6
    shutil.copyfile(home / "previous", old)
    with desktop() as (_, _, _):
        assert current() == final
        assert project_roots.resolve(current(), "data.txt")[0]["grant_id"] == second["grant_id"]
        with pytest.raises(HTTPException):
            project_roots.resolve(current(), "@project/data.txt", write=True)
        with pytest.raises(HTTPException):
            with project_files.opened(removed, "data.txt"):
                pytest.fail("old grant revived")
        assert (roots[0] / "data.txt").read_text() == "first"
        added = project_roots.attach(root, scope, str(roots[2]), "ro")
        assert added["grant_id"] != removed["grant_id"]
        roots[1].rename(home / "changed")
        roots[1].mkdir()
        assert not project_files.available(second)
        print("snapshot replay", initial, "->", final["revision"], "ro/default/unlink, rebind, replacement denied")


def test_confirmed_grant_when_workspace_commit_is_lost(home, desktop, monkeypatch):
    directory = home / "approved"
    directory.mkdir()
    with desktop() as (root, scope, control):
        grant = project_roots.attach(root, scope, str(directory), "rw", primary=True)
        current = project_roots.inventory(root, scope)["revision"]
        durable = control.change

        def lose_commit(**values):
            durable(**values)
            raise OSError("lost workspace commit")

        with monkeypatch.context() as patch:
            patch.setattr(control, "change", lose_commit)
            with pytest.raises(OSError, match="lost workspace commit"):
                project_roots.update(root, scope, "primary", access="ro")
        for read in (project_roots.list_roots, project_roots.inventory, project_files.binding,
                     project_files.project_names):
            with pytest.raises(HTTPException) as refused:
                read(root, scope)
            assert refused.value.status_code == 409
        with pytest.raises(HTTPException):
            project_files.publish_bound(root, scope, grant, "bad", b"stale")
        with pytest.raises(HTTPException):
            project_roots.update(root, scope, "primary", access="rw")
        assert not (directory / "bad").exists()
    for _ in range(2):
        with desktop() as (root, scope, control):
            data = project_roots.inventory(root, scope)
            assert data["revision"] == current + 1
            assert data["roots"][0]["access"] == "ro"
            with pytest.raises(HTTPException):
                project_roots.resolve(data, "@project/bad", write=True)
    print("confirmed grant before workspace failure: 4 reads and both writes refused, 2 restarts, ro once")


@pytest.mark.parametrize("journals", ["wal", "no-shm", "checkpoint"])
def test_offline_workspace_wal_readback(home, desktop, journals):
    from tcode_agent.maintenance.snapshot import capture, immutable, inspect_snapshot, restore_copy, verified

    with desktop() as (root, scope, _):
        pass
    relative = ".tcode/workspaces.sqlite3"
    path = root / relative
    change = """
import sqlite3, sys, os
db = sqlite3.connect(sys.argv[1])
assert db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
db.execute("PRAGMA wal_autocheckpoint=0")
assert db.execute("UPDATE workspace_states SET display_name='last-check' WHERE workspace_id=?",
                  (sys.argv[2],)).rowcount == 1
db.commit()
if sys.argv[3] == 'checkpoint':
    db.close()
os._exit(0)
"""
    subprocess.run([sys.executable, "-B", "-c", change, str(path), scope.workspace_id, journals],
                   check=True, timeout=15)
    if journals == "no-shm":
        Path(str(path) + "-shm").unlink()
    before = fingerprint(root)
    assert (relative + "-wal" in before) == (journals != "checkpoint")
    if journals != "checkpoint":
        with pytest.raises(Blocked, match="database_not_sealed"):
            with immutable(path):
                pytest.fail("raw WAL must not be opened as immutable")
    with Control(root).hold() as c:
        snapshot = capture(c, freeze=True)
        assert inspect_snapshot(c, snapshot)["boundary_match"]
        restored = restore_copy(c, home / "restored", snapshot)
        assert before == fingerprint(root)
        copied = fingerprint(restored)
        for _ in range(2):
            with immutable(restored / "data" / relative) as copy:
                assert copy.execute("SELECT display_name FROM workspace_states").fetchone()[0] == "last-check"
                with pytest.raises(sqlite3.OperationalError):
                    copy.execute("DELETE FROM workspace_states")
        assert copied == fingerprint(restored)
        sealed, _ = verified(c, snapshot)
        if journals == "checkpoint":
            (sealed / "data" / relative).write_bytes(b"bad copy")
        else:
            (sealed.parent / "raw/data" / (relative + "-wal")).unlink()
        with pytest.raises(Blocked):
            inspect_snapshot(c, snapshot)
        assert before == fingerprint(root)
        print("F08", journals, "last commit seen twice, source and R0 changes=0, damaged copy denied")


def test_service_configuration_keeps_model_and_login_out_of_transfers(home, monkeypatch):
    from tcode_agent.artifact_transport import _artifact_endpoint, ArtifactMaterializationError
    from tcode_agent.config import options
    from tcode_agent.maintenance.deployment import environment
    from tcode_agent.server.desktop_config import artifact_configuration

    config = home / 'desktop.env'
    config.write_text(
        'TCODE_DESKTOP_ARTIFACT_SERVICE_URL=https://fixture.invalid\n'
        'TCODE_ARTIFACT_UPLOAD_ACCESS={"lab":{"local":["id"]}}\n'
        'ARTIFACT_A_TOKEN=test-only-a\n'
        'TMCP_SERVICE_API_TOKEN=test-only-default\n'
        'TCODE_GROQ_API_KEY=test-only-voice\n'
        'TCODE_PLUGIN_TOKEN_LAB=test-only-plugin\n'
        'TCODE_BOOTSTRAP_PASSWORD=test-only-login\n'
        'TCODE_DESKTOP_MODEL_A_KEY=test-only-model\n')
    monkeypatch.delenv('TCODE_DESKTOP_TEST_INSTANCE')
    monkeypatch.setenv('TCODE_DESKTOP_ENV_FILE', str(config))
    monkeypatch.setenv('TCODE_DESKTOP_MANAGED', '1')
    monkeypatch.setenv('TCODE_DESKTOP_PAUSE_REMOTE_SERVICES', '0')
    for key in ('TMCP_ARTIFACT_API_TOKEN', 'TMCP_ARTIFACT_SERVICES', 'TMCP_ARTIFACT_SERVICE_ID',
                'TMCP_ARTIFACT_TARGET_SERVICES'):
        monkeypatch.delenv(key, raising=False)
    environment(home, desktop=True)
    assert json.loads(os.environ["TCODE_ARTIFACT_UPLOAD_ACCESS"]) == {"lab":{"local":["id"]}}
    assert not any(v.startswith("test-only-") for v in os.environ.values())
    # Exercise the same file reader with an empty parent, including the
    # single-service fallback and a second explicitly mapped endpoint.
    channel = object.__new__(options.DesktopKeyChannel)
    channel.service_values = None
    channel.exchange = lambda _request: ""
    monkeypatch.setattr(options, "_channel", channel)
    public = artifact_configuration({})["artifact_services"]["default"]
    assert public["token_env"] == "TMCP_SERVICE_API_TOKEN" and "test-only-" not in str(public)
    monkeypatch.setenv("TMCP_ARTIFACT_SERVICE_URL", public["url"])
    assert _artifact_endpoint()[2] == {"X-Artifact-Token": "test-only-default"}
    assert options.service_credential("transcription", "TCODE_GROQ_API_KEY") == "test-only-voice"
    assert options.service_credential("plugin", "TCODE_PLUGIN_TOKEN_LAB") == "test-only-plugin"
    assert "TCODE_DESKTOP_MODEL_A_KEY" not in channel.service_values
    assert "TCODE_BOOTSTRAP_PASSWORD" not in channel.service_values
    for name in ("ARTIFACT_A_TOKEN", "TCODE_DESKTOP_MODEL_A_KEY", "TCODE_GROQ_API_KEY",
                 "TCODE_PLUGIN_TOKEN_LAB","TCODE_BOOTSTRAP_PASSWORD"):
        monkeypatch.setenv("TMCP_ARTIFACT_SERVICES",json.dumps({"lab":{**public, "token_env": name}}))
        if name == "ARTIFACT_A_TOKEN":
            assert _artifact_endpoint("lab")[2] == {"X-Artifact-Token":"test-only-a"}
        else:
            with pytest.raises(ArtifactMaterializationError):
                _artifact_endpoint("lab")
    monkeypatch.delenv("TCODE_DESKTOP_MANAGED")
    monkeypatch.setenv("WEB_ONLY", "test-only-web")
    assert options.service_credential("artifact","WEB_ONLY") == "test-only-web"
    print("legacy and named artifact, audio and plugin references resolved; 4 wrong-purpose transfers denied")
