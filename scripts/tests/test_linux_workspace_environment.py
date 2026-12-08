import asyncio
import io
import os
import subprocess
import sys
import tarfile

import pytest

from tcode_agent.runtime.sandbox.container_environment import (
    _reference,
    container_environment,
    devcontainer_runtime,
)
from tcode_agent.runtime.sandbox.macos_native import MacOSNativeRuntime, copy_tree
from tcode_agent.server import workdirs
from tcode_agent.tools.base import ToolContext
from tcode_agent.tools.builtin.environment_prepare import EnvironmentPrepareTool
from tcode_agent.tools.builtin.exec import ExecTool


def deb_fixture(dependencies=""):
    def member(name, data, mode):
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode="w:gz") as archive:
            item = tarfile.TarInfo(name)
            item.size = len(data)
            item.mode = mode
            archive.addfile(item, io.BytesIO(data))
        return stream.getvalue()

    control = (
        "Package: tcode-system-fixture\nVersion: 1.0\nArchitecture: all\n"
        "Maintainer: TCode <test@example.test>\nDescription: Local test fixture\n" + dependencies
    ).encode()
    members = {
        "debian-binary": b"2.0\n",
        "control.tar.gz": member("./control", control, 0o644),
        "data.tar.gz": member("./usr/bin/tcode-system-fixture", b"#!/bin/sh\nprintf 'system dependency ready\\n'\n", 0o755),
    }
    archive = bytearray(b"!<arch>\n")
    for name, content in members.items():
        archive.extend(f"{name + '/':16}{0:<12}{0:<6}{0:<6}{'100644':<8}{len(content):<10}`\n".encode())
        archive.extend(content)
        if len(content) % 2:
            archive.extend(b"\n")
    return bytes(archive)


def test_devcontainer_selects_only_trusted_images(monkeypatch):
    monkeypatch.delenv("TCODE_DESKTOP_CONTAINER_IMAGE", raising=False)
    monkeypatch.setenv("TCODE_DESKTOP_CONTAINER_PROFILES", '{"node":"fixture:linux"}')
    assert devcontainer_runtime(b'{// image\n"image": "fixture:linux",}', "") == "node"
    with pytest.raises(ValueError, match="可信工具链"):
        devcontainer_runtime(b'{"image": "untrusted:latest"}', "")
    with pytest.raises(ValueError, match="尚未支持"):
        devcontainer_runtime(b'{"image":"fixture:linux","initializeCommand":"touch file"}', "")


def test_project_snapshot_exposes_devcontainer_manifests_and_debian_packages(tmp_path):
    source = tmp_path / "source"
    target = tmp_path / "target"
    (source / ".devcontainer").mkdir(parents=True)
    target.mkdir()
    (source / ".devcontainer/devcontainer.json").write_text("{}")
    (source / ".devcontainer/system-packages.txt").write_text("package.deb")
    (source / ".devcontainer/package.deb").write_bytes(b"provisioner input")
    (source / ".devcontainer/.env").write_text("SECRET")
    (source / ".env").write_text("SECRET")
    assert set(copy_tree(source, target)) == {
        ".devcontainer/devcontainer.json", ".devcontainer/system-packages.txt", ".devcontainer/package.deb",
    }


@pytest.mark.skipif(
    sys.platform != "darwin" or not os.environ.get("TCODE_TEST_DESKTOP_CONTAINER_IMAGE"),
    reason="requires a local desktop Docker image with dpkg",
)
def test_prepare_deb_from_project_and_run_in_real_linux_container(tmp_path, monkeypatch):
    runtime = tmp_path / "runtime"
    image = os.environ["TCODE_TEST_DESKTOP_CONTAINER_IMAGE"]
    for key, value in {
        "TCODE_WORKDIR": runtime,
        "TCODE_USER_WORKDIRS_ROOT": runtime / "workdirs",
        "TCODE_WORKSPACE_STATE_DB": tmp_path / "workspace.sqlite",
        "TCODE_DESKTOP_MANAGED": "1",
        "TCODE_DESKTOP_NATIVE_READY": "1",
        "TCODE_DESKTOP_CONTAINER_IMAGE": "missing-runtime",
        "TCODE_DESKTOP_CONTAINER_PROFILES": f'{{"system":"{image}"}}',
    }.items():
        monkeypatch.setenv(key, str(value))
    owner = dict(tenant_id="tenant", user_id="alice", workspace_id="test")
    workdirs.create_user_workdir(str(runtime), "test", tenant_id="tenant", user_id="alice")
    workspace = workdirs.resolve_user_workdir_path(str(runtime), "test", tenant_id="tenant", user_id="alice")
    project = workspace / "project"
    (project / ".devcontainer").mkdir(parents=True)
    (project / ".devcontainer/devcontainer.json").write_text(f'{{ "image": "{image}", }}')
    (project / ".devcontainer/system-packages.txt").write_text("# offline fixtures\nsystem.deb\n")
    (project / ".devcontainer/system.deb").write_bytes(deb_fixture())
    (project / ".devcontainer/broken.deb").write_bytes(deb_fixture("Depends: tcode-missing-dependency\n"))
    ctx = ToolContext("test-linux", "message", "build", None, extra={**owner, "workdir": str(workspace)})

    async def run():
        tool = EnvironmentPrepareTool()
        args = {"ecosystem": "linux", "project": "project",
                "devcontainer_file": "project/.devcontainer/devcontainer.json"}
        failed = await tool.execute({**args, "system_packages": [".devcontainer/broken.deb"]}, ctx)
        assert failed.error and "dependency" in failed.error, failed
        args["system_packages_file"] = ".devcontainer/system-packages.txt"
        full_path_args = {**args, "system_packages_file": "project/.devcontainer/system-packages.txt"}
        created, reused = await asyncio.gather(tool.execute(args, ctx), tool.execute(full_path_args, ctx))
        assert not created.error and not reused.error, (created.error, reused.error)
        assert {created.metadata["reused"], reused.metadata["reused"]} == {False, True}
        environment = created.metadata["environment"]
        try:
            assert environment == reused.metadata["environment"]
            assert created.metadata["runtime"] == "system"
            with pytest.raises(ValueError, match="不属于"):
                await container_environment(tmp_path, environment)
            executed = await ExecTool().execute({
                "command": "tcode-system-fixture > output.txt",
                "backend": "linux", "environment": environment,
            }, ctx)
            assert not executed.error, executed.output or executed.error
            [artifact] = executed.metadata["artifacts"]
            assert (workspace / artifact).read_text() == "system dependency ready\n"
        finally:
            result = await MacOSNativeRuntime().cleanup_workspace(**owner, purge_data=True)
            assert result["runtime_data_purged"]
        reference = _reference(workspace, environment)
        assert subprocess.run(["docker", "--host", "unix:///var/run/docker.sock", "image", "inspect",
                               reference], capture_output=True).returncode != 0
        with pytest.raises(ValueError, match="未准备"):
            await container_environment(workspace, environment)

    asyncio.run(run())
