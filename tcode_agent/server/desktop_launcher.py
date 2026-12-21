"""Desktop-only host: bound socket, private readiness channel and loopback gate.

The normal Web launcher is deliberately unchanged. Run via desktop/backend.sh;
desktop service routing is isolated before importing the application.
"""
from __future__ import annotations

import asyncio
from contextlib import ExitStack
import hmac
from http.cookies import SimpleCookie
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import threading

GATE_COOKIE = "tcode_desktop_gate"


def desktop_resource_root() -> Path:
    """Read-only application resources in packaged and source launches."""

    explicit = str(os.environ.get("TCODE_DESKTOP_RESOURCE_ROOT") or "").strip()
    if explicit:
        return Path(explicit).expanduser().resolve()
    frozen_root = getattr(sys, "_MEIPASS", "")
    if frozen_root:
        return Path(frozen_root).resolve()
    return Path(__file__).resolve().parents[2]


def bind_socket(runtime: Path) -> socket.socket:
    """Reuse an available prior origin so Chromium keeps drafts and layout."""
    state = runtime / ".tcode/desktop-port.json"
    state.parent.mkdir(parents=True, exist_ok=True)
    try:
        preferred = json.loads(state.read_text()).get("port", 0)
        if type(preferred) is not int or not 1024 <= preferred <= 65535:
            preferred = 0
    except (OSError, ValueError, AttributeError):
        preferred = 0
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("127.0.0.1", preferred))
    except OSError:
        sock.bind(("127.0.0.1", 0))
    temp = state.with_suffix(".tmp")
    temp.write_text(json.dumps({"port": sock.getsockname()[1]}))
    temp.replace(state)
    return sock


class DesktopGate:
    """An additional desktop transport boundary, not a replacement for auth."""

    def __init__(self, app, *, token: str, port: int, tracker_token: str = "", local_user=None):
        self.app = app
        self.local_user = local_user
        if local_user is not None:
            self.set_automatic_entry()
        self.token = token
        self.host = f"127.0.0.1:{port}"
        self.origin = f"http://{self.host}"
        self.tracker_token = tracker_token

    def set_automatic_entry(self, enabled=None):
        from .auth import desktop_automatic_entry
        self.automatic_entry = desktop_automatic_entry(self.local_user, enabled=enabled)

    async def __call__(self, scope, receive, send):
        if scope["type"] not in {"http", "websocket"}:
            return await self.app(scope, receive, send)
        headers = {key.decode().lower(): value.decode() for key, value in scope.get("headers", [])}
        cookie = SimpleCookie()
        try:
            cookie.load(headers.get("cookie", ""))
        except Exception:
            pass
        supplied = cookie.get(GATE_COOKIE)
        valid_cookie = bool(supplied and hmac.compare_digest(supplied.value, self.token))
        # Existing sidecars use their existing tracker credential. Restrict this
        # exception to tracker endpoints; their owner validation still runs.
        valid_worker = bool(
            scope.get("path", "").startswith("/api/tracker/")
            and self.tracker_token
            and hmac.compare_digest(headers.get("x-tracker-token", ""), self.tracker_token)
        )
        valid_origin = headers.get("origin") in {None, self.origin}
        if headers.get("host") != self.host or not valid_origin or not (valid_cookie or valid_worker):
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            else:
                await send({"type": "http.response.start", "status": 403, "headers": [(b"content-type", b"application/json")]})
                await send({"type": "http.response.body", "body": b'{"detail":"Desktop transport authentication required"}'})
            return
        if valid_cookie and scope.get("method") == "GET" and scope.get("path") == "/api/auth/desktop-accounts":
            scope.setdefault("state", {})["desktop_gate"] = self
        if valid_cookie and self.local_user is not None:
            path = scope.get("path", "").rstrip("/")
            if path == "/api/tenants" or path.startswith("/api/tenants/"):
                if scope["type"] == "websocket":
                    return await send({"type": "websocket.close", "code": 1008})
                await send({"type": "http.response.start", "status": 404, "headers": []})
                return await send({"type": "http.response.body", "body": b""})
            from .auth import DESKTOP_ACCOUNT_COOKIE
            state = scope.setdefault("state", {})
            state["desktop_gate"] = self
            if self.automatic_entry and DESKTOP_ACCOUNT_COOKIE not in cookie:
                state["current_user"] = self.local_user
                state["desktop_default_identity"] = True
        return await self.app(scope, receive, send)


