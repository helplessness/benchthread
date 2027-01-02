"""Isolated desktop or packaged Web account. No external destinations."""
import json
import os
import secrets
import socket
import sys
import tempfile
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
import uvicorn

from .research_controls_fixture import configure_model


def launch(sock, app, handshake, landing, cookie, *, web=False):
    origin = "http://127.0.0.1:" + str(sock.getsockname()[1])
    host = origin.split("//")[1].encode()
    start = "/start/" + secrets.token_urlsafe(32)

    async def entry(scope, receive, send):
        # Only this one-off loopback landing route can mint the test cookie.
        nonlocal start
        if (start and scope["type"] == "http" and scope["method"] == "GET"
                and scope["path"] == start and dict(scope["headers"]).get(b"host") == host):
            start = None
            redirect = RedirectResponse(landing)
            redirect.set_cookie(*cookie, httponly=True, samesite="strict")
            return await redirect(scope, receive, send)
        return await app(scope, receive, send)

    with open(handshake, "x", opener=lambda p, flags: os.open(p, flags, 0o600)) as f:
        json.dump(dict(start=origin + start, origin=origin, local=True, web=web, pid=os.getpid()), f)
    try:
        scheduler = os.getenv("RESEARCH_PACKAGE_HISTORY") == "1"
        uvicorn.Server(uvicorn.Config(entry, lifespan="off" if web and not scheduler else "auto",
                                      log_level="warning", access_log=False)).run(sockets=[sock])
    except KeyboardInterrupt:
        pass
    finally:
        handshake.unlink(missing_ok=True)


def packaged_web(home: Path, assets: Path, handshake: Path, peer: Path):
    """A real Web sign-in with an isolated account, served by the production app."""
    config = home / "config"
    config.mkdir()
    password = secrets.token_urlsafe(24)
    os.environ.update(TCODE_WORKDIR=str(home), TCODE_CONFIG_ROOT=str(config),
                      TCODE_AUTH_REQUIRED="true", TCODE_DEFAULT_TENANT_ID="lab-org",
                      TCODE_BOOTSTRAP_PASSWORD=password, TCODE_BOOTSTRAP_USER_ID="alice",
                      TCODE_BOOTSTRAP_EMAIL="research@example.invalid", TCODE_RESEARCH_ENABLED="true",
                      TCODE_RESEARCH_ATTRIBUTION_MODEL_ENABLED="false",
                      TCODE_RESEARCH_ATTRIBUTION_AUTO_DISPATCH="false")
    configure_model(config, peer)
    from tcode_agent.server import auth, workdirs
    from tcode_agent.server.state import ServerState
    from tcode_agent.server.app import app
    from tcode_agent.server._shared import frontend_dist

    assert frontend_dist.resolve() == assets.resolve()
    ServerState._workdir = str(home)
    auth.ensure_auth_store()
    actor = auth.authenticate("research@example.invalid", password)
    for ws in ("lab", "second"):
        workdirs.create_user_workdir(str(home), ws, tenant_id=actor.tenant_id, user_id=actor.user_id)
    if os.getenv("RESEARCH_PACKAGE_HISTORY") == "1":
        from tcode_agent.server.app import _start_scheduler
        from tcode_agent.scheduled_tasks.service import get_scheduled_task_service

        @asynccontextmanager
        async def lifespan(_):
            async with AsyncExitStack() as stack:
                await _start_scheduler(stack)
                assert get_scheduled_task_service().running
                yield

        # Production services and router, with only the ordinary scheduler
        # running. Never start external integrations in the isolated profile.
        app.router.lifespan_context = lifespan
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        launch(sock, app, handshake, "/", (auth.auth_cookie_name(), auth.create_login_session(actor)), web=True)


