"""Manage explicitly enabled local stdio-to-HTTP services, one child group per binding."""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time

from ..runtime.sandbox.native_python import native_python_executable


_DEFAULT_PROXY = ["{python}", "-c", "from fastmcp.cli import app; app()"]


def _proxy_command(configured):
    if not getattr(sys, "frozen", False):
        return [part.replace("{python}", sys.executable) for part in configured]
    if configured == _DEFAULT_PROXY:
        return [sys.executable, "--tcode-sidecar", "mcp-proxy"]
    python = str(native_python_executable())
    return [part.replace("{python}", python) for part in configured]


def _stop(worker):
    if worker is None:
        return
    # The proxy also owns a stdio child; reap its entire process group.
    try:
        os.killpg(worker.pid, signal.SIGTERM)
        worker.wait(timeout=2)
    except subprocess.TimeoutExpired:
        os.killpg(worker.pid, signal.SIGKILL)
        worker.wait(timeout=2)
    except ProcessLookupError:
        worker.wait(timeout=2)


# Only installation-owned registrations. A workspace MCP cannot register a
# command, change a binding's service name, or authorize its own loopback URL.
BRIDGES = json.loads((Path(__file__).parents[1] / "protocol" / "desktop_bridges.json").read_bytes())


@dataclass(frozen=True)
class LocalBridge:
    port: int
    worker: subprocess.Popen

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}/mcp"


def start_optional_bridges(project, runtime, stack):
    from .desktop_config import remote_services_paused
    active = {}
    if remote_services_paused():
        return active
    for server, item in BRIDGES.items():
        service = _start(project, runtime, item["directory"])
        if service:
            stack.callback(_stop, service.worker)
            active[server] = service
    return active


def _start(project: Path, runtime: Path, folder: str):
    root = Path(os.environ.get("TCODE_CONFIG_ROOT") or project / ".tcode-local")
    directory = root / folder
    log_path = runtime / ".tcode" / folder / "service.log"
    worker = None
    available = False
    try:
        defaults = project / "config" / folder
        service = directory / "service.json"
        if not service.exists():
            return None
        if directory.is_symlink() or service.is_symlink() or not service.is_file():
            raise ValueError("Invalid service definition")
        config = json.loads(service.read_text(encoding="utf-8"))
        host, port = config["host"], config["port"]
        if host != "127.0.0.1" or type(port) is not int or not 1024 <= port <= 65535:
            raise ValueError("Local MCP requires a loopback host and valid port")
        if config.get("enabled") is True:
            upstream = directory / config["upstream"]
            if upstream.name == "upstream.json" and not upstream.exists() and upstream.parent == directory:
                data = (defaults / "upstream.json").read_bytes()
                with upstream.open("xb") as handle:
                    handle.write(data)
            if (upstream.is_symlink() or not upstream.is_file()
                    or not upstream.resolve().is_relative_to(directory.resolve())):
                raise ValueError("Invalid upstream path")
            # Do not adopt or terminate another service already on this port.
            with socket.socket() as probe:
                probe.bind((host, port))
            command = _proxy_command(config.get("command", _DEFAULT_PROXY))
            log_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with log_path.open("ab") as log:
                worker = subprocess.Popen(
                    [*command, "run", str(upstream.resolve()), "--transport", "http",
                     "--host", host, "--port", str(port), "--no-banner"],
                    cwd=directory, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                    start_new_session=True,
                )
            deadline = time.monotonic() + min(10, max(0.1, float(config["startup_timeout_seconds"])))
            while time.monotonic() < deadline and worker.poll() is None:
                try:
                    with socket.create_connection((host, port), timeout=0.1):
                        available = True
                        break
                except OSError:
                    time.sleep(0.05)
            if not available:
                raise RuntimeError("Local MCP did not start")
            return LocalBridge(port, worker)
    except Exception as exc:
        _stop(worker)
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with log_path.open("a") as log:
                log.write(f"Optional MCP skipped: {type(exc).__name__}\n")
        except OSError:
            pass
    return None