def configure_environment(project: Path, runtime: Path, port: int | None) -> None:
    os.environ["TCODE_DESKTOP_MANAGED"] = "1"
    # Explicit login fixtures start at the login screen, like an authenticated Web deployment.
    account_fixture = os.environ.get("TCODE_DESKTOP_TEST_INSTANCE") == "1" and os.environ.get("TCODE_AUTH_REQUIRED") == "1"
    os.environ["TCODE_DESKTOP_SINGLE_USER"] = "0" if account_fixture else "1"
    if not account_fixture:
        # Keep ownership checks active for both automatic entry and named accounts.
        os.environ.pop("TCODE_ENTERPRISE_MODE", None)
        os.environ["TCODE_AUTH_REQUIRED"] = "1"
    runtime.mkdir(parents=True, exist_ok=True)
    os.environ["TCODE_WORKDIR"] = str(runtime)
    # Private Web configuration can contain an absolute workspace root. Do not
    # accidentally attach a second scheduler to the Web user's existing jobs.
    os.environ["TCODE_USER_WORKDIRS_ROOT"] = str(runtime / "workdirs")
    os.environ["TCODE_PROCESS_REGISTRY_FILE"] = str(runtime / ".tcode/processes.json")
    config_root = runtime / "config" if getattr(sys, "frozen", False) or os.environ.get("TCODE_DESKTOP_TEST_INSTANCE") == "1" else project / ".tcode-local"
    os.environ.setdefault("TCODE_CONFIG_ROOT", str(config_root))
    os.environ.setdefault("TCODE_PROJECT_ROOT", str(project))
    os.environ["TCODE_TRACKER_API_TOKEN_FILE"] = str(runtime / ".tcode/tracker-api.token")
    if port is not None:
        _configure_port(port)


def _configure_port(port: int) -> None:
    # Authentication is selected once, before reserving the runtime. At this
    # point TCODE_AUTH_REQUIRED is true for both automatic and named sessions.
    Path(os.environ["TCODE_CONFIG_ROOT"]).mkdir(parents=True, exist_ok=True)
    # These URLs belong to this launch, not a separately running Web server.
    os.environ["TCODE_TRACKER_API_BASE"] = f"http://127.0.0.1:{port}"
    if os.environ.get("HUMAN_REVIEW_ENABLED", "").lower() == "true" or os.environ.get("TCODE_HUMAN_REVIEW_API_BASE"):
        os.environ["TCODE_HUMAN_REVIEW_API_BASE"] = f"http://127.0.0.1:{port}"


def start_optional_job_protocol(project: Path, runtime: Path, stack: ExitStack) -> str:
    """Start the compute facade without making the desktop UI depend on it."""
    from .desktop_config import desktop_mcp_config_path, remote_services_paused
    from .managed_job_protocol import async_enabled, enabled_flag, external_entry, managed_job_protocol, read_config
    if remote_services_paused():
        return ''
    try:
        path = desktop_mcp_config_path(project)
        config = read_config(path)
        desktop = config.get("$desktop", {})
        job = config.get("job-protocol-mcp", {})
        managed = desktop.get("managed_job_protocol")
        from urllib.parse import urlsplit
        owned_url = managed is True and (
            urlsplit(str(job.get("url") or "")).hostname in {"localhost", "127.0.0.1", "::1"}
        )
        external = external_entry({} if owned_url else config)
        # local.env may repeat the desktop-owned endpoint as a plugin base URL.
        if owned_url and external and (
            external["url"].rstrip("/") == str(job["url"]).rstrip("/").removesuffix("/mcp") + "/mcp"
        ):
            external = {}
        if external:
            os.environ["TCODE_PLUGIN_JOB_PROTOCOL_URL"] = external["url"].removesuffix("/mcp").rstrip("/")
            return ""
        opted_in = enabled_flag() or os.environ.get("TCODE_DESKTOP_MANAGED_JOB_PROTOCOL") == "1"
        if managed is not True and not owned_url and not opted_in and not async_enabled(config):
            return ""
    except (OSError, ValueError, AttributeError, TypeError):
        return ""
    try:
        return stack.enter_context(managed_job_protocol(runtime, configs=[path]))
    except Exception as exc:
        os.environ["TCODE_INTERNAL_JOB_PROTOCOL_FAILED"] = "1"
        print(f"Job Protocol 不可用，桌面端将以降级模式继续启动：{exc}", file=sys.stderr)
        return ""


def sidecar_scripts(environment) -> list[str]:
    if environment.get("TCODE_DESKTOP_MANAGED") == "1" and environment.get("TCODE_DESKTOP_REMOTE_STATE") != "configured":
        return []
    modes = {environment.get("TCODE_PROXY_SUBMIT_MODE"), environment.get("TCODE_ASYNC_EXECUTION_MODE")}
    scripts = []
    if "symphony" in modes or environment.get("SYMPHONY_ROUTE_ON_MCP_TOOL", "").lower() == "true":
        scripts.append("shared_tracker_symphony_sidecar.py")
    if "bridge" in modes:
        scripts.append("shared_tracker_bridge_worker.py")
    return scripts


async def stop_local_processes():
    from ..runtime.sandbox.macos_native import stop_native_jobs
    await stop_native_jobs()
    from ..tools.builtin.process_runtime import ProcessRuntime
    from ..runtime.sandbox.base import TERMINAL_STATUSES

    # Only live local process handles owned by this interpreter. Persisted PIDs
    # and remote sandbox jobs must not be interpreted as local children.
    for managed in list(ProcessRuntime._processes.values()):
        if managed.proc is None or managed.sandbox_job_id or managed.status in TERMINAL_STATUSES:
            continue
        try:
            if not await ProcessRuntime.terminate(managed.process_id):
                print("本地托管进程退出未确认", file=sys.stderr)
        except (OSError, RuntimeError):
            print("本地托管进程清理失败", file=sys.stderr)


