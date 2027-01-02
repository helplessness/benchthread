"""P0-8/9/12/13. Entry points, owner loss and reservations on real files."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest

from tcode_agent.maintenance import runtime
from tcode_agent.maintenance.guard import Control
from tcode_agent.maintenance.paths import Blocked
from tcode_agent.maintenance.snapshot import _files, capture

# Audit from interpreter startup through atexit. Stderr is owned by the test,
# so this catches short-lived creates and deletes without writing the site.
OBSERVER = r"""
import atexit, os, sys
def track(name, args):
    if name == 'open':
        _, _, flags = args
        if not flags & (os.O_CREAT|os.O_WRONLY|os.O_RDWR|os.O_TRUNC|os.O_APPEND):
            return
    elif name == 'sqlite3.connect':
        if '?mode=ro&immutable=1' in str(args[0]):
            return
    elif name not in ('os.mkdir','os.remove','os.rename','os.rmdir','os.chmod','os.symlink',
                      'os.link','os.truncate','subprocess.Popen','os.fork','os.posix_spawn',
                      'socket.getaddrinfo','socket.bind','socket.connect','socket.sendto'):
        return
    os.write(2, ("P0-OBSERVED " + name + "\n").encode())
sys.addaudithook(track)
atexit.register(os.write, 2, b"P0-DONE\n")
os.write(2, b"P0-ARMED\n")
"""


def arm(station):
    directory = station.parent / "observer"
    directory.mkdir()
    (directory / "sitecustomize.py").write_text(OBSERVER)
    return directory


def verify_trace(result):
    assert result.stderr.count("P0-ARMED") == result.stderr.count("P0-DONE") == 1, result.stderr[-500:]
    assert "P0-OBSERVED" not in result.stderr, result.stderr[-1000:]


PY = (sys.executable, "-B")
WEB = ("-m", "tcode_agent.server.launcher")
DESKTOP = ("-m", "tcode_agent.server.desktop_launcher")
CASES = {
    "launcher": WEB,
    "cli": ("-m", "tcode_agent.cli"),
    "desktop": DESKTOP,
    "packaging": (*PY, "packaging/tcode_backend_entry.py"),
}


@pytest.mark.parametrize("entry", CASES)
def test_r0_real_entry_no_writes_children_or_network(station, child, monkeypatch, entry):
    observe = arm(station)
    desktop = entry in ("desktop", "packaging")
    for name, value in {
        "TCODE_DESKTOP_RUNTIME": station, "TCODE_DESKTOP_TEST_INSTANCE": "1",
        "TCODE_CONFIG_ROOT": station / "config", "TCODE_DESKTOP_PYTHON": sys.executable,
    }.items():
        monkeypatch.setenv(name, str(value))
    if desktop:
        from tcode_agent.server.desktop_launcher import configure_environment
        # The launcher sets process-wide paths and desktop mode. Only this
        # isolated child should inherit them, never the next Web/CLI test.
        monkeypatch.setattr(os, "environ", os.environ.copy())
        configure_environment(Path.cwd(), station, None)
    with Control(station).hold(create=True) as c:
        with sqlite3.connect(station / "sample.sqlite3") as db:
            db.execute("CREATE TABLE sample(value)")
            db.execute("INSERT INTO sample VALUES('sensitive')")
        db.close()
        token = capture(c, freeze=True)
    env = dict(PYTHON_BIN=sys.executable)
    args = CASES[entry]
    before = _files(station.parent)
    result = child(*args, "--maintenance-read-only", "--snapshot", token,
                   env=env, observe=observe)
    verify_trace(result)
    data = json.loads(result.stdout)
    assert (data["mode"], data["admission"], data["counts"]["databases"]) == ("R0", "closed", 1)
    assert "sensitive" not in result.stdout and str(station) not in result.stdout
    assert _files(station.parent) == before
    # The check must not repair a missing sealed database or create a new
    # station when the process supervisor points at an unavailable mount.
    for original in (c.directory / "snapshots" / token / "sealed/data/sample.sqlite3", station):
        held = original.with_name(original.name + ".unmounted")
        original.rename(held)
        try:
            before_fault = _files(station.parent)
            denied = child(*args, "--maintenance-read-only", "--snapshot", token,
                           env=env, expect=None, observe=observe)
            assert denied.returncode != 0 and "sensitive" not in denied.stdout
            verify_trace(denied)
            assert not original.exists() and _files(station.parent) == before_fault
        finally:
            held.rename(original)
    # The child has empty stdin. Use a valid CLI operation to reach admission.
    if entry == "cli":
        args = (*args, "--list-sessions")
    denied = child(*args, env=env, expect=None, observe=observe)
    assert denied.returncode != 0 and "maintenance_active" in denied.stderr
    verify_trace(denied)
    assert _files(station.parent) == before
    c.approval.unlink()
    before = _files(station.parent)
    denied = child(*args, env=env, expect=None, observe=observe)
    assert denied.returncode != 0 and "approval_missing" in denied.stderr
    verify_trace(denied)
    assert _files(station.parent) == before


def test_early_startup_interruption_and_restore_missing_owner(station, child):
    status = ("-m", "tcode_agent.maintenance", "status", "--entry", "direct", "--workdir", str(station))
    child(code="""
