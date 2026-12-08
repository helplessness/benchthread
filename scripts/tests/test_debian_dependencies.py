import asyncio
import os
import sys

import pytest

from tcode_agent.runtime.sandbox.container_environment import purge_container_environments
from tcode_agent.runtime.sandbox.debian_dependencies import debian_packages, package_downloads
from tcode_agent.server import workdirs
from tcode_agent.tools.base import ToolContext
from tcode_agent.tools.builtin.environment_prepare import EnvironmentPrepareTool
from tcode_agent.tools.builtin.exec import ExecTool


def test_debian_plan_accepts_only_signed_archive_sha256_entries():
    digest = "f" * 64
    plan = f"'file:/mirror/pool/main/j/jq/jq_1.2%2bb1_arm64.deb' jq.deb 10 SHA256:{digest}"
    assert package_downloads(plan) == [
        ("https://deb.debian.org/debian/pool/main/j/jq/jq_1.2%2Bb1_arm64.deb", 10, digest),
    ]
    for unsafe in (
        plan.replace("file:/mirror", "https://outside.example"),
        plan.replace("/main/j", "/main/%2E%2E"),
        plan.replace("SHA256:", "MD5Sum:"),
        plan.replace(" 10 ", " 67108865 "),
    ):
        with pytest.raises(ValueError):
            package_downloads(unsafe)


def test_bad_debian_package_names_rejected_before_docker():
    with pytest.raises(ValueError, match="Debian 包名"):
        asyncio.run(debian_packages("default", ["--allow-unauthenticated"], approve_network=None, assert_active=None))


@pytest.mark.skipif(
    sys.platform != "darwin" or not os.environ.get("TCODE_TEST_APT_NETWORK")
    or not os.environ.get("TCODE_TEST_DESKTOP_CONTAINER_IMAGE"),
    reason="requires a local Debian Docker image and access to the public signed archive",
)
def test_debian_package_live_resolution_approval_and_run(tmp_path, monkeypatch):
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
    owner = dict(tenant_id="tenant", user_id="alice", workspace_id="apt-test")
    workdirs.create_user_workdir(str(runtime), "apt-test", tenant_id="tenant", user_id="alice")
    workspace = workdirs.resolve_user_workdir_path(str(runtime), "apt-test", tenant_id="tenant", user_id="alice")
    context = ToolContext("apt-test", "message", "build", None, extra={**owner, "workdir": str(workspace)})

    async def run():
        tool = EnvironmentPrepareTool()
        args = {"ecosystem": "linux", "apt_packages": ["jq"]}
        command = await ExecTool().execute({"command": "apt-get install jq", "backend": "linux"}, context)
        assert command.error and "environment_prepare" in command.error
        assert command.metadata["execution_skipped"] and not command.metadata["terminal_tool_error"]
        refused = await tool.execute(args, context)
        assert refused.error and "未获授权" in refused.error

        async def approve(tool_name, details):
            assert tool_name == "environment_prepare"
            assert details["operation"] == "download_dependencies"
            assert "deb.debian.org" in details["hosts"] and "jq" in details["packages"]
            return True

        async def unexpected_approval(*_):
            pytest.fail("a network-denied workspace must not ask for escalation")

        context.extra["command_policy"] = {"allow_network": False}
        context.extra["__permission_prompt__"] = unexpected_approval
        denied = await tool.execute(args, context)
        assert denied.error and "未获授权" in denied.error
        context.extra.pop("command_policy")
        context.extra["__permission_prompt__"] = approve
        try:
            prepared = await tool.execute(args, context)
            assert not prepared.error, prepared.error
            result = await ExecTool().execute({
                "command": "jq --version > jq-version.txt", "backend": "linux",
                "environment": prepared.metadata["environment"],
            }, context)
            assert not result.error, result.error or result.output
            [file] = result.metadata["artifacts"]
            assert (workspace / file).read_text().startswith("jq-")
        finally:
            await purge_container_environments(workspace)

    asyncio.run(run())
