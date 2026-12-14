import asyncio
from contextlib import asynccontextmanager
import os
import socket
import subprocess
import sys

import pytest

from tcode_agent.server import native_project, project_roots, workdirs
from tcode_agent.tools.base import ToolContext
from tcode_agent.tools.builtin.edit import EditTool
from tcode_agent.tools.builtin.exec import ExecTool
from tcode_agent.tools.builtin.environment_prepare import EnvironmentPrepareTool
from tcode_agent.tools.builtin.process import ProcessTool
from tcode_agent.tools.builtin.read import ReadTool
from tcode_agent.tools.builtin.write import WriteTool
from tcode_agent.workspace.manager import AgentWorkspaceManager


@pytest.mark.skipif(sys.platform != "darwin", reason="requires real macOS Seatbelt")
def test_native_python_can_read_config_through_venv_alias(tmp_path, monkeypatch):
    from tcode_agent.runtime.sandbox import macos_native

    venv = tmp_path / "native-venv"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True)
    alias = tmp_path / "venv-alias"
    alias.symlink_to(venv, target_is_directory=True)
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setattr(macos_native, "native_python_prefix", lambda: alias)
    python = alias / "bin/python"
    monkeypatch.setattr(macos_native, "native_python_executable", lambda: python)

    result = subprocess.run(
        ["/usr/bin/sandbox-exec", "-p", macos_native.profile(work), python, "-I", "-c", "print('ready')"],
        cwd=work, capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ready"


@pytest.mark.skipif(sys.platform != "darwin", reason="requires real macOS Seatbelt")
def test_chat_setup_uses_one_git_worktree_with_no_docker(tmp_path, monkeypatch):
    runtime = str(tmp_path / "runtime")
    for key, value in {
        "TCODE_WORKDIR": runtime, "TCODE_WORKSPACE_STATE_DB": str(tmp_path / "state.sqlite"),
        "TCODE_DESKTOP_MANAGED": "1", "TCODE_DESKTOP_NATIVE_READY": "1",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("TCODE_DESKTOP_CONTAINER_IMAGE", raising=False)
    from tcode_agent.runtime.sandbox import desktop_container

    def docker_unavailable():
        raise AssertionError("native setup touched Docker")

    monkeypatch.setattr(desktop_container, "local_docker_cli", docker_unavailable)
    owner = workdirs.WorkspaceContext("tenant", "alice", "setup-demo")
    workdirs.create_user_workdir(runtime, owner.workspace_id, tenant_id=owner.tenant_id, user_id=owner.user_id)
    managed = workdirs.resolve_user_workdir_path(runtime, owner.workspace_id, tenant_id=owner.tenant_id, user_id=owner.user_id)
    source = tmp_path / "project"
    source.mkdir()
    (source / ".tcode").mkdir()
    secret = tmp_path / "private.txt"
    secret.write_text("private")
    script = source / ".tcode/setup.sh"
    script.write_text(f"""set -eu
test ! -r '{secret}'
test ! -e setup-ran
mkdir -p .venv/bin
printf '#!/bin/sh\\nprintf "native setup ready\\\\n"\\n' > .venv/bin/project-tool
chmod +x .venv/bin/project-tool
printf ready > setup-ran
""")
    (source / ".gitignore").write_text(".venv/\nsetup-ran\n")
    project_roots.attach(runtime, owner, str(source), "rw", primary=True)
    for args in [
        ("init", "-q"), ("add", ".gitignore"),
        ("-c", "user.email=test@example.com", "-c", "user.name=Test", "commit", "-qm", "before setup"),
    ]:
        subprocess.run(["git", "-C", str(source), *args], check=True)
    assert not asyncio.run(native_project.prepare(runtime, owner, "untracked-script"))
    assert native_project.load(runtime, owner, "untracked-script") is None
    for args in [
        ("add", "."),
        ("-c", "user.email=test@example.com", "-c", "user.name=Test", "commit", "-qm", "setup"),
    ]:
        subprocess.run(["git", "-C", str(source), *args], check=True)
    context = ToolContext("native-session", "message", "build", None, extra={
        "workdir": str(managed), "tenant_id": owner.tenant_id, "user_id": owner.user_id,
        "workspace_id": owner.workspace_id,
    })

    async def exercise():
        from unittest.mock import Mock
        from tcode_agent.server.native_execution import prepare_chat_project

        agent = Mock()
        agent._resolve_permission_action.return_value = "allow"
        await prepare_chat_project(agent, "paper-review", runtime, owner, "read-only-profile")
        assert native_project.load(runtime, owner, "read-only-profile") is None
        for rule in ("ask", "deny"):
            agent._resolve_permission_action.return_value = rule
            await prepare_chat_project(agent, "standard", runtime, owner, "restricted-" + rule)
            assert native_project.load(runtime, owner, "restricted-" + rule) is None
        agent._resolve_permission_action.return_value = "allow"
        await prepare_chat_project(agent, "standard", runtime, owner, context.session_id)
        first = native_project.load(runtime, owner, context.session_id)
        try:
            await native_project.prepare(runtime, owner, context.session_id)
            assert native_project.load(runtime, owner, context.session_id).workspace_id == first.workspace_id
            assert first.execution_path != source
            assert not (source / ".venv").exists()
            output = await ExecTool().execute({"command": "project-tool | tr a-z A-Z > result.txt"}, context)
            assert not output.error, output.error or output.output
            [relative] = output.metadata["artifacts"]
            assert (managed / relative.removeprefix("/workspace/")).read_text().strip() == "NATIVE SETUP READY"
            assert not (source / "result.txt").exists()
            assert "NATIVE SETUP READY" in (await ReadTool().execute({"filePath": "result.txt"}, context)).output
            artifact = relative.removeprefix("/workspace/")
            worktree_result = first.execution_path / artifact
            worktree_result.parent.mkdir(parents=True)
            worktree_result.write_text("project result")
            for reference, expected in (("@project/" + artifact, "project result"), (relative, "NATIVE SETUP READY")):
                result = await ReadTool().execute({"filePath": reference}, context)
                assert not result.error and expected in result.output, result
            assert not (await WriteTool().execute({"filePath": "extra.txt", "content": "only worktree"}, context)).error
            extra = first.execution_path / "extra.txt"
            original_inode = extra.stat().st_ino
            assert not (await EditTool().execute({"filePath": "extra.txt", "oldString": "only", "newString": "edited"}, context)).error
            assert extra.read_text() == "edited worktree"
            assert extra.stat().st_ino == original_inode
            assert not (source / "extra.txt").exists()
        finally:
            AgentWorkspaceManager.cleanup(first, force=True)

        script.write_text("echo setup-broken >&2\nexit 9\n")
        subprocess.run(["git", "-C", str(source), "add", "."], check=True)
        subprocess.run(["git", "-C", str(source), "-c", "user.email=test@example.com", "-c", "user.name=Test",
                        "commit", "-qm", "failing setup"], check=True)
        with pytest.raises(ValueError, match="setup-broken"):
            await native_project.prepare(runtime, owner, "broken-session")
        assert native_project.load(runtime, owner, "broken-session") is None

        plain = managed / "checkout"
        plain.mkdir()
        (plain / "README.md").write_text("Create health.txt and start Python's local HTTP server.")
        for args in [
            ("init", "-q"), ("add", "."),
            ("-c", "user.email=test@example.com", "-c", "user.name=Test", "commit", "-qm", "initial"),
        ]:
            subprocess.run(["git", "-C", str(plain), *args], check=True)
        calls = []

        async def approve(tool_name, details):
            assert tool_name == "environment_prepare"
            calls.append(details)
            return True

        explicit = ToolContext("plain-session", "message", "build", None, extra={
            **context.extra, "agent_permission": {"exec": "ask"}, "__permission_prompt__": approve,
        })
        online = os.environ.get("TCODE_TEST_NATIVE_PACKAGE_NETWORK") == "1"
        setup_command = "printf ready > health.txt"
        if online:
            setup_command = (
                "set -e; python3 -m venv .venv; .venv/bin/python -m pip install --no-deps --retries 0 idna==3.10; "
                ".venv/bin/python -c 'import idna; assert idna.__version__ == \"3.10\"'; " + setup_command
            )
        result = await EnvironmentPrepareTool().execute({
            "ecosystem": "native", "project": str(plain), "setup_command": setup_command,
            "setup_hosts": ["pypi.org", "files.pythonhosted.org"] if online else [],
        }, explicit)
        assert not result.error, result.error
        assert calls[0]["command"] == setup_command
        assert calls[0]["workdir"] == str(plain)
        if online:
            assert calls[1]["operation"] == "download_dependencies"
        checkout = native_project.load(runtime, owner, explicit.session_id)
        try:
            with socket.socket() as reservation:
                reservation.bind(("127.0.0.1", 0))
                port = reservation.getsockname()[1]
            serving = await ExecTool().execute({
                "backend": "native", "wait": False, "service_ports": [port],
                "argv": ["python3", "-m", "http.server", str(port), "--bind", "127.0.0.1"],
            }, explicit)
            assert not serving.error, serving.error
            process_id = serving.metadata["process_id"]
            try:
                for _ in range(30):
                    response = await ProcessTool().execute(
                        {"action": "request", "process_id": process_id, "port": port, "path": "/health.txt"}, explicit,
                    )
                    if not response.error:
                        break
                    await asyncio.sleep(.1)
                assert not response.error and "HTTP 200" in response.output and "ready" in response.output, response.error
            finally:
                await ProcessTool().execute({"action": "terminate", "process_id": process_id}, explicit)
            assert not (plain / "health.txt").exists()
        finally:
            native_project.cleanup(runtime, owner, explicit.session_id)
            assert not checkout.worktree_path.exists()
            assert native_project.load(runtime, owner, explicit.session_id) is None

        # A repository nested inside the second grant stays isolated for all file tools.
        secondary = tmp_path / "secondary"
        secondary.mkdir()
        repo = secondary / "repo"
        subprocess.run(["git", "clone", "-q", str(plain), str(repo)], check=True)
        grant = project_roots.attach(runtime, owner, str(secondary), "rw")
        selected = f"@roots/{grant['root_id']}/repo"
        result = await EnvironmentPrepareTool().execute({
            "ecosystem": "native", "project": selected, "setup_command": "printf setup > note.txt",
        }, explicit)
        assert not result.error, result.error
        try:
            from tcode_agent.tools.builtin.glob import GlobTool
            path = selected + "/note.txt"
            found = await GlobTool().execute({"pattern": "note.txt"}, explicit)
            assert found.output.strip() == path, found.output
            assert "setup" in (await ReadTool().execute({"filePath": path}, explicit)).output
            written = await WriteTool().execute({"filePath": path, "content": "isolated"}, explicit)
            assert not written.error, written.error
            for directory in (None, selected):
                args = {"argv": ["cat", "note.txt"]}
                if directory:
                    args["workdir"] = directory
                result = await ExecTool().execute(args, explicit)
                assert not result.error and "isolated" in result.output, result.error
            assert not (repo / "note.txt").exists()
            isolated = native_project.load(runtime, owner, explicit.session_id).worktree_path
            project_roots.unlink(runtime, owner, grant["root_id"])
            with pytest.raises(ValueError, match="未授权"):
                native_project.load(runtime, owner, explicit.session_id)
            assert not (source / "note.txt").exists()
        finally:
            native_project.cleanup(runtime, owner, explicit.session_id)

        assert not isolated.exists()

        if not online:
            from tcode_agent.runtime.sandbox import network_proxy

            requests = []

            async def tunnel(reader, writer):
                requests.append(await reader.readuntil(b"\r\n\r\n"))
                writer.write(b"HTTP/1.0 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                await writer.drain()
                writer.close()
                await writer.wait_closed()

            @asynccontextmanager
            async def fixture_proxy(hosts, *, max_bytes):
                assert hosts == {"pypi.org"}
                async with await asyncio.start_server(tunnel, "127.0.0.1", 0) as listener:
                    port = listener.sockets[0].getsockname()[1]
                    yield network_proxy.NetworkProxy(port, f"http://127.0.0.1:{port}")

            monkeypatch.setattr(network_proxy, "authorized_https_proxy", fixture_proxy)
            request = {
                "ecosystem": "native", "project": str(plain), "setup_hosts": ["pypi.org"],
                "setup_command": 'test -n "$HTTPS_PROXY" && /usr/bin/curl -qsS --proxy "$HTTPS_PROXY" '
                                 'https://pypi.org/ 2>&1 | grep "403"',
            }
            explicit.extra["__permission_prompt__"] = lambda _, details: details["operation"] != "download_dependencies"
            rejected = await EnvironmentPrepareTool().execute(request, explicit)
            assert "未获授权" in rejected.error
            assert not requests
            explicit.extra["__permission_prompt__"] = approve
            result = await EnvironmentPrepareTool().execute(request, explicit)
            try:
                assert not result.error, result.error
                assert requests and requests[0].startswith(b"CONNECT pypi.org:443 ")
            finally:
                native_project.cleanup(runtime, owner, explicit.session_id)

    asyncio.run(exercise())
