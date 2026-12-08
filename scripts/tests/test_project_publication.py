import hashlib
import os
from pathlib import Path
import sys
import tempfile

import pytest

from tcode_agent.runtime.sandbox.macos_native import _publish_changes, publish_file


def test_publish_artifact_download_buffer(tmp_path):
    payload = bytearray(b"fixture")
    publish_file(tmp_path, "imports/fixture.txt", payload)
    assert (tmp_path / "imports" / "fixture.txt").read_bytes() == payload
    with pytest.raises(ValueError, match="保留原文件"):
        publish_file(tmp_path, "imports/fixture.txt", bytearray(b"replacement"))
    assert (tmp_path / "imports" / "fixture.txt").read_bytes() == payload
from tcode_agent.runtime.sandbox.project_network_exec import _publish_checkout


def test_conflict_reports_only_committed_files(tmp_path):
    project, export = tmp_path / "project", tmp_path / "export"
    project.mkdir()
    export.mkdir()
    before = {}
    after = {}
    for name in ("first", "conflict", "last"):
        (project / name).write_bytes(b"old")
        (export / name).write_bytes(b"new")
        before[name] = hashlib.sha256(b"old").hexdigest()
        after[name] = hashlib.sha256(b"new").hexdigest()
    (project / "conflict").write_bytes(b"external")
    receipt = {}
    with pytest.raises(ValueError, match="已写回 1 项"):
        _publish_changes(export, before, after,
                         lambda p,d,h: publish_file(project,p,d,expected=h),receipt,"")
    assert receipt == {"artifacts":["first"], "unpublished_artifacts":["conflict","last"]}
    assert [(project / n).read_bytes() for n in before] == [b"new",b"external",b"old"]


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin checkout publication")
def test_checkout_publication(tmp_path):
    with tempfile.TemporaryDirectory(dir=os.getenv("TCODE_TEST_SECOND_VOLUME") or tmp_path) as dest:
        parent = os.open(dest, os.O_DIRECTORY)
        try:
            payload = tmp_path / "payload"
            payload.mkdir()
            (payload / ".git").mkdir()
            (payload / ".git/HEAD").write_text("example")
            if os.getenv("TCODE_TEST_SECOND_VOLUME"):
                assert payload.stat().st_dev != os.fstat(parent).st_dev
            def cancel():
                raise ValueError("cancel")
            with pytest.raises(ValueError, match="cancel"):
                _publish_checkout(payload, parent, "repo", cancel)
            assert not list(Path(dest).iterdir())
            (Path(dest) / "repo").mkdir()
            with pytest.raises(FileExistsError):
                _publish_checkout(payload, parent, "repo", lambda: None)
            assert not list((Path(dest) / "repo").iterdir())
            _publish_checkout(payload, parent, "published", lambda: None)
            assert (Path(dest) / "published/.git/HEAD").read_text() == "example"
            assert not list(Path(dest).glob(".tcode-clone-*"))
        finally:
            os.close(parent)


