"""P0-8/9/12/13. Entry points, owner loss and reservations on real files."""

from __future__ import annotations

import json
import os
import shutil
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
    "app": ("-m", "tcode_agent.server.app"),
    "run_server": (*PY, "scripts/run_server.py"),
    "cli": ("-m", "tcode_agent.cli"),
    "desktop": DESKTOP,
    "packaging": (*PY, "packaging/tcode_backend_entry.py"),
}
if os.name != "nt":
    CASES.update(
        web_sh=("bash", "scripts/start_web.sh"),
        desktop_sh=("bash", "scripts/start_desktop.sh"),
        backend_sh=("bash", "desktop/backend.sh"),
    )


@pytest.mark.skipif(os.name == "nt", reason="desktop negotiation uses fd 3")
@pytest.mark.parametrize("entry", [(*PY, *DESKTOP), CASES["packaging"]])
def test_occupied_desktop_root_reports_reason_before_log_creation(station, child, entry):
    station.mkdir()
    (station / "notes.txt").write_text("preserve this directory")
    registry = station.parent / "registry"
    registry.mkdir(mode=0o700)
    env = {
        "TCODE_DESKTOP_NEGOTIATE": "1", "TCODE_DESKTOP_RUNTIME": str(station),
        "TCODE_HOST_REGISTRY": str(registry), "TCODE_DESKTOP_ENV_FILE": os.devnull,
    }
    before = _files(station)
    result = child("bash", "-c", 'exec 3>&1; exec "$@"', "desktop", *entry, env=env, expect=None)
    assert result.returncode != 0 and _files(station) == before
    assert result.stdout.strip(), result.stderr[-520:]
    assert json.loads(result.stdout) == {"type": "blocked", "reason": "desktop_empty_root_required"}


@pytest.mark.parametrize("entry", CASES)
def test_r0_real_entry_no_writes_children_or_network(station, child, monkeypatch, entry):
    observe = arm(station)
    desktop = entry in ("desktop", "desktop_sh", "backend_sh", "packaging")
    for name, value in {
        "TCODE_DESKTOP_RUNTIME": station, "TCODE_DESKTOP_TEST_INSTANCE": "1",
        "TCODE_CONFIG_ROOT": station / "config", "TCODE_DESKTOP_PYTHON": sys.executable,
    }.items():
        monkeypatch.setenv(name, str(value))
    if entry == "web_sh":
        monkeypatch.setenv("TCODE_TRACKER_API_TOKEN_FILE", str(station / "tmp/token"))
        monkeypatch.setenv("TCODE_WORKER_LOG_DIR", str(station / "logs"))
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
    if entry == "desktop_sh":
        # This is the development dependency/build wrapper. Actual desktop
        # restarts are checked through its backend and the Electron smoke run.
        return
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


@pytest.mark.parametrize("entry", [
    ("-m", "tcode_agent.runtime.bridge_worker"),
    (*PY, "scripts/shared_tracker_bridge_worker.py"),
    (*PY, "scripts/shared_tracker_symphony_sidecar.py"),
])
def test_worker_cannot_claim_without_live_supervisor(station, child, entry):
    observer = arm(station)
    with Control(station).hold(create=True) as c:
        capture(c, freeze=True)
    before = _files(station.parent)
    result = child(*entry, expect=1, observe=observer)
    assert "supervisor_required" in result.stderr
    verify_trace(result)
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


@pytest.mark.parametrize("which", ["guard", "approval", "old", "torn", "identity", "path", "new", "lock"])
def test_control_missing_changed_or_stale_denies_default_start(station, which):
    with Control(station).hold(create=True) as c:
        previous = c.db.read_bytes()
        (station / "before").write_text("kept")
        capture(c, freeze=True)
    if which == "guard":
        c.db.unlink()
    elif which == "approval":
        c.approval.unlink()
    elif which == "old":
        c.db.write_bytes(previous)
    elif which == "torn":
        c.db.write_bytes(c.db.read_bytes()[:-4])
    elif which == "identity":
        station.rename(station.parent / "original")
        station.mkdir()
    elif which == "path":
        station.rename(station.parent / "original")
    elif which == "new":
        c.approval.unlink()
        shutil.rmtree(c.directory)
        (station / ".tcode").mkdir()
        (station / ".tcode/auth.sqlite").touch()
    else:
        c.lock.unlink()
    before = _files(station.parent)
    with pytest.raises(Blocked), runtime.running(station):
        pytest.fail("replacement authority")
    assert before == _files(station.parent)


