"""Desktop-only host: bound socket, private readiness channel and loopback gate.

Run via desktop/backend.sh. Desktop service routing is isolated before importing
the application. The same physical ownership guard applies to Web launchers.
"""
from __future__ import annotations

import asyncio
from ..maintenance import runtime as maintenance
from contextlib import ExitStack
import hmac
from http.cookies import SimpleCookie
import json
import logging
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import threading
from urllib.parse import parse_qsl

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
    """Prefer the prior port for layout only. Text recovery is independent of this origin."""
    state = runtime / ".tcode/desktop-port.json"
    state.parent.mkdir(parents=True, exist_ok=True)
    try:
        preferred = json.loads(state.read_text()).get("port", 0)
        if type(preferred) is not int or not 1024 <= preferred <= 65535:
            preferred = 0
    except (OSError, ValueError, AttributeError):
        preferred = 0
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    else:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("127.0.0.1", preferred))
    except OSError:
        sock.bind(("127.0.0.1", 0))
    from ..maintenance.paths import write_json
    write_json(state, {"port": sock.getsockname()[1]})
    return sock


class DesktopGate:
    """An additional desktop transport boundary, not a replacement for auth."""

    def __init__(self, app, *, token: str, port: int, tracker_token: str = "", local_user=None):
        self.app = app
        self.local_user = local_user
        self.token = token
        self.host = f"127.0.0.1:{port}"
        self.origin = f"http://{self.host}"
        self.tracker_token = tracker_token

    async def __call__(self, scope, receive, send):
        if scope["type"] not in {"http", "websocket"}:
            return await self.app(scope, receive, send)
        headers = {key.decode().lower(): value.decode("latin1") for key, value in scope.get("headers", [])}
        cookie = SimpleCookie()
        try:
            cookie.load(headers.get("cookie", ""))
        except Exception:
            pass
        supplied = cookie.get(GATE_COOKIE)
        valid_cookie = bool(supplied and supplied.value.isascii() and hmac.compare_digest(supplied.value, self.token))
        # Existing sidecars use their existing tracker credential. Restrict this
        # exception to tracker endpoints; their owner validation still runs.
        valid_worker = bool(
            scope["type"] == "http" and scope.get("path", "").startswith("/api/tracker/")
            and self.tracker_token
            and headers.get("x-tracker-token", "").isascii()
            and hmac.compare_digest(headers.get("x-tracker-token", ""), self.tracker_token)
        )
        origin = headers.get("origin")
        native = hmac.compare_digest(headers.get("x-tcode-desktop-native", "").encode(), self.token.encode())
        # A method-less embedded HTTP probe may only be routed as a GET.
        if scope["type"] == "http" and "method" not in scope:
            scope = {**scope, "method": "GET"}
        mutation = scope["type"] == "websocket" or scope["method"] not in {"GET", "HEAD"}
        valid_origin = origin == self.origin or (origin is None and (not mutation or native or valid_worker))
        for name in (b"host", b"origin", b"cookie", b"x-tracker-token", b"x-tcode-desktop-native"):
            if sum(k.lower() == name for k, _ in scope.get("headers", [])) > 1:
                valid_origin = False
        # A worker is not an interactive principal. The shared tracker accepts
        # owner selectors from both headers and query parameters when there is
        # no login. Reject foreign selectors before resolving a workspace.
        valid_scope = True
        if valid_worker and self.local_user is not None:
            actor = self.local_user
            bound = {"x-tenant-id": actor.tenant_id, "x-tcode-tenant-id": actor.tenant_id,
                     "x-user-id": actor.user_id, "x-tcode-user-id": actor.user_id}
            selectors = {"tenant_id": actor.tenant_id, "user_id": actor.user_id}
            query = parse_qsl(scope.get("query_string", b"").decode("latin1"), keep_blank_values=True)
            valid_scope = (
                all(key.decode("latin1").lower() not in bound
                    or value.decode("latin1") == bound[key.decode("latin1").lower()]
                    for key, value in scope.get("headers", []))
                and all(name not in selectors or value == selectors[name] for name, value in query)
            )
        if (headers.get("host") != self.host or not valid_origin or not valid_scope
                or not (valid_cookie or valid_worker)):
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            else:
                await send({"type": "http.response.start", "status": 403, "headers": [(b"content-type", b"application/json")]})
                await send({"type": "http.response.body", "body": b'{"detail":"Desktop transport authentication required"}'})
            return
        if valid_cookie and self.local_user is not None:
            path = scope.get("path", "").rstrip("/")
            if (path in {"/api/tenants", "/api/admin/users"} or path.startswith("/api/tenants/")
                    or path.startswith("/api/auth/") and path != "/api/auth/me"):
                if scope["type"] == "websocket":
                    return await send({"type": "websocket.close", "code": 1008})
                await send({"type": "http.response.start", "status": 404, "headers": []})
                return await send({"type": "http.response.body", "body": b""})
            state = scope.setdefault("state", {})
            state["desktop_gate"] = self
            state["current_user"] = self.local_user
        return await self.app(scope, receive, send)


