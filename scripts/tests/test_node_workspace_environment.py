import asyncio
import io
import json
import os
import sys
import tarfile

import pytest

from tcode_agent.runtime.sandbox.desktop_container import desktop_image_id
from tcode_agent.runtime.sandbox.node_environment import _integrity, node_packages, npm_artifacts
from tcode_agent.server import workdirs
from tcode_agent.tools.base import ToolContext
from tcode_agent.tools.builtin.environment_prepare import EnvironmentPrepareTool
from tcode_agent.tools.builtin.exec import ExecTool


def fixture_package() -> tuple[bytes, bytes, bytes]:
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as tar:
        entries = {
            "package/package.json": json.dumps({
                "name": "fixture", "version": "1.0.0", "main": "index.js",
                "scripts": {"install": "exit 7"},
            }),
            "package/index.js": "module.exports = 42;",
        }
        for path, value in entries.items():
            data = value.encode()
            item = tarfile.TarInfo(path)
            item.size = len(data)
            tar.addfile(item, io.BytesIO(data))
    project = {
        "name": "project", "version": "1.0.0", "dependencies": {"fixture": "1.0.0"},
        "engines": {"node": "20"},
    }
    tarball = archive.getvalue()
    lock = {
        "lockfileVersion": 3, "name": "project", "version": "1.0.0",
        "packages": {
            "": project,
            "node_modules/fixture": {
                "version": "1.0.0", "integrity": _integrity(tarball), "hasInstallScript": True,
                "resolved": "https://registry.npmjs.org/fixture/-/fixture-1.0.0.tgz",
            },
        },
    }
    return json.dumps(project).encode(), json.dumps(lock).encode(), tarball


def test_npm_lock_rejects_other_origins_and_missing_integrity():
    _, lock, _ = fixture_package()
    assert len(npm_artifacts(lock)) == 1
    altered = json.loads(lock)
    package = altered["packages"]["node_modules/fixture"]
    package["resolved"] = "https://127.0.0.1/fixture.tgz"
    with pytest.raises(ValueError, match="包源"):
        npm_artifacts(json.dumps(altered).encode())
    package["resolved"] = "https://registry.npmjs.org/fixture.tgz"
    package["integrity"] = "sha1-example"
    with pytest.raises(ValueError, match="SHA-512"):
        npm_artifacts(json.dumps(altered).encode())


@pytest.mark.skipif(
    sys.platform != "darwin" or not os.environ.get("TCODE_TEST_DESKTOP_CONTAINER_IMAGE"),
    reason="requires a configured macOS desktop Docker image with npm",
)
def test_prepare_reuse_and_run_in_linux_desktop_container(tmp_path, monkeypatch):
    runtime = tmp_path / "runtime"
    for key, value in {
        "TCODE_WORKDIR": runtime,
        "TCODE_USER_WORKDIRS_ROOT": runtime / "workdirs",
        "TCODE_WORKSPACE_STATE_DB": tmp_path / "workspace.sqlite",
        "TCODE_DESKTOP_MANAGED": "1",
        "TCODE_DESKTOP_NATIVE_READY": "1",
        "TCODE_DESKTOP_CONTAINER_IMAGE": "missing-default-runtime",
        "TCODE_DESKTOP_CONTAINER_PROFILES": json.dumps({"node-20": os.environ["TCODE_TEST_DESKTOP_CONTAINER_IMAGE"]}),
    }.items():
        monkeypatch.setenv(key, str(value))
    owner = dict(tenant_id="tenant", user_id="alice", workspace_id="test")
    workdirs.create_user_workdir(str(runtime), "test", tenant_id="tenant", user_id="alice")
    workspace = workdirs.resolve_user_workdir_path(str(runtime), "test", tenant_id="tenant", user_id="alice")
    project = workspace / "project"
    project.mkdir()
    package, lock, tarball = fixture_package()
    (project / "package.json").write_bytes(package)
    (project / "package-lock.json").write_bytes(lock)
    (workspace / "fixture.tgz").write_bytes(tarball)
    (workspace / "bad.tgz").write_bytes(b"incorrect")
    ctx = ToolContext("test-session", "message", "build", None, extra={**owner, "workdir": str(workspace)})
    tool = EnvironmentPrepareTool()

    async def run():
        args = {"ecosystem": "node", "project": "project"}
        unknown = await tool.execute({**args, "runtime": "arbitrary/registry:latest"}, ctx)
        assert "工具链未配置" in unknown.error
        denied = await tool.execute(args, ctx)
        assert "未获授权" in denied.error
        rejected = await tool.execute({**args, "archives": ["bad.tgz"]}, ctx)
        assert "与锁文件不匹配" in rejected.error
        args["archives"] = ["fixture.tgz"]
        created, reused = await asyncio.gather(tool.execute(args, ctx), tool.execute(args, ctx))
        assert not created.error and not reused.error, (created.error, reused.error)
        assert {created.metadata["reused"], reused.metadata["reused"]} == {False, True}
        assert created.metadata["environment"] == reused.metadata["environment"]
        environment = created.metadata["environment"]
        assert created.metadata["runtime"] == "node-20"
        with pytest.raises(ValueError, match="不属于当前工作区"):
            node_packages(tmp_path, environment, await desktop_image_id("node-20"))
        code = """
const fs = require('fs');
try {
  fs.writeFileSync('node_modules/unexpected', 'blocked');
  throw new Error('prepared package directory is writable');
} catch (error) {
  if (error.code !== 'EROFS') throw error;
}
fs.writeFileSync('result.txt', String(require('fixture')));
"""
        invocation = {
            "argv": ["node", "-e", code], "environment": environment,
            "backend": "linux", "workdir": "/workspace/project",
        }
        wrong_runtime = await ExecTool().execute({**invocation, "runtime": "default"}, ctx)
        assert wrong_runtime.error and "工具链不匹配" in wrong_runtime.error
        result = await ExecTool().execute(invocation, ctx)
        assert not result.error, result.error or result.output
        [artifact] = result.metadata["artifacts"]
        assert (workspace / artifact).read_text() == "42"
        (project / "package.json").write_bytes(package + b"\n")
        stale = await ExecTool().execute(invocation, ctx)
        assert stale.error and "依赖文件已变化" in stale.error

    asyncio.run(run())