def test_initialization_interruption_and_inspection_are_not_authority(station, monkeypatch):
    create = Control._publish
    def interrupt(self, targets, physical):
        create(self, targets, physical)
        if physical is None:
            raise InterruptedError()
    with monkeypatch.context() as patch:
        patch.setattr(Control, "_publish", interrupt)
        with pytest.raises(InterruptedError), runtime.running(station):
            pytest.fail("ready before enrollment")
    assert not station.exists()
    with pytest.raises(Blocked), runtime.running(station):
        pytest.fail("new enrollment after interruption")
    # The restriction does not spill across independent workspaces.
    other = station.parent / "other"
    with runtime.running(other) as c:
        identity = c.state["instance_id"]
    with Control(other).hold(inspect_only=True) as c:
        assert c.state["instance_id"] == identity
        with pytest.raises(Blocked, match="owner_required"):
            c.change(mode="R0", admission="closed")


@pytest.mark.parametrize("key", [
    "TCODE_CONFIG_ROOT", "TCODE_USER_WORKDIRS_ROOT", "TCODE_AGENT_GATEWAY_DB",
    "TCODE_WORKSPACE_STATE_DB", "TCODE_SANDBOX_RUNTIME_STATE_FILE",
    "TCODE_SANDBOX_RUNNER_STATE_FILE", "TCODE_JOB_PROTOCOL_STATE_DIR",
    "TCODE_TRACKER_API_TOKEN_FILE", "TCODE_WORKER_LOG_DIR", "TCODE_PROCESS_REGISTRY_FILE",
    "TCODE_RESEARCH_STORE_ROOT", "TCODE_WIKI_SHARES_DB", "TCODE_ONTOLOGY_PRIVATE_ROOT",
    "TCODE_MCP_CONFIG", "TCODE_ENV_FILE", "TCODE_SHARED_TRACKER_DB_PATH", "TMPDIR",
])
def test_reservation_collision_before_first_business_write(key, station, monkeypatch):
    base = station.parent
    registry = base / "registry"
    registry.mkdir(mode=0o700)
    monkeypatch.setenv("TCODE_HOST_REGISTRY", str(registry))
    shared = base / "external"
    shared.mkdir()
    alias = base / "alias"
    alias.symlink_to(shared, target_is_directory=True)
    target = "new.sqlite" if key != "TMPDIR" else "temp"
    monkeypatch.setenv(key, str(shared / target))
    with Control(station).hold(create=True) as c:
        assert c.state["admission"] == "normal"
    if key != "TMPDIR":
        monkeypatch.setenv("TMPDIR", str(base / "other-tmp"))
    other = base / "other"
    other_target = "other.sqlite" if key == "TCODE_SHARED_TRACKER_DB_PATH" else target
    monkeypatch.setenv(key, str(alias / other_target))
    with pytest.raises(Blocked, match="reservation_conflict"), Control(other).hold(create=True):
        pytest.fail("conflicting second instance admitted")
    assert not other.exists() and not list(shared.iterdir())