def configure_environment(project: Path, runtime: Path, port: int | None) -> None:
    from ..workspace_lifecycle import workspace_state_db_path
    if workspace_state_db_path(runtime) != runtime / ".tcode/workspaces.sqlite3":
        raise maintenance.Blocked("desktop_foreign_workspace_store")
    os.environ["TCODE_DESKTOP_MANAGED"] = "1"
    os.environ["TCODE_DESKTOP_SINGLE_USER"] = "1"
    os.environ.pop("TCODE_ENTERPRISE_MODE", None)
    os.environ["TCODE_AUTH_REQUIRED"] = "1"
    os.environ["TCODE_DEFAULT_TENANT_ID"] = "local"
    os.environ["TCODE_WORKDIR"] = str(runtime)
    # Private Web configuration can contain an absolute workspace root. Do not
    # accidentally attach a second scheduler to the Web user's existing jobs.
    os.environ["TCODE_USER_WORKDIRS_ROOT"] = str(runtime / "workdirs")
    os.environ["TCODE_PROCESS_REGISTRY_FILE"] = str(runtime / ".tcode/processes.json")
    config_root = runtime / "config"
    requested = os.environ.get("TCODE_CONFIG_ROOT") or str(config_root)
    if Path(requested).expanduser().resolve() != config_root:
        raise maintenance.Blocked("desktop_foreign_config")
    os.environ["TCODE_CONFIG_ROOT"] = str(config_root)
    os.environ.setdefault("TCODE_PROJECT_ROOT", str(project))
    os.environ["TCODE_TRACKER_API_TOKEN_FILE"] = str(runtime / ".tcode/tracker-api.token")
    if port is not None:
        _configure_port(port)


def _configure_port(port: int) -> None:
    config = Path(os.environ["TCODE_CONFIG_ROOT"])
    if config.is_symlink() or config.resolve() != config:
        raise maintenance.Blocked("desktop_foreign_config")
    config.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Seed a disposable profile only after owner and identity checks. The
    # fixture directory itself never becomes a writable configuration root.
    fixture = os.environ.get("TCODE_DESKTOP_FIXTURE_DIR")
    if os.environ.get("TCODE_DESKTOP_TEST_INSTANCE") == "1" and fixture:
        from ..maintenance.paths import read_json, write_json
        for name in ("tcode.json", "plugins.json", "desktop-mcp.json"):
            source = Path(fixture) / name
            if source.is_file() and not os.path.lexists(config / name):
                write_json(config / name, read_json(source))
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


def _prepare(owner, background, stack, *, negotiate):
    from . import desktop_identity
    desktop_identity.prepare(owner)
    payload = {}
    if negotiate:
        if os.environ.get("TCODE_DESKTOP_NEGOTIATE") == "1":
            message = {"type": "identity", "protocol": 2, "background": background,
                       "root": str(owner.root), "instance": owner.state["instance_id"]}
            os.write(3, (json.dumps(message) + "\n").encode())
        payload = json.loads(sys.stdin.readline(1048576))
        token = payload.get("token")
        if not isinstance(token, str) or len(token) != 64 or any(c not in "0123456789abcdef" for c in token):
            raise RuntimeError("Missing desktop startup credential")
        for key in ("computer", "browser"):
            if payload.get(key) is not None and (not background or not isinstance(payload[key], dict)):
                raise RuntimeError("Invalid desktop broker startup payload")
    tenant, user = desktop_identity.verify(owner)
    os.environ.update(TCODE_DEFAULT_USER_ID=user, TCODE_DEFAULT_TENANT_ID=tenant)
    return stack.enter_context(bind_socket(owner.root)), payload


