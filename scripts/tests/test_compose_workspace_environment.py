import asyncio
import os
import sys
from unittest.mock import AsyncMock

import pytest

from tcode_agent.runtime.sandbox.compose_environment import parse_compose
from tcode_agent.runtime.sandbox.container_environment import _docker, purge_container_environments
from tcode_agent.runtime.sandbox.desktop_container import local_docker_cli
from tcode_agent.server import workdirs
from tcode_agent.tools.base import ToolContext
from tcode_agent.tools.builtin.environment_prepare import EnvironmentPrepareTool
from tcode_agent.tools.builtin.exec import ExecTool
from tcode_agent.tools.builtin.process import ProcessTool


def test_compose_rejects_privileged_fields_and_cycles():
    with pytest.raises(ValueError, match="privileged"):
        parse_compose([b"services: {web: {image: app, privileged: true}}"], "web")
    with pytest.raises(ValueError, match="不能依赖"):
        parse_compose([b"services: {web: {image: app, depends_on: [db]}, db: {image: db, depends_on: [web]}}"], "web")
    with pytest.raises(ValueError, match="锚点"):
        parse_compose([b"services: {web: &unsafe {image: app}, db: *unsafe}"], "web")


@pytest.mark.skipif(
    sys.platform != "darwin" or not os.environ.get("TCODE_TEST_DESKTOP_CONTAINER_IMAGE"),
    reason="requires desktop Docker",
)
def test_real_compose_resolves_service_health_delivers_file_and_cleans_up(tmp_path, monkeypatch):
    image = os.environ["TCODE_TEST_DESKTOP_CONTAINER_IMAGE"]
    runtime = tmp_path / "runtime"
    for key, value in {
        "TCODE_WORKDIR": runtime, "TCODE_USER_WORKDIRS_ROOT": runtime / "workdirs",
        "TCODE_WORKSPACE_STATE_DB": tmp_path / "workspace.sqlite", "TCODE_DESKTOP_MANAGED": "1",
        "TCODE_DESKTOP_NATIVE_READY": "1", "TCODE_DESKTOP_CONTAINER_IMAGE": image,
    }.items():
        monkeypatch.setenv(key, str(value))
    owner = {"tenant_id": "tenant", "user_id": "alice", "workspace_id": "compose-test"}
    workdirs.create_user_workdir(str(runtime), "compose-test", tenant_id="tenant", user_id="alice")
    workspace = workdirs.resolve_user_workdir_path(str(runtime), "compose-test", tenant_id="tenant", user_id="alice")
    project = workspace / "project"
    configuration = project / ".devcontainer" / "devcontainer.json"
    configuration.parent.mkdir(parents=True)
    configuration.write_text('{"dockerComposeFile":["../compose.yaml","../compose.override.yaml"],"service":"web"}')
    (project / "Dockerfile").write_text(f"FROM {image}\nENV FIXTURE_BUILD=verified\n")
    (project / "compose.yaml").write_text(f"""
services:
  web:
    build: .
    environment:
      OUTPUT_NAME: result.txt
    depends_on:
      peer:
        condition: service_healthy
      check:
        condition: service_completed_successfully
  check:
    image: {image}
    entrypoint: [python3, -c]
    command: ['print("one-shot ready")']
  peer:
    image: {image}
    entrypoint: [/bin/sh, -c]
    command:
      - printf "%s" "$RESULT_TEXT" > /tmp/payload && exec python3 -m http.server 8123 --directory /tmp
    environment:
      RESULT_TEXT: unmerged
    healthcheck:
      test: [CMD, python3, -c, "import urllib.request; urllib.request.urlopen('http://localhost:8123/payload')"]
      interval: 100ms
      timeout: 1s
      retries: 5
""")
    (project / "compose.override.yaml").write_text("services: {peer: {environment: {RESULT_TEXT: prepared}}}")
    approval = AsyncMock(return_value="once")
    context = ToolContext("compose-session", "message", "build", None, extra={
        **owner, "workdir": str(workspace), "agent_permission": {"network": "ask", "exec": "ask"},
        "__permission_prompt__": approval,
    })

    async def run():
        tool = EnvironmentPrepareTool()
        args = {"ecosystem": "linux", "project": "project"}
        try:
            ready = await tool.execute(args, context)
            assert not ready.error, ready.error
            reused = await tool.execute(args, context)
            assert not reused.error and reused.metadata["reused"]
            assert reused.metadata["environment"] == ready.metadata["environment"]
            approval.assert_awaited_once()
            assert approval.call_args.args[1]["dockerfile"] == (project / "Dockerfile").read_text()
            output = await ExecTool().execute({
                "backend": "linux", "environment": ready.metadata["environment"],
                "argv": ["python3", "-c", """
import os
from pathlib import Path
from urllib.request import urlopen
assert Path.cwd() == Path('/workspace/project')
assert os.environ['FIXTURE_BUILD'] == 'verified'
assert all(line.split()[1] != '00000000' for line in Path('/proc/net/route').read_text().splitlines()[1:])
Path(os.environ['OUTPUT_NAME']).write_bytes(urlopen('http://peer:8123/payload').read())
"""],
            }, context)
            assert not output.error, output.error or output.output
            [published] = output.metadata["artifacts"]
            assert (workspace / published).read_text() == "prepared"
            assert not (project / "result.txt").exists()
            job = output.metadata["sandbox_job_id"]
            cli = local_docker_cli()
            assert not await _docker(cli, "ps", "-aq", "--filter", f"name={job}")
            assert not await _docker(cli, "network", "ls", "-q", "--filter", f"name={job}-net")

            curl = await ExecTool().execute({
                "backend": "linux", "environment": ready.metadata["environment"],
                "argv": ["curl", "--fail", "--silent", "http://peer:8123/payload"],
            }, context)
            assert not curl.error and curl.output.strip() == "prepared"
            missing = await ExecTool().execute({
                "backend": "linux", "environment": "linux-compose-" + "0" * 64,
                "argv": ["curl", "http://peer:8123/payload"],
            }, context)
            assert missing.error and "无法加载 Compose 环境" in missing.error

            background = await ExecTool().execute({
                "backend": "linux", "environment": ready.metadata["environment"],
                "argv": ["sleep", "60"], "wait": False,
            }, context)
            assert not background.error
            job = background.metadata["sandbox_job_id"]
            try:
                async with asyncio.timeout(15):
                    while not await _docker(cli, "ps", "-q", "--filter", f"name=^/{job}$"):
                        await asyncio.sleep(0.1)
            finally:
                stopped = await ProcessTool().execute({
                    "action": "terminate", "process_id": background.metadata["process_id"],
                }, context)
            assert not stopped.error, stopped.error
            assert not await _docker(cli, "ps", "-aq", "--filter", f"name={job}")
            assert not await _docker(cli, "network", "ls", "-q", "--filter", f"name={job}-net")

            (project / "compose.override.yaml").write_text(
                "services: {check: {command: ['raise SystemExit(4)']}}",
            )
            broken = await tool.execute({
                **args, "compose_files": ["compose.yaml", "compose.override.yaml"], "compose_service": "web",
            }, context)
            assert not broken.error, broken.error
            failed = await ExecTool().execute({
                "backend": "linux", "environment": broken.metadata["environment"], "argv": ["false"],
            }, context)
            assert "Compose 服务 check 未就绪" in failed.output
            job = failed.metadata["sandbox_job_id"]
            assert not await _docker(cli, "ps", "-aq", "--filter", f"name={job}")
            assert not await _docker(cli, "network", "ls", "-q", "--filter", f"name={job}-net")
        finally:
            await purge_container_environments(workspace)

    asyncio.run(run())
