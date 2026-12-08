import asyncio
import json
import os
from pathlib import Path
import sys

import pytest

from tcode_agent.runtime.sandbox.container_environment import _docker, purge_container_environments
from tcode_agent.runtime.sandbox.desktop_container import local_docker_cli
from tcode_agent.runtime.sandbox.project_setup import project_setup_script
from tcode_agent.server import workdirs
from tcode_agent.tools.base import ToolContext
from tcode_agent.tools.builtin.environment_prepare import EnvironmentPrepareTool
from tcode_agent.tools.builtin.exec import ExecTool
from tcode_agent.tools.builtin.write import WriteTool


def test_setup_rejects_invalid_hook_arguments_and_wait_target():
    with pytest.raises(ValueError, match="非空字符串"):
        project_setup_script({"onCreateCommand": {"invalid": []}}, Path("project"))
    with pytest.raises(ValueError, match="waitFor"):
        project_setup_script({"waitFor": "postAttachCommand"}, Path("project"))


@pytest.mark.skipif(
    sys.platform != "darwin" or not os.environ.get("TCODE_TEST_DESKTOP_CONTAINER_IMAGE"),
    reason="requires desktop Docker",
)
def test_real_create_hooks_run_offline_cache_outputs_and_retry_atomically(tmp_path, monkeypatch):
    image = os.environ["TCODE_TEST_DESKTOP_CONTAINER_IMAGE"]
    runtime = tmp_path / "runtime"
    for key, value in {
        "TCODE_WORKDIR": runtime, "TCODE_USER_WORKDIRS_ROOT": runtime / "workdirs",
        "TCODE_WORKSPACE_STATE_DB": tmp_path / "workspace.sqlite", "TCODE_DESKTOP_MANAGED": "1",
        "TCODE_DESKTOP_NATIVE_READY": "1", "TCODE_DESKTOP_CONTAINER_IMAGE": image,
    }.items():
        monkeypatch.setenv(key, str(value))
    owner = {"tenant_id": "tenant", "user_id": "alice", "workspace_id": "setup-test"}
    workdirs.create_user_workdir(str(runtime), "setup-test", tenant_id="tenant", user_id="alice")
    workspace = workdirs.resolve_user_workdir_path(str(runtime), "setup-test", tenant_id="tenant", user_id="alice")
    project = workspace / "project"
    config = project / ".devcontainer" / "devcontainer.json"
    config.parent.mkdir(parents=True)
    (project / "setup.sh").write_text(
        "#!/bin/sh\nset -eu\ntest \"$(wc -l </proc/net/route)\" = 1\n"
        "test ! -e .env\ntest -x ./setup.sh\n"
        "mkdir -p empty node_modules/.bin\n"
        "printf 'first' > seed.txt\nprintf 'private' > node_modules/value\n"
        "ln -s ../value node_modules/.bin/value\n"
    )
    (project / "setup.sh").chmod(0o755)
    (project / ".env").write_text("not copied")
    source = project / "source.txt"
    source.write_text("original")
    declaration = {
        "image": image,
        "onCreateCommand": ["./setup.sh"],
        "updateContentCommand": {
            "check": "test -d empty && test \"$(cat node_modules/.bin/value)\" = private",
            "seed": "printf ' second' >> seed.txt",
        },
        "postCreateCommand": "printf ' third' >> seed.txt && test -f enable.txt && rm source.txt",
    }
    config.write_text(json.dumps(declaration))
    approvals = []

    async def approve(tool_name, details):
        assert tool_name == "environment_prepare"
        assert details["operation"] == "run_project_setup"
        assert details["workdir"] == "/workspace/project"
        approvals.append(details)
        return True

    context = ToolContext("setup-session", "message", "build", None, extra={
        **owner, "workdir": str(workspace), "agent_permission": {"exec": "ask"}, "__permission_prompt__": approve,
    })

    async def run():
        setup = EnvironmentPrepareTool()
        parameters = {"ecosystem": "linux", "project": "project"}
        cache = workspace / ".tcode/runtime/linux-environments"
        try:
            failed = await setup.execute(parameters, context)
            assert failed.error and "项目初始化失败" in failed.error and "postCreateCommand" in failed.error
            assert not list(cache.glob("*.setup"))
            assert not list(cache.glob(".setup-stage-*"))
            assert not (project / "seed.txt").exists()

            (project / "enable.txt").touch()
            ready = await setup.execute(parameters, context)
            assert not ready.error, ready.error
            reused = await setup.execute(parameters, context)
            assert not reused.error and reused.metadata["reused"]
            assert reused.metadata["environment"] == ready.metadata["environment"]
            assert len(approvals) == 2
            assert all(item["command"] == project_setup_script(declaration, Path("project")) for item in approvals)

            command = {
                "command": "test ! -e project/source.txt && test -d project/empty && "
                           "test \"$(cat project/node_modules/.bin/value)\" = private && "
                           "cat project/seed.txt > answer.txt",
                "backend": "linux", "environment": ready.metadata["environment"],
            }
            output = await ExecTool().execute(command, context)
            assert not output.error, output.error or output.output
            [published] = output.metadata["artifacts"]
            assert (workspace / published).read_text() == "first second third"
            assert not (project / "seed.txt").exists()
            assert source.read_text() == "original"

            write = await WriteTool().execute({"filePath": "delivery/check.txt", "content": "direct"}, context)
            assert not write.error, write.error
            [receipt] = write.metadata["published_outputs"]
            assert receipt["path"] == "delivery/check.txt" and receipt["size"] == 6

            source.write_text("changed")
            stale = await ExecTool().execute(command, context)
            assert "项目文件在初始化后已变更" in stale.error

            explicit = await setup.execute({
                **parameters, "setup_command": ["sh", "-c", "printf standalone > standalone.txt"],
            }, context)
            assert not explicit.error, explicit.error
            check = await ExecTool().execute({
                **command, "command": "cat project/standalone.txt", "environment": explicit.metadata["environment"],
            }, context)
            assert not check.error and "standalone" in check.output

            context.abort = asyncio.Event()
            cancelled = asyncio.create_task(setup.execute({
                **parameters, "setup_command": "hostname > running.txt && sleep 60",
            }, context))
            try:
                async with asyncio.timeout(10):
                    while not (markers := list(cache.glob(".setup-stage-*/work/project/running.txt"))):
                        await asyncio.sleep(0.05)
                    container = markers[0].read_text().strip()
                    while not container:
                        await asyncio.sleep(0.05)
                        container = markers[0].read_text().strip()
            finally:
                context.abort.set()
                aborted = await cancelled
            assert "任务已取消" in aborted.error
            assert not list(cache.glob(".setup-stage-*"))
            with pytest.raises(ValueError):
                await _docker(local_docker_cli(), "inspect", "--type", "container", container)
        finally:
            await purge_container_environments(workspace)
        assert not list(cache.glob("*.setup"))

    asyncio.run(run())
