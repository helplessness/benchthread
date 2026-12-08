import asyncio
import json
import os
from pathlib import Path
import sys
from unittest.mock import AsyncMock

import pytest

from tcode_agent.runtime.sandbox.container_environment import purge_container_environments
from tcode_agent.runtime.sandbox import dockerfile_environment
from tcode_agent.runtime.sandbox.dockerfile_environment import builtin_dockerfile, project_build
from tcode_agent.server import workdirs
from tcode_agent.server.desktop_permissions import request_user_approval
from tcode_agent.server.state import ServerState
from tcode_agent.tools.base import ToolContext
from tcode_agent.tools.builtin.environment_prepare import EnvironmentPrepareTool
from tcode_agent.tools.builtin.exec import ExecTool


def test_build_declaration_accepts_project_relative_context_and_blocks_escape():
    project = Path("sample")
    declaration = project / ".devcontainer/devcontainer.json"
    dockerfile, context, args = project_build({
        "build": {"dockerfile": "Dockerfile", "context": "..", "target": "final", "args": {"MODE": "test"}},
    }, declaration, project)
    assert (dockerfile, context, args) == (
        "sample/.devcontainer/Dockerfile", "sample", ["--target", "final", "--build-arg", "MODE=test"],
    )
    with pytest.raises(ValueError, match="超出项目"):
        project_build({"build": {"context": "../.."}}, declaration, project)
    with pytest.raises(ValueError, match="保留参数"):
        project_build({"build": {"args": {"BUILDKIT_SYNTAX": "external/frontend"}}}, declaration, project)
    assert builtin_dockerfile(b"# syntax=docker/dockerfile:1\nFROM scratch\n") == b"\nFROM scratch\n"
    with pytest.raises(ValueError, match="构建前端"):
        builtin_dockerfile(b"# syntax=example.invalid/frontend\nFROM scratch\n")


@pytest.mark.parametrize("compose", [False, True], ids=["dockerfile", "compose"])
def test_build_rejects_explicit_denial_and_waits_for_approval(tmp_path, monkeypatch, compose):
    runtime = tmp_path / "runtime"
    for key, value in {
        "TCODE_WORKDIR": runtime, "TCODE_USER_WORKDIRS_ROOT": runtime / "workdirs",
        "TCODE_WORKSPACE_STATE_DB": tmp_path / "workspace.sqlite", "TCODE_DESKTOP_MANAGED": "1",
        "TCODE_DESKTOP_NATIVE_READY": "1", "TCODE_DESKTOP_CONTAINER_IMAGE": "fixture:local",
        "TCODE_DESKTOP_CONTAINER_PROFILES": "{}",
    }.items():
        monkeypatch.setenv(key, str(value))
    owner = dict(tenant_id="tenant", user_id="alice", workspace_id="build-approval-test")
    workdirs.create_user_workdir(str(runtime), "build-approval-test", tenant_id="tenant", user_id="alice")
    workspace = workdirs.resolve_user_workdir_path(str(runtime), "build-approval-test", tenant_id="tenant", user_id="alice")
    definition = "FROM scratch\nLABEL fixture=approved\n"
    (workspace / "Dockerfile").write_text(definition)
    (workspace / "compose.yaml").write_text("services: {web: {build: .}}\n")
    args = {"ecosystem": "linux", **(
        {"compose_files": ["compose.yaml"], "compose_service": "web"} if compose else {"dockerfile": "Dockerfile"}
    )}
    docker = AsyncMock(side_effect=AssertionError("Docker must not launch while denied or waiting"))
    monkeypatch.setattr(dockerfile_environment, "_docker", docker)
    monkeypatch.setattr(dockerfile_environment, "local_docker_cli", lambda: ["fixture-docker"])
    monkeypatch.setattr(dockerfile_environment, "desktop_image_id", AsyncMock(return_value="sha256:" + "1" * 64))
    monkeypatch.setattr(dockerfile_environment, "container_environment", AsyncMock(side_effect=ValueError("cache miss")))

    async def run():
        tool = EnvironmentPrepareTool()
        session = f"build-fixture-{compose}"
        events = asyncio.Queue()

        async def prompt(tool_name, details):
            return await request_user_approval(session, tool_name, details, send=events.put)

        context = ToolContext(session, "message", "build", asyncio.Event(), extra={
            **owner, "workdir": str(workspace), "agent_permission": {"exec": "deny"},
            "__permission_prompt__": prompt,
        })
        denied = await tool.execute(args, context)
        assert "不允许" in denied.error
        assert ServerState.pending_permission_request(session) is None
        assert events.empty()
        docker.assert_not_awaited()

        context.extra["agent_permission"]["exec"] = "ask"
        pending = asyncio.create_task(tool.execute(args, context))
        try:
            request = await asyncio.wait_for(events.get(), 3)
            assert request["tool_name"] == "environment_prepare"
            assert request["arguments"] == {
                "operation": "build_dockerfile", "sandbox_escalation": "environment_prepare",
                "path": "Dockerfile", "workdir": str(workspace), "dockerfile": definition,
                "options": [], "runtime": "default", "network": "none",
            }
            assert ServerState.pending_permission_request(session) == request
            assert not pending.done()
            docker.assert_not_awaited()
            assert ServerState.resolve_permission_future(session, request["request_id"], "reject")
            assert "未获授权" in (await pending).error
            assert ServerState.pending_permission_request(session) is None
            docker.assert_not_awaited()
        finally:
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)

    asyncio.run(run())