@pytest.mark.skipif(sys.platform != "darwin", reason="requires native Seatbelt")
def test_native_argv_preserves_arguments_and_publishes_output(tmp_path, monkeypatch):
    import asyncio
    import shlex

    from tcode_agent.runtime.sandbox.base import SandboxSpec, WorkspacePathMap
    from tcode_agent.runtime.sandbox.macos_native import MacOSNativeRuntime, probe
    from tcode_agent.server import workdirs

    assert probe()
    runtime = tmp_path / "runtime"
    monkeypatch.setenv("TCODE_WORKDIR", str(runtime))
    monkeypatch.setenv("TCODE_USER_WORKDIRS_ROOT", str(runtime / "workdirs"))
    monkeypatch.setenv("TCODE_WORKSPACE_STATE_DB", str(tmp_path / "workspace.sqlite"))
    owner = dict(tenant_id="tenant", user_id="alice", workspace_id="test")
    workdirs.create_user_workdir(str(runtime), "test", tenant_id="tenant", user_id="alice")
    workspace = workdirs.resolve_user_workdir_path(str(runtime), "test", tenant_id="tenant", user_id="alice")
    code = "import mimetypes,sys; from pathlib import Path; mimetypes.init(); Path(sys.argv[1]).write_text(sys.argv[2])"
    literal = "one; two | $(pwd) 'three'"
    argv = [sys.executable, "-c", code, "/workspace/report.txt", literal]
    spec = SandboxSpec("exec", shlex.join(argv), WorkspacePathMap("test", workspace), workspace, "/workspace",
                       20, "none", metadata={**owner, "direct_argv": argv})
    result = asyncio.run(MacOSNativeRuntime().run_once(spec))
    assert result.exit_code == 0, result.stderr
    [artifact] = result.metadata["artifacts"]
    assert artifact in result.stdout
    assert (workspace / artifact).read_text() == literal

    async def follow_up():
        from dataclasses import replace

        runner = MacOSNativeRuntime()
        same_chat = {**owner, 'session_id': 'first'}
        command = "mkdir -p reports && printf 'example' | tr a-z A-Z > reports/first.txt"
        first = await runner.run_once(replace(spec, command=command, metadata=same_chat))
        assert first.exit_code == 0, first.stderr
        assert first.metadata['single_process'] is False
        assert not (workspace / 'reports').exists()
        [published] = first.metadata['artifacts']
        assert (workspace / published).read_text() == 'EXAMPLE'

        command = 'cd /workspace/reports && test "$(cat first.txt)" = EXAMPLE && printf ready > final.txt'
        second = await runner.run_once(replace(spec, command=command, metadata=same_chat))
        assert second.exit_code == 0, second.stderr
        [published] = second.metadata['artifacts']
        assert (workspace / published).read_text() == 'ready'

        other_chat = {**owner, 'session_id': 'second'}
        isolated = await runner.run_once(replace(spec, command='test ! -e reports', metadata=other_chat))
        assert isolated.exit_code == 0, isolated.stderr

    asyncio.run(follow_up())


@pytest.mark.skipif(sys.platform != "darwin", reason="requires native Seatbelt")
def test_desktop_temporary_paths_use_the_same_policy_and_seatbelt_scope(tmp_path, monkeypatch):
    import asyncio
    import shlex
    from tempfile import TemporaryDirectory

    from tcode_agent.server import workdirs
    from tcode_agent.tools.base import ToolContext
    from tcode_agent.tools.builtin.bash import BashTool
    from tcode_agent.tools.builtin.exec import ExecTool

    runtime = tmp_path / "runtime"
    for key, value in {
        "TCODE_WORKDIR": runtime,
        "TCODE_USER_WORKDIRS_ROOT": runtime / "workdirs",
        "TCODE_WORKSPACE_STATE_DB": tmp_path / "workspace.sqlite",
        "TCODE_DESKTOP_MANAGED": "1",
        "TCODE_DESKTOP_NATIVE_READY": "1",
    }.items():
        monkeypatch.setenv(key, str(value))
    monkeypatch.delenv("TCODE_DESKTOP_ALLOW_HOST_TMP", raising=False)
    owner = dict(tenant_id="tenant", user_id="alice", workspace_id="test")
    workdirs.create_user_workdir(str(runtime), "test", tenant_id="tenant", user_id="alice")
    workspace = workdirs.resolve_user_workdir_path(str(runtime), "test", tenant_id="tenant", user_id="alice")
    ctx = ToolContext("temporary-path-test", "message", "build", None, extra={**owner, "workdir": str(workspace)})

    async def run():
        for tool in (ExecTool(), BashTool()):
            private = await tool.execute({
                "backend": "native", "command": 'printf private > "$TMPDIR/entry.txt" && cat "${TMPDIR}/entry.txt"',
            }, ctx)
            assert not private.error and private.output.strip() == "private", private

        tool = ExecTool()
        packaged = await tool.execute({"backend": "native", "command": (
            "cat > 'report notes.py' <<'PY'\n"
            "# Today's export\nfrom pathlib import Path\nPath('report.txt').write_text('ready')\n"
            "PY\npython3 'report notes.py'"
        )}, ctx)
        assert not packaged.error, packaged
        [report] = [path for path in packaged.metadata['artifacts'] if path.endswith('/report.txt')]
        assert (workspace / report).read_text() == 'ready'

        with TemporaryDirectory(prefix="tcode-host-tmp-test-", dir="/private/tmp") as shared:
            canonical = Path(shared) / "entry.txt"
            alias = Path("/tmp") / canonical.parent.name / canonical.name
            write = f"printf shared > {shlex.quote(str(alias))}"
            read = f"cat {shlex.quote(str(canonical))}"
            disabled = await tool.execute({"backend": "native", "command": write}, ctx)
            assert disabled.metadata["execution_skipped"] and "external_write" in disabled.error
            embedded = {"backend": "native", "argv": ["python3", "-c", f"open({str(alias)!r}, 'w').close()"]}
            sandbox_denial = await tool.execute(embedded, ctx)
            assert "PermissionError" in sandbox_denial.output and not canonical.exists(), sandbox_denial

            monkeypatch.setenv("TCODE_DESKTOP_ALLOW_HOST_TMP", "1")
            enabled = await tool.execute({"backend": "native", "command": f"{write} && {read}"}, ctx)
            assert not enabled.error and enabled.output.strip() == "shared", enabled
            assert canonical.read_text() == "shared"

    asyncio.run(run())