def test_root_alias_own_child_and_stale_descriptor(station, child):
    if os.name == "nt":
        with pytest.raises(Blocked), runtime.running(station, worker=True):
            pytest.fail("unsupported handoff")
        return
    with runtime.running(station) as current:
        script = """
import os
from tcode_agent.maintenance.runtime import running, verify_epoch
with running(os.environ["TCODE_WORKDIR"],worker=True) as current:
    verify_epoch(current.state["dispatch_epoch"])
    print("owned")
"""
        options = runtime.child_options({})
        assert child(code=script, **options).stdout.strip() == "owned"
        alias = station.parent / "alias"
        alias.symlink_to(station, target_is_directory=True)
        with pytest.raises(Blocked, match="owner_busy"), Control(alias).hold(create=True):
            pytest.fail("alias admitted")
        with pytest.raises(Blocked, match="reservation_conflict"), Control(station / "nested").hold(create=True):
            pytest.fail("nested root admitted")
    with current.lock.open("rb") as f:
        failed = child(code=script, env={"TCODE_OWNER_FD": str(f.fileno())},
                       pass_fds=(f.fileno(),), expect=1)
    assert "lease_released" in failed.stderr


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


def test_deployment_preflight_is_advisory_and_never_initializes(station, child):
    args = ["-m", "tcode_agent.maintenance", "preflight", "--entry", "direct",
            "--workdir", str(station)]
    before = _files(station.parent)
    assert json.loads(child(*args).stdout) == {"registered": False, "available": True}
    assert before == _files(station.parent)
    with runtime.running(station):
        assert "owner_busy" in child(*args, expect=2).stderr
    before = _files(station.parent)
    assert json.loads(child(*args).stdout)["registered"]
    assert before == _files(station.parent)
    with Control(station).hold() as owner:
        capture(owner, freeze=True)
    assert "maintenance_active" in child(*args, expect=2).stderr


def test_control_backup_is_bound_to_current_independent_upper_bound(station, child):
    backup = station.parent / "external"
    backup.mkdir(mode=0o700)
    old, current = backup / "old", backup / "current"
    with Control(station).hold(create=True) as c:
        (station / "marker").write_text("preserve")
        c.export_control(old)
        private = station / "output"
        private.mkdir(mode=0o700)
        with pytest.raises(Blocked, match="invalid_control_backup"):
            c.export_control(private / "forbidden")
        frozen = capture(c, freeze=True)
        status = c.status()
    args = ["--workdir", str(station), "--entry", "direct", "--control-file"]
    child("-m", "tcode_agent.maintenance", "backup-control", *args, str(current))
    with pytest.raises(Blocked):
        Control(station).recover_control(current)
    before = _files(station)
    c.db.unlink()
    with pytest.raises(Blocked, match="control_mismatch"):
        Control(station).recover_control(old)
    assert not c.db.exists()
    actual = child("-m", "tcode_agent.maintenance", "restore-control", *args, str(current))
    assert json.loads(actual.stdout) == status
    assert before == _files(station)
    with Control(station).hold() as owner:
        assert owner.state["snapshot_ref"] == frozen
        assert owner.state["mode"] == "R0"
        with pytest.raises(Blocked, match="maintenance_active"):
            owner.require_normal()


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


@pytest.mark.skipif(os.name == "nt", reason="POSIX read-only bind mount")
def test_only_read_only_host_configuration_can_have_foreign_uid(station, monkeypatch):
    from types import SimpleNamespace
    from tcode_agent.maintenance import paths

    config = station.parent / "config"
    config.mkdir()
    mcp = config / "mcp.json"
    mcp.write_text("{}")
    monkeypatch.setenv("TCODE_CONFIG_ROOT", str(config))
    monkeypatch.setenv("TCODE_MCP_CONFIG", str(mcp))
    monkeypatch.setattr(paths, "uid", lambda: -1)
    monkeypatch.setattr(os, "statvfs", lambda path: SimpleNamespace(f_flag=0))
    with pytest.raises(Blocked, match="wrong_owner"):
        paths.targets(station)
    monkeypatch.setattr(os, "statvfs", lambda path: SimpleNamespace(f_flag=os.ST_RDONLY))
    assert paths.targets(station)["TCODE_MCP_CONFIG"] == mcp
    monkeypatch.setenv("TCODE_WORKER_LOG_DIR", str(config))
    with pytest.raises(Blocked, match="wrong_owner"):
        paths.targets(station)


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