def serve(home: Path, assets: Path, handshake: Path, peer: Path, *, packaged=False, web=False):
    for key in tuple(os.environ):
        if key.startswith(("TCODE_", "AGENT_", "OPENAI_", "ANTHROPIC_", "TMCP_", "FEISHU_", "LARK_")):
            del os.environ[key]
    os.environ.update(HOME=str(home), USERPROFILE=str(home), TCODE_ENV_FILE=os.devnull,
                      TCODE_DEFAULT_WORKSPACE_ID="lab")
    if packaged:
        if not all((assets / page).is_file() for page in ("desktop.html", "index.html", "molstar.html")):
            raise ValueError("build the application before running the packaged smoke test")
        def offline(event, args):
            if event == "socket.connect" and isinstance(args[1], tuple) and args[1][0] not in ("127.0.0.1","::1"):
                raise PermissionError("loopback only")
            if event == "subprocess.Popen" and Path(args[0]).name not in ("git","rg"):
                raise PermissionError("no external services in package test")
        sys.addaudithook(offline)
        if web:
            return packaged_web(home, assets, handshake, peer)
        os.environ.update(TCODE_DESKTOP_MANAGED="1", TCODE_DESKTOP_UI_ROOT=str(assets.resolve()))
    os.environ.update(TCODE_DESKTOP_TEST_INSTANCE="1", TCODE_DESKTOP_PAUSE_REMOTE_SERVICES="1")
    from tcode_agent.maintenance.runtime import running
    from tcode_agent.server import auth, auth_api, desktop_identity, desktop_grants, workdirs, research_api, sessions_api
    from tcode_agent.server.desktop_launcher import DesktopGate, GATE_COOKIE, configure_environment
    from tcode_agent.server.state import ServerState
    root = home / "instance"
    configure_environment(home, root, None)
    with running(root, desktop=lambda owner, _: desktop_identity.prepare(owner)) as control, socket.socket() as sock:
        actor = auth.desktop_local_user()
        os.environ["TCODE_DEFAULT_USER_ID"] = actor.user_id
        desktop_grants.reconcile(control)
        for ws in ("lab", "second") if packaged else ("lab",):
            workdirs.create_user_workdir(str(root), ws, tenant_id=actor.tenant_id, user_id=actor.user_id)
        ServerState._workdir = str(root)
        auth.ensure_auth_store()
        (root / "config").mkdir(exist_ok=True)
        configure_model(root / "config", peer)
        assert "TCODE_RESEARCH_ENABLED" not in os.environ
        from tcode_agent.server.app import _start_scheduler
        from tcode_agent.scheduled_tasks.service import get_scheduled_task_service

        @asynccontextmanager
        async def lifespan(_):
            async with AsyncExitStack() as stack:
                assert os.environ["TCODE_WORKDIR"] == str(root)
                await _start_scheduler(stack)
                assert get_scheduled_task_service().running
                yield

        if packaged:
            from tcode_agent.server.app import app
            from tcode_agent.server._shared import frontend_dist

            assert frontend_dist == assets.resolve()
            # Use actual routes without starting optional connectors or service supervisors.
            app.router.lifespan_context = lifespan
        else:
            app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None)
            app.include_router(research_api.router)
            app.add_api_route("/api/auth/me", auth_api.auth_me, methods=["GET"])
            app.add_api_route("/api/async-completions", sessions_api.list_async_completions, methods=["GET"])

            @app.get("/desktop.html")
            def client():
                return FileResponse(assets / "tests/acceptance/research-control.html")

            app.mount("/", StaticFiles(directory=assets))
        sock.bind(("127.0.0.1", 0))
        gate = DesktopGate(app, port=sock.getsockname()[1], token=secrets.token_urlsafe(32), local_user=actor)
        assert gate.host == "127.0.0.1:" + str(sock.getsockname()[1])
        launch(sock, gate, handshake, "/desktop.html?project=unselected&owner=1", (GATE_COOKIE, gate.token))


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="r4-local-") as fresh:
        web = sys.argv[1:2] == ["--packaged-web"]
        packaged = web or sys.argv[1:2] == ["--packaged"]
        serve(Path(fresh).resolve(), *(Path(arg) for arg in sys.argv[2 if packaged else 1:]), packaged=packaged, web=web)