@pytest.mark.skipif(
    sys.platform != "darwin" or not os.environ.get("TCODE_TEST_DESKTOP_CONTAINER_IMAGE"),
    reason="requires a locally configured Linux fixture image on macOS",
)
def test_desktop_container_pipeline_and_background_cleanup(tmp_path, monkeypatch):
    import asyncio
    import subprocess

    from tcode_agent.server import workdirs
    from tcode_agent.tools.base import ToolContext
    from tcode_agent.tools.builtin.bash import BashTool
    from tcode_agent.tools.builtin.exec import ExecTool
    from tcode_agent.tools.builtin.process import ProcessTool
    from tcode_agent.tools.builtin.process_runtime import ProcessRuntime

    runtime = tmp_path / "runtime"
    for key, value in {
        "TCODE_WORKDIR": runtime,
        "TCODE_USER_WORKDIRS_ROOT": runtime / "workdirs",
        "TCODE_WORKSPACE_STATE_DB": tmp_path / "workspace.sqlite",
        "TCODE_DESKTOP_MANAGED": "1",
        "TCODE_DESKTOP_NATIVE_READY": "1",
        "TCODE_DESKTOP_CONTAINER_IMAGE": os.environ["TCODE_TEST_DESKTOP_CONTAINER_IMAGE"],
    }.items():
        monkeypatch.setenv(key, str(value))
    owner = dict(tenant_id="tenant", user_id="alice", workspace_id="test")
    workdirs.create_user_workdir(str(runtime), "test", tenant_id="tenant", user_id="alice")
    workspace = workdirs.resolve_user_workdir_path(str(runtime), "test", tenant_id="tenant", user_id="alice")
    ctx = ToolContext("container-test", "message", "build", None, extra={**owner, "workdir": str(workspace)})

    async def run():
        tool = BashTool()
        refused = await tool.execute({"command": "mkdir -p /tmp/tcode-test-never-created"}, ctx)
        assert refused.error and "external_write" in refused.error and "environment_prepare" in refused.error
        assert refused.metadata["execution_skipped"] and refused.metadata["retryable"]
        assert not refused.metadata["terminal_tool_error"]
        command = "printf 'example' | tr a-z A-Z > result.txt"
        result = await tool.execute({"command": command}, ctx)
        assert not result.error, result.error or result.output
        [artifact] = result.metadata["artifacts"]
        assert (workspace / artifact).read_text() == "EXAMPLE"
        assert result.metadata["backend"] == "desktop-linux"

        import hashlib
        from types import SimpleNamespace
        from tcode_agent.guard.deterministic_verifiers import verify_criterion_deterministic
        from tcode_agent.runtime.evidence_ledger import EvidenceLedger
        from tcode_agent.task.outcome_planner import OutcomeContractPlanner

        assert result.metadata["published_outputs"] == [{
            "path": artifact, "size": 7, "sha256": hashlib.sha256(b"EXAMPLE").hexdigest(),
        }]
        call = SimpleNamespace(tool_name="bash", state="completed", arguments={}, metadata=result.metadata)
        ledger = EvidenceLedger.from_messages([
            SimpleNamespace(role="tool", content=result.output, tool_calls=[call]),
        ])
        contract = OutcomeContractPlanner.plan(
            "运行项目管道，生成 result.txt 并给我可打开的文件链接。", workspace_root=str(workspace),
        ).contract
        verification = verify_criterion_deterministic(
            f"[结果](/workspace/{artifact})", contract.success_criteria[0], contract, ledger,
            workspace_root=str(workspace),
        )
        assert verification.status == "pass"
        native = await tool.execute({"command": command, "backend": "native"}, ctx)
        assert not native.error and native.metadata["backend"] == "macos-seatbelt"
        exec_tool = ExecTool()
        version = await exec_tool.execute({"argv": ["node", "--version"]}, ctx)
        assert not version.error and version.metadata["backend"] == "desktop-linux"
        wrapped = await exec_tool.execute({"argv": ["sh", "-c", "printf example | tr a-z A-Z"]}, ctx)
        assert not wrapped.error and wrapped.output.strip() == "EXAMPLE"
        assert wrapped.metadata["backend"] == "desktop-linux"
        (workspace / "serve.py").write_text("""from http.server import BaseHTTPRequestHandler, HTTPServer
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "http://192.168.0.1/")
            self.end_headers()
            return
        content = b'x' * (600 * 1024) if self.path == "/large" else b'{"status":"ready"}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)
HTTPServer(("127.0.0.1", 8765), Handler).serve_forever()
""")
        running = await exec_tool.execute({
            "argv": ["python3", "serve.py"], "service_ports": [8765], "wait": False,
        }, ctx)
        assert not running.error
        identifier = running.metadata["sandbox_job_id"]
        cli = ["docker", "--host", "unix:///var/run/docker.sock"]
        request = {"action": "request", "process_id": running.metadata["process_id"], "port": 8765}
        assert running.metadata["service_ports"] == [8765]
        assert running.metadata["execution_timeout_seconds"] == 1800
        process_tool = ProcessTool()
        try:
            for _ in range(30):
                process = await asyncio.create_subprocess_exec(
                    *cli, "inspect", "--format",
                    "{{.State.Running}} {{.HostConfig.NetworkMode}} {{.HostConfig.ReadonlyRootfs}} "
                    "{{.HostConfig.Privileged}} {{json .HostConfig.PortBindings}}",
                    identifier,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                )
                output, _ = await process.communicate()
                if output.startswith(b"true "):
                    assert output.strip() in {b"true none true false null", b"true none true false {}"}
                    response = await process_tool.execute({**request, "path": "/health"}, ctx)
                    if not response.error:
                        break
                await asyncio.sleep(.1)
            else:
                pytest.fail("background HTTP service never became ready")
            assert response.metadata["status_code"] == 200
            assert response.output.splitlines()[-1] == '{"status":"ready"}'
            redirect = await process_tool.execute({**request, "path": "/redirect"}, ctx)
            assert redirect.metadata["status_code"] == 302
            large = await process_tool.execute({**request, "path": "/large"}, ctx)
            assert large.error and "512 KiB" in large.error
            cross_session = ToolContext("another-session", "message", "build", None, extra=ctx.extra)
            assert (await process_tool.execute(request, cross_session)).error
            undeclared = await process_tool.execute({**request, "port": 8766}, ctx)
            assert undeclared.error and "service_ports=[8766]" in undeclared.error
            assert (await process_tool.execute({**request, "path": "http://127.0.0.1:8765"}, ctx)).error

            import base64
            import httpx
            from fastapi import FastAPI
            from tcode_agent.server.auth import CurrentUserContext
            from tcode_agent.server.desktop_api import desktop_router

            monkeypatch.setenv("TCODE_AUTH_REQUIRED", "1")
            app = FastAPI()
            app.include_router(desktop_router("native-token"))

            @app.middleware("http")
            async def authenticate_test_user(request, call_next):
                request.state.current_user = CurrentUserContext("alice", "tenant", "alice@example.test")
                return await call_next(request)

            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://desktop.test") as client:
                params = {
                    "workspace_id": "test", "session_id": ctx.session_id,
                    "process_id": request["process_id"], "port": request["port"],
                }
                url = "/api/desktop/sandbox-service"
                assert (await client.get(url, params=params)).status_code == 403
                headers = {"X-TCode-Desktop-Native": "native-token"}
                page = await client.get(url, params=params, headers=headers)
                assert page.status_code == 200
                assert base64.b64decode(page.json()["body"]) == b'{"status":"ready"}'
                assert (await client.get(url, params={**params, "session_id": "another-session"}, headers=headers)).status_code == 404
        finally:
            await ProcessRuntime.terminate(running.metadata["process_id"], owner=ProcessRuntime.owner_from_context(ctx))
        assert subprocess.run([*cli, "inspect", identifier], capture_output=True).returncode != 0
        stopped = await process_tool.execute(request, ctx)
        assert stopped.error and "停止" in stopped.error

    asyncio.run(run())