async def serve(token: str, project: Path, runtime: Path, computer: dict | None = None,
                browser: dict | None = None, *, console=None) -> None:
    """Standalone entry uses the same pre-admission path as the packaged host."""
    configure_environment(project, runtime, None)
    with ExitStack() as stack:
        def prepare(owner, background):
            nonlocal sock
            sock, _ = _prepare(owner, background, stack, negotiate=False)
        sock = None
        stack.enter_context(maintenance.running(runtime, desktop=prepare))
        await _serve(token, project, runtime, computer, browser, stack, sock, console=console)


async def _serve(token, project, runtime, computer, browser, stack, sock, *, console=None):
    import uvicorn

    port = sock.getsockname()[1]
    _configure_port(port)
    from .auth import desktop_local_user
    local_user = desktop_local_user()
    from . import desktop_grants
    desktop_grants.reconcile(maintenance.current())
    from ..runtime.computer import configure_computer_broker
    configure_computer_broker(computer)
    from ..browser.desktop import configure_desktop_browser
    configure_desktop_browser(browser)
    os.environ["TCODE_COMPUTER_USE_ENABLED"] = "1" if computer and computer.get("enabled") is True else "0"
    enabled = maintenance.background_allowed()
    job_url = start_optional_job_protocol(project, runtime, stack) if enabled else ""
    if job_url:
        os.environ['TCODE_PLUGIN_JOB_PROTOCOL_URL'] = job_url.removesuffix('/mcp')
    from .desktop_bridges import start_optional_bridges
    bridges = start_optional_bridges(project, runtime, stack) if enabled else {}
    from .desktop_config import prepare_services
    if enabled:
        prepare_services(project, runtime, managed_job_url=job_url, bridges=bridges)
    from ..runtime.tracker_token import ensure_tracker_token
    tracker_token = ensure_tracker_token() if enabled else ""
    from .app import app, uvicorn_log_config
    from .desktop_api import desktop_router
    from .mobile.controller import PhoneAccess
    mobile = PhoneAccess(maintenance.current(), local_user)
    app.include_router(desktop_router(token, mobile=mobile))

    gate = DesktopGate(app, token=token, port=port, tracker_token=tracker_token, local_user=local_user)
    gate.phone = mobile
    class DesktopServer(uvicorn.Server):
        async def shutdown(self, sockets=None):
            # The ASGI lifespan runs after uvicorn has waited for WebSocket
            # handlers. Fence off new turns while an old stream is draining.
            from ..providers.go_metering import stop_admission
            stop_admission()
            await super().shutdown(sockets=sockets)

    server = DesktopServer(uvicorn.Config(
        gate, host="127.0.0.1", port=port, log_config=uvicorn_log_config(desktop=True),
        timeout_graceful_shutdown=5,
    ))
    workers: list[subprocess.Popen] = []

    def start_workers():
        for name in sidecar_scripts(os.environ):
            command = (
                [sys.executable, "--tcode-sidecar", name]
                if getattr(sys, "frozen", False)
                else [sys.executable, str(project / "scripts" / name)]
            )
            kwargs = maintenance.child_options()
            if name == "shared_tracker_bridge_worker.py" and os.environ.get("TCODE_INTERNAL_JOB_PROTOCOL_URL"):
                from .managed_job_protocol import bridge_worker_environment
                kwargs = {"stdin": subprocess.PIPE, **maintenance.child_options(bridge_worker_environment())}
            workers.append(subprocess.Popen(command, cwd=runtime, **kwargs))

    def activate_jobs():
        # On a fresh desktop there was no consumer and no broker at boot.
        # Start the original pair once, with exactly the normal lifetime.
        from .managed_job_protocol import LOCAL_URL
        if not maintenance.background_allowed() or server.should_exit:
            return False
        local = os.environ.get(LOCAL_URL) or start_optional_job_protocol(project, runtime, stack)
        if server.should_exit or not maintenance.background_allowed():
            return False
        prepare_services(project, runtime, managed_job_url=local, bridges=bridges)
        if os.environ.get("TCODE_DESKTOP_REMOTE_STATE") != "configured":
            return False
        start_workers()
        return bool(workers)

    startup = None

    async def ensure_jobs():
        nonlocal startup
        if workers:
            return all(worker.poll() is None for worker in workers)
        if startup is None or startup.done():
            startup = asyncio.create_task(asyncio.to_thread(activate_jobs))
        return await asyncio.shield(startup)

    def parent_watch():
        # Electron keeps this pipe open. EOF means its process went away.
        sys.stdin.read()
        server.should_exit = True

    if console is None:
        threading.Thread(target=parent_watch, daemon=True).start()

    async def announce_ready():
        while not server.started and not server.should_exit:
            await asyncio.sleep(0.05)
        if not server.started:
            return
        if enabled:
            start_workers()
            app.state.ensure_desktop_jobs = ensure_jobs
        if console is not None:
            # In-process control only. No native credential, desktop API or
            # readiness FD is exposed to the terminal or the phone.
            try:
                await console(mobile)
            finally:
                server.should_exit = True
            return
        with os.fdopen(3, "w", closefd=False) as ready:
            ready.write(json.dumps({"type": "ready", "protocol": 1, "port": port, "maintenance": maintenance.status()}) + "\n")
            ready.flush()

    announce = asyncio.create_task(announce_ready())
    try:
        await server.serve(sockets=[sock])
        if console is not None and announce.done() and not announce.cancelled():
            announce.result()
    finally:
        announce.cancel()
        await asyncio.gather(announce, return_exceptions=True)
        try:
            await mobile.shutdown()
        except Exception:
            # A failed save leaves the binding store marked dirty. Continue shutting down the desktop.
            logging.getLogger(__name__).warning("Mobile access closed without preserving device authorizations.")
        if getattr(app.state, "ensure_desktop_jobs", None) is ensure_jobs:
            del app.state.ensure_desktop_jobs
        if startup is not None:
            await asyncio.gather(startup, return_exceptions=True)
        if enabled:
            await stop_local_processes()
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