async def serve(token: str, project: Path, runtime: Path, computer: dict | None = None, browser: dict | None = None) -> None:
    with ExitStack() as stack:
        await _serve(token, project, runtime, computer, browser, stack)


async def _serve(token, project, runtime, computer, browser, stack):
    import uvicorn

    # Keep the socket bound throughout startup; no check-then-bind race.
    sock = bind_socket(runtime)
    port = sock.getsockname()[1]
    configure_environment(project, runtime, port)
    local_user = None
    if os.environ["TCODE_DESKTOP_SINGLE_USER"] == "1":
        from .auth import desktop_local_user
        local_user = desktop_local_user()
        os.environ["TCODE_DEFAULT_USER_ID"] = local_user.user_id
    from ..runtime.computer import configure_computer_broker
    configure_computer_broker(computer)
    from ..browser.desktop import configure_desktop_browser
    configure_desktop_browser(browser)
    os.environ["TCODE_COMPUTER_USE_ENABLED"] = "1" if computer and computer.get("enabled") is True else "0"
    job_url = start_optional_job_protocol(project, runtime, stack)
    if job_url:
        os.environ['TCODE_PLUGIN_JOB_PROTOCOL_URL'] = job_url.removesuffix('/mcp')
    from .desktop_blender import start_optional_blender, stop_blender
    blender_worker = start_optional_blender(project, runtime)
    from .desktop_config import prepare_services
    prepare_services(project, runtime, managed_job_url=job_url)
    from ..runtime.tracker_token import ensure_tracker_token
    tracker_token = ensure_tracker_token()
    from .app import app, uvicorn_log_config
    from .desktop_api import desktop_router
    app.include_router(desktop_router(token))

    gate = DesktopGate(app, token=token, port=port, tracker_token=tracker_token, local_user=local_user)
    server = uvicorn.Server(uvicorn.Config(
        gate, host="127.0.0.1", port=port, log_config=uvicorn_log_config(desktop=True),
        timeout_graceful_shutdown=5,
    ))
    workers: list[subprocess.Popen] = []

    def parent_watch():
        # Electron keeps this pipe open. EOF means its process went away.
        sys.stdin.read()
        server.should_exit = True

    threading.Thread(target=parent_watch, daemon=True).start()

    async def announce_ready():
        while not server.started and not server.should_exit:
            await asyncio.sleep(0.05)
        if not server.started:
            return
        for name in sidecar_scripts(os.environ):
            command = (
                [sys.executable, "--tcode-sidecar", name]
                if getattr(sys, "frozen", False)
                else [sys.executable, str(project / "scripts" / name)]
            )
            kwargs = {}
            if name == "shared_tracker_bridge_worker.py" and os.environ.get("TCODE_INTERNAL_JOB_PROTOCOL_URL"):
                from .managed_job_protocol import bridge_worker_environment
                kwargs = {"stdin": subprocess.PIPE, "env": bridge_worker_environment()}
            workers.append(subprocess.Popen(command, cwd=runtime, **kwargs))
        with os.fdopen(3, "w", closefd=False) as ready:
            ready.write(json.dumps({"type": "ready", "protocol": 1, "port": port}) + "\n")
            ready.flush()

    announce = asyncio.create_task(announce_ready())
    try:
        await server.serve(sockets=[sock])
    finally:
        announce.cancel()
        await asyncio.gather(announce, return_exceptions=True)
        await stop_local_processes()
        await asyncio.to_thread(stop_blender, blender_worker)
        for worker in workers:
            if worker.stdin:
                worker.stdin.close()
            if worker.poll() is None:
                worker.terminate()
        for worker in workers:
            try:
                await asyncio.to_thread(worker.wait, timeout=2)
            except subprocess.TimeoutExpired:
                worker.kill()
                await asyncio.to_thread(worker.wait)
        sock.close()


def main():
    if sys.version_info < (3, 12):
        raise RuntimeError("TCode Desktop requires Python 3.12+")
    payload = json.loads(sys.stdin.readline())
    token = payload.get("token", "")
    if not isinstance(token, str) or len(token) != 64 or any(c not in "0123456789abcdef" for c in token):
        raise RuntimeError("Missing desktop startup credential")
    project = desktop_resource_root()
    runtime = Path(os.environ["TCODE_DESKTOP_RUNTIME"]).expanduser().resolve()
    computer = payload.get("computer")
    if computer is not None and not isinstance(computer, dict):
        raise RuntimeError("Invalid computer broker startup payload")
    browser = payload.get("browser")
    if browser is not None and not isinstance(browser, dict):
        raise RuntimeError("Invalid desktop browser startup payload")
    # Uvicorn replays termination after shutdown. An installed handler lets
    # the owned sidecars unwind while treating normal Electron quit as success.
    previous = signal.signal(signal.SIGTERM, lambda *_: None)
    try:
        asyncio.run(serve(token, project, runtime, computer, browser))
    finally:
        signal.signal(signal.SIGTERM, previous)


if __name__ == "__main__":
    main()
