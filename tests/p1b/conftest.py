"""All site tests run on the real ASGI stack with disposable control and data roots."""
from __future__ import annotations

import os
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from tcode_agent.server.app import app
from tcode_agent.server.state import ServerState


class Browser:
    def __init__(self, site):
        self.client = site.client()
        self.origin = site.origin
        self.headers = {"origin": self.origin}
        self.reload()

    def adopt(self, result):
        self.user = result.get("user")
        self.headers = {"origin": self.origin, "x-tcode-csrf": result["csrf_token"]}
        if self.user:
            self.headers["x-tcode-context-version"] = self.user["context_version"]
            self.tid = self.user["tenant_id"]
            self.uid = self.user["user_id"]
        return result

    def reload(self):
        res = self.client.get("/api/auth/context")
        assert res.status_code == 200, res.text
        return self.adopt(res.json())

    def call(self, path, method="POST", status=200, **payload):
        result = self.client.request(method, "/api/" + path, headers=self.headers,
                                     json=payload if method not in ("GET", "DELETE") or payload else None)
        assert result.status_code == status, (path, result.status_code, result.text[:300])
        if not result.content:
            return {}
        data = result.json()
        if "csrf_token" in data:
            self.adopt(data)
        return data

    def get(self, path, status=200):
        return self.call(path, "GET", status)

    def switch(self, tid, status=200):
        return self.call(f"tenants/{tid}/switch", status=status)

    def invite(self, email, **options):
        return self.call(f"tenants/{self.tid}/invitations", email=email, **options)

    def create(self, email, **options):
        return self.call("admin/users", email=email, password=self.password, **options)["user"]

    def login(self, email, password=None, status=200, **kw):
        return self.call("auth/login", email=email, password=password or self.password, status=status, **kw)


@pytest.fixture
def sites(tmp_path, monkeypatch):
    from tcode_agent.providers import go_metering

    # The ASGI lifespan closes subscription admission on exit. Restore the
    # pre-test value when this temporary server leaves the shared process.
    monkeypatch.setattr(go_metering, "_closing", False)
    home = tmp_path.resolve()
    monkeypatch.setattr(os, "environ", os.environ.copy())
    monkeypatch.setattr(ServerState, "_workdir", None)
    for key in tuple(os.environ):
        if key.startswith(("TCODE_", "AGENT_", "OPENAI_", "ANTHROPIC_", "TMCP_")):
            del os.environ[key]
    (home / "tmp").mkdir()
    options = {"HOME": home, "USERPROFILE": home, "TMPDIR": home / "tmp",
               "TCODE_ENV_FILE": os.devnull, "TCODE_BOOTSTRAP_EMAIL": "owner@example.test",
               "TCODE_BOOTSTRAP_PASSWORD": "Test-One!secure-p1b", "TCODE_DEFAULT_TENANT_ID": "lab"}
    os.environ.update({k: str(v) for k, v in options.items()})

    @contextmanager
    def start(name="lab", root=None, **opts):
        origin = f"https://{name}.test"
        original = os.environ.copy()
        os.environ.update(TCODE_WORKDIR=str(root or home/name), TCODE_SITE_ORIGIN=origin, **opts)
        try:
            with TestClient(app, base_url=origin) as owner:
                def client():
                    c = TestClient(app, base_url=origin)
                    c.portal = owner.portal
                    return c

                site = SimpleNamespace(origin=origin, client=client, home=home,
                                       root=root or home/name, password=options["TCODE_BOOTSTRAP_PASSWORD"])

                def web(email=None, **kwargs):
                    browser = Browser(site)
                    browser.password = site.password
                    if email:
                        browser.login(email, **kwargs)
                    return browser

                site.web = web
                site.owner = lambda **kw: web(options["TCODE_BOOTSTRAP_EMAIL"], **kw)
                yield site
        finally:
            os.environ.clear()
            os.environ.update(original)
    return start


@pytest.fixture
def lab(sites):
    with sites() as value:
        yield value


@pytest.fixture
def runner(tmp_path, sites, monkeypatch):
    """Real authenticated Runner HTTP, empty registry, inert runtime inventory commands only."""
    import secrets
    import socket
    import subprocess
    import threading
    import time

    import uvicorn

    from tcode_agent.runtime.sandbox.runner_app import create_runner_app

    root = tmp_path.resolve()
    data = root / "runner"
    members = root / "lab/workdirs"
    members.mkdir(parents=True)
    data.mkdir()
    cli = root / "runtime-inventory"
    cli.write_text("""#!/bin/sh
test -z "$TCODE_SANDBOX_RUNNER_TOKEN$TCODE_BOOTSTRAP_PASSWORD" || exit 1
case "$1" in
  info) echo '{"runsc":{}}' ;;
  image) test "$2" = "inspect" && printf 'sha256:%064d' 1 ;;
  *) exit 1 ;;
esac
""")
    cli.chmod(0o700)
    # Check the newly written test executable before starting the site.
    # Cold OS launch time must not consume the runner's live readiness window.
    inventory = subprocess.run(
        [str(cli), "info", "--format", "{{json .Runtimes}}"],
        env={},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=True,
        timeout=15,
    )
    assert inventory.stdout.strip() == b'{"runsc":{}}'
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    token = secrets.token_urlsafe(32)
    options = {
        "TCODE_SANDBOX_RUNNER_URL": f"http://127.0.0.1:{sock.getsockname()[1]}",
        "TCODE_ISOLATION_MODE": "strict",
        "TCODE_SANDBOX_USER": "1001:1001",
        "TCODE_SANDBOX_DOCKER_BINARY": str(cli),
        "TCODE_SANDBOX_WORKSPACE_ROOT": str(members),
        "TCODE_SANDBOX_RUNNER_TOKEN": token,
        "TCODE_SANDBOX_REQUIRE_RUNNER": "1",
        "TCODE_SANDBOX_RUNNER_ALLOWED_NETWORKS": "none",
        "TCODE_SANDBOX_WORKSPACE_SNAPSHOTS": "1",
    }
    os.environ.update(options)
    with monkeypatch.context() as m:
        for key, name in [("RUNTIME_STATE_FILE", "runtimes.sqlite"), ("RUNNER_STATE_FILE", "jobs.json"),
                          ("JOB_LOG_ROOT", "logs"), ("SNAPSHOT_ROOT", "snapshots"), ("CONFLICT_ROOT", "conflicts")]:
            m.setenv("TCODE_SANDBOX_" + key, str(data / name))
        service = create_runner_app()
    server = uvicorn.Server(uvicorn.Config(service, lifespan="off", log_level="warning", ws="none"))
    worker = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    worker.start()
    try:
        for _ in range(200):
            if server.started:
                break
            time.sleep(.01)
        assert server.started
        yield options
    finally:
        server.should_exit = True
        worker.join(5)
        sock.close()
        assert not worker.is_alive()