def _launch():
    if sys.version_info < (3, 12):
        raise RuntimeError("BenchThread Desktop requires Python 3.12+")
    import argparse
    from ..maintenance.deployment import environment
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--maintenance-read-only", action="store_true")
    parser.add_argument("--snapshot")
    options = parser.parse_args()
    project = desktop_resource_root()
    runtime = maintenance.require_root(os.environ.get("TCODE_DESKTOP_RUNTIME"))
    if options.maintenance_read_only:
        maintenance.inspection(runtime, options.snapshot)
        return
    if options.snapshot:
        parser.error("--snapshot requires --maintenance-read-only")
    if not getattr(sys, "frozen", False):
        environment(project, desktop=True)
    configure_environment(project, runtime, None)
    from ..config.options import use_desktop_channel
    from ..providers import site as site_inference
    from .desktop_channels import channel, prepare_descriptors
    prepare_descriptors()
    with ExitStack() as stack:
        def prepare(owner, background):
            nonlocal sock, payload
            sock, payload = _prepare(owner, background, stack, negotiate=True)

        sock, payload = None, {}
        stack.enter_context(maintenance.running(runtime, desktop=prepare))
        site_inference.attach(channel(5, stack) if payload.get("inference_channel") is True else None)
        use_desktop_channel(channel(4, stack) if payload.get("model_channel") is True else None)
        previous = signal.signal(signal.SIGTERM, lambda *_: None)
        try:
            asyncio.run(_serve(payload["token"], project, runtime, payload.get("computer"),
                               payload.get("browser"), stack, sock))
        finally:
            site_inference.attach(None)
            use_desktop_channel(None)
            signal.signal(signal.SIGTERM, previous)


def main():
    # The packaged executable imports this entry point instead of running -m.
    if sys.argv[1:] == ["--mobile-directory-deploy"]:
        from .mobile.worker_admin import desktop
        desktop()
        return
    try:
        _launch()
    except maintenance.Blocked as exc:
        if os.environ.get("TCODE_DESKTOP_NEGOTIATE") == "1":
            try:
                os.write(3, (json.dumps({"type": "blocked", "reason": str(exc)}) + "\n").encode())
            except OSError:
                pass  # The desktop may have closed during the ownership check.
        raise


if __name__ == "__main__":
    main()
