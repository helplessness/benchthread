import asyncio
from pathlib import Path
import sys
import zipfile

import pytest

from tcode_agent.runtime.sandbox.macos_native import probe
from tcode_agent.runtime.sandbox.python_environment import environment_packages
from tcode_agent.server import workdirs
from tcode_agent.tools.base import ToolContext
from tcode_agent.tools.builtin.environment_prepare import EnvironmentPrepareTool
from tcode_agent.tools.builtin.exec import ExecTool
from tcode_agent.tools.registry import ToolRegistry


def make_wheel(path: Path):
    metadata = "tcode_environment_fixture-1.0.0.dist-info"
    files = {
        "tcode_environment_fixture.py": "VALUE = 42\n",
        metadata + "/METADATA": "Metadata-Version: 2.1\nName: tcode-environment-fixture\nVersion: 1.0.0\n",
        metadata + "/WHEEL": "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    record = metadata + "/RECORD"
    with zipfile.ZipFile(path, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)
        archive.writestr(record, "".join(name + ",,\n" for name in (*files, record)))


@pytest.mark.skipif(sys.platform != "darwin", reason="requires native Seatbelt")
def test_prepare_reuse_and_run_in_real_macos_sandbox(tmp_path, monkeypatch):
    assert probe()
    runtime = tmp_path / "runtime"
    for key, value in {
        "TCODE_WORKDIR": runtime,
        "TCODE_USER_WORKDIRS_ROOT": runtime / "workdirs",
        "TCODE_WORKSPACE_STATE_DB": tmp_path / "workspace.sqlite",
        "TCODE_DESKTOP_MANAGED": "1",
        "TCODE_DESKTOP_NATIVE_READY": "1",
    }.items():
        monkeypatch.setenv(key, str(value))
    owner = dict(tenant_id="tenant", user_id="alice", workspace_id="test")
    workdirs.create_user_workdir(str(runtime), "test", tenant_id="tenant", user_id="alice")
    workspace = workdirs.resolve_user_workdir_path(str(runtime), "test", tenant_id="tenant", user_id="alice")
    wheel = "tcode_environment_fixture-1.0.0-py3-none-any.whl"
    make_wheel(workspace / wheel)
    (workspace / "requirements.txt").write_text("# from a project\ntcode-environment-fixture==1.0.0\n")
    ctx = ToolContext("test-session", "message", "build", None, extra={**owner, "workdir": str(workspace)})
    tool = ToolRegistry.get("environment_prepare")
    assert isinstance(tool, EnvironmentPrepareTool)

    async def run():
        denied = await tool.execute({"requirements_file": "requirements.txt"}, ctx)
        assert "未获授权" in denied.error
        args = {"requirements_file": "requirements.txt", "wheels": [wheel]}
        created, reused = await asyncio.gather(tool.execute(args, ctx), tool.execute(args, ctx))
        assert not created.error and not reused.error, (created.error, reused.error)
        assert {created.metadata["reused"], reused.metadata["reused"]} == {False, True}
        assert created.metadata["environment"] == reused.metadata["environment"]
        environment = created.metadata["environment"]
        packages = environment_packages(workspace, environment)
        with pytest.raises(ValueError):
            environment_packages(tmp_path, environment)
        code = """import os
from pathlib import Path
from tcode_environment_fixture import VALUE
try:
    Path(os.environ["PYTHONPATH"], "unexpected").write_text("blocked")
except PermissionError:
    Path("result.txt").write_text(str(VALUE))
else:
    raise AssertionError("prepared package directory is writable")
"""
        result = await ExecTool().execute({
            "argv": [sys.executable, "-c", code],
            "environment": environment,
        }, ctx)
        assert not result.error, result.error or result.output
        assert not (packages / "unexpected").exists()
        [artifact] = result.metadata["artifacts"]
        assert (workspace / artifact).read_text() == "42"

    asyncio.run(run())