@pytest.mark.skipif(
    sys.platform != "darwin" or not os.environ.get("TCODE_TEST_DESKTOP_CONTAINER_IMAGE"),
    reason="requires the local desktop Docker Buildx environment",
)
def test_build_project_image_and_execute_in_real_desktop_container(tmp_path, monkeypatch):
    runtime = tmp_path / "runtime"
    image = os.environ["TCODE_TEST_DESKTOP_CONTAINER_IMAGE"]
    for key, value in {
        "TCODE_WORKDIR": runtime, "TCODE_USER_WORKDIRS_ROOT": runtime / "workdirs",
        "TCODE_WORKSPACE_STATE_DB": tmp_path / "workspace.sqlite", "TCODE_DESKTOP_MANAGED": "1",
        "TCODE_DESKTOP_NATIVE_READY": "1", "TCODE_DESKTOP_CONTAINER_IMAGE": image,
    }.items():
        monkeypatch.setenv(key, str(value))
    owner = dict(tenant_id="tenant", user_id="alice", workspace_id="build-test")
    workdirs.create_user_workdir(str(runtime), "build-test", tenant_id="tenant", user_id="alice")
    workspace = workdirs.resolve_user_workdir_path(str(runtime), "build-test", tenant_id="tenant", user_id="alice")
    project = workspace / "project"
    configuration = project / ".devcontainer"
    configuration.mkdir(parents=True)
    (configuration / "devcontainer.json").write_text(json.dumps({
        "build": {"dockerfile": "Dockerfile", "context": "..", "target": "final", "args": {"MODE": "verified"}},
    }))
    definition = configuration / "Dockerfile"
    dockerfile = f"""# syntax=docker/dockerfile:1
FROM {image} AS prep
USER root
ARG MODE
COPY . /inputs
RUN test ! -e /inputs/excluded.txt && test ! -e /inputs/.env && test "$(wc -l </proc/net/route)" = 1 && /inputs/build.sh "$MODE"
FROM {image} AS final
COPY --from=prep /tmp/output /usr/share/tcode-build-output
"""
    definition.write_text(dockerfile)
    (project / ".dockerignore").write_text("excluded.txt\n")
    (project / "excluded.txt").write_text("unneeded")
    (project / ".env").write_text("hidden")
    (project / "input.txt").write_text("fixture")
    (project / "build.sh").write_text("""#!/bin/sh
cat /inputs/input.txt > /tmp/output
printf ' %s' "$1" >> /tmp/output
""")
    (project / "build.sh").chmod(0o755)
    approval = AsyncMock(return_value="once")
    context = ToolContext("dockerfile-session", "message", "build", None, extra={
        **owner, "workdir": str(workspace), "agent_permission": {"exec": "ask"},
        "__permission_prompt__": approval,
    })

    async def run():
        tool = EnvironmentPrepareTool()
        args = {"ecosystem": "linux", "project": "project"}
        try:
            derived = await tool.execute(args, context)
            assert not derived.error, derived.error
            reused = await tool.execute(args, context)
            assert not reused.error and reused.metadata["reused"]
            assert reused.metadata["environment"] == derived.metadata["environment"]
            approval.assert_awaited_once()
            assert approval.call_args.args[1]["dockerfile"] == builtin_dockerfile(dockerfile.encode()).decode()
            assert approval.call_args.args[1]["options"] == ["--target", "final", "--build-arg", "MODE=verified"]

            output = await ExecTool().execute({
                "argv": ["cp", "/usr/share/tcode-build-output", "build-result.txt"],
                "backend": "linux", "environment": derived.metadata["environment"],
            }, context)
            assert not output.error, output.error or output.output
            [published] = output.metadata["artifacts"]
            assert (workspace / published).read_text() == "fixture verified"

            definition.write_text(f"FROM {image} AS final\nADD https://example.invalid/outside /tmp/outside\n")
            blocked = await tool.execute(args, context)
            assert blocked.error and "denied by policy" in blocked.error
        finally:
            await purge_container_environments(workspace)

    asyncio.run(run())