import os
from tcode_agent.maintenance.runtime import running
with running(os.environ["TCODE_WORKDIR"]):
    os._exit(33)
""", expect=33)
    before = _files(station.parent)
    result = child(*status, expect=2)
    assert not result.stdout
    assert json.loads(result.stderr) == {"reason_code": "unclean_shutdown", "admission": "closed"}
    assert _files(station.parent) == before
    with pytest.raises(Blocked, match="unclean_shutdown"), runtime.running(station):
        pytest.fail("restarted with no proof")
    with Control(station).hold() as c:
        assert c.scope["dirty"]
        capture(c, freeze=True)
        assert not c.scope["dirty"] and c.state["mode"] == "R0"
    frozen = json.loads(child(*status).stdout)
    assert (frozen["mode"], frozen["admission"]) == ("R0", "closed")
    with pytest.raises(Blocked, match="maintenance_active"), runtime.running(station):
        pytest.fail("restarted while frozen")


def test_existing_control_files_cannot_redirect_to_other_site(station):
    with Control(station).hold(create=True):
        (station / ".tcode").mkdir()
        linked = station / ".tcode/auth.sqlite"
        source = station.parent / "foreign"
        source.write_bytes(b"do not mutate")
        os.link(source, linked)
    with pytest.raises(Blocked, match="linked_control"), runtime.running(station):
        pytest.fail("hard-linked authentication database")
    assert source.read_bytes() == b"do not mutate"


def test_torn_control_publication_never_allows_older_backup(station, monkeypatch):
    backup = station.parent / "guard.backup"
    with Control(station).hold(create=True) as c:
        c.export_control(backup)
        def fail(*args):
            raise InterruptedError()
        monkeypatch.setattr(c, "_publish", fail)
        with pytest.raises(InterruptedError):
            c.change(mode="OFF", admission="closed")
        assert c.pending.is_file()
    c.db.unlink()
    with pytest.raises(Blocked, match="unconfirmed_control"):
        Control(station).recover_control(backup)
    assert not c.db.exists()


@pytest.mark.parametrize("managed", [True, False])
def test_tracker_worker_environment_isolation(tmp_path, monkeypatch, managed):
    from tcode_agent.runtime.tracker_worker import load_worker_env

    env = tmp_path / "web.env"
    env.write_text("TCODE_WORKDIR=/wrong-web-root\nTCODE_TEST_WEB_ONLY=loaded\n")
    monkeypatch.setattr(os, "environ", {
        "TCODE_DESKTOP_MANAGED": "1" if managed else "0",
        "TCODE_WORKDIR": str(tmp_path),
        "TCODE_ENV_FILE": str(env),
    })
    load_worker_env(tmp_path)
    assert os.environ["TCODE_WORKDIR"] == str(tmp_path)
    assert os.environ.get("TCODE_TEST_WEB_ONLY") == (None if managed else "loaded")


def test_desktop_model_credential_scope_and_config_forms(child):
    child(code="""
import os, sys, secrets, subprocess
from tcode_agent.config.options import set_desktop_keys, resolve_option_value
key = 'TCODE_DESKTOP_MODEL_TEST_KEY'
canary = secrets.token_urlsafe(31)
set_desktop_keys({key: canary}, reset=True)
for options in [{'apiKeyEnv':key}, {'apiKey':'$'+'{'+key+'}'}, {'api_key':'env:'+key}]:
    assert resolve_option_value(options, 'apiKey', 'api_key') == canary
assert not resolve_option_value({'baseURL':'env:'+key}, 'baseURL')
assert key not in os.environ
subprocess.run([sys.executable, '-B', '-c', 'import os;assert "TCODE_DESKTOP_MODEL_TEST_KEY" not in os.environ'], check=True)
set_desktop_keys({}, reset=True)
assert not resolve_option_value({'apiKeyEnv':key}, 'apiKey')
""")
