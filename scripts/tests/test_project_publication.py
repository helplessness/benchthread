import hashlib
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from contextlib import closing
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from tcode_agent.runtime.sandbox.macos_native import _publish_changes, copy_tree, publish_file
from tcode_agent.runtime.sandbox.project_network_exec import _publish_checkout
from tcode_agent.server import project_roots, workdirs


def test_publish_artifact_download_buffer(tmp_path):
    payload = bytearray(b"fixture")
    publish_file(tmp_path, "imports/fixture.txt", payload)
    assert (tmp_path / "imports" / "fixture.txt").read_bytes() == payload
    with pytest.raises(ValueError, match="保留原文件"):
        publish_file(tmp_path, "imports/fixture.txt", bytearray(b"replacement"))
    assert (tmp_path / "imports" / "fixture.txt").read_bytes() == payload


def test_publish_file_verifies_previous_stream_and_preserves_mode(tmp_path, monkeypatch):
    from io import BytesIO

    from tcode_agent.runtime.sandbox import macos_native

    monkeypatch.setattr(macos_native, "FILE_COPY_CHUNK", 3)
    destination = tmp_path / "output"
    previous = b"original bytes"
    destination.write_bytes(previous)
    destination.chmod(0o751)
    fd = os.open(tmp_path, os.O_DIRECTORY)
    try:
        with pytest.raises(ValueError, match="保留原文件"):
            publish_file(fd, destination.name, BytesIO(b"replacement"), expected="wrong")
        assert destination.read_bytes() == previous
        publish_file(fd, destination.name, BytesIO(b"replacement"), expected=hashlib.sha256(previous).hexdigest())
    finally:
        os.close(fd)
    assert destination.read_bytes() == b"replacement"
    assert destination.stat().st_mode & 0o777 == 0o751
    assert list(tmp_path.iterdir()) == [destination]


@pytest.mark.parametrize("editor_save", ["replace", "in-place", "chmod"])
def test_publish_file_preserves_editor_save_after_staging(tmp_path, editor_save):
    from io import BytesIO

    destination = tmp_path / "report.txt"
    destination.write_bytes(b"original")
    destination.chmod(0o600)

    def save_during_publication():
        if editor_save == "replace":
            temporary = tmp_path / "editor.tmp"
            temporary.write_bytes(b"external")
            temporary.replace(destination)
        elif editor_save == "in-place":
            destination.write_bytes(b"external")
        else:
            destination.chmod(0o640)

    with pytest.raises(ValueError, match="保留原文件"):
        publish_file(tmp_path, destination.name, BytesIO(b"agent"),
                     expected=hashlib.sha256(b"original").hexdigest(), before_publish=save_during_publication)
    assert destination.read_bytes() == (b"original" if editor_save == "chmod" else b"external")
    if editor_save == "chmod":
        assert destination.stat().st_mode & 0o777 == 0o640
    assert list(tmp_path.iterdir()) == [destination]


def test_publish_file_checks_the_displaced_file_after_rename(tmp_path, monkeypatch):
    destination = tmp_path / "report.txt"
    destination.write_bytes(b"original")
    before = destination.stat()
    replace = os.replace

    def save_before_rename(source, target, **kwargs):
        if source == destination.name:
            destination.write_bytes(b"external")
            os.utime(destination, ns=(before.st_atime_ns, before.st_mtime_ns))
        return replace(source, target, **kwargs)

    monkeypatch.setattr(os, "replace", save_before_rename)
    with pytest.raises(ValueError, match="保留原文件"):
        publish_file(tmp_path, destination.name, b"agent", expected=hashlib.sha256(b"original").hexdigest())
    assert destination.read_bytes() == b"external"
    assert list(tmp_path.iterdir()) == [destination]


@pytest.mark.parametrize("save", ["recreate", "open-inode"])
def test_publish_file_retains_conflicting_bytes_during_install(tmp_path, monkeypatch, save):
    destination = tmp_path / "report.txt"
    destination.write_bytes(b"original")
    link = os.link

    with destination.open("r+b", buffering=0) as editor:
        def save_during_install(source, target, **kwargs):
            if not str(source).startswith(".native-") or target != destination.name:
                return link(source, target, **kwargs)
            if save == "recreate":
                destination.write_bytes(b"external")
                return link(source, target, **kwargs)
            link(source, target, **kwargs)
            editor.write(b"external")

        monkeypatch.setattr(os, "link", save_during_install)
        with pytest.raises(ValueError, match="原位置未再覆盖"):
            publish_file(tmp_path, destination.name, b"agent", expected=hashlib.sha256(b"original").hexdigest())

    [recovered] = tmp_path.glob(".tcode-recover-*")
    if save == "recreate":
        assert destination.read_bytes() == b"external"
        assert recovered.read_bytes() == b"original"
    else:
        assert destination.read_bytes() == b"agent"
        assert recovered.read_bytes() == b"external"
    assert not list(tmp_path.glob(".native-*"))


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

    def publish(name, stream, expected, **checks):
        return publish_file(project, name, stream, expected=expected, **checks)

    with pytest.raises(ValueError, match="已写回 1 项"):
        _publish_changes(export, before, after, publish, receipt, "")
    assert receipt == {"artifacts":["first"], "unpublished_artifacts":["conflict","last"]}
    assert [(project / n).read_bytes() for n in before] == [b"new",b"external",b"old"]


def test_streamed_writeback_reports_verified_bytes_and_digests(tmp_path, monkeypatch):
    from tcode_agent.runtime.sandbox import macos_native

    export, workspace = tmp_path / "export", tmp_path / "workspace"
    export.mkdir()
    workspace.mkdir()
    contents = {"report.txt": b"longer than one block", "empty.txt": b""}
    for name, data in contents.items():
        (export / name).write_bytes(data)
    after = {name: hashlib.sha256(data).hexdigest() for name, data in contents.items()}
    receipt = {}

    def publish(name, stream, expected, **checks):
        assert not stream.closed
        return publish_file(workspace, name, stream, expected=expected, **checks)

    with monkeypatch.context() as guarded:
        guarded.setattr(macos_native, "FILE_COPY_CHUNK", 3)
        guarded.setattr(Path, "read_bytes", lambda *_: pytest.fail("writeback buffered a complete file"))
        _publish_changes(export, {}, after, publish, receipt, "results/")
    assert receipt["artifacts"] == ["results/report.txt", "results/empty.txt"]
    assert receipt["published_outputs"] == [
        {"path": "results/" + name, "sha256": after[name], "size": len(data)} for name, data in contents.items()
    ]
    for name, data in contents.items():
        assert (workspace / "results" / name).read_bytes() == data


@pytest.mark.parametrize("alteration", ["bytes", "symlink"])
def test_streamed_writeback_refuses_changed_export_before_replacing_destination(tmp_path, alteration):
    export, workspace = tmp_path / "export", tmp_path / "workspace"
    export.mkdir()
    workspace.mkdir()
    destination = workspace / "report.txt"
    destination.write_bytes(b"previous")
    fixture = export / destination.name
    if alteration == "symlink":
        outside = tmp_path / "outside"
        outside.write_bytes(b"reviewed")
        fixture.symlink_to(outside)
    else:
        fixture.write_bytes(b"modified")
    before = {fixture.name: hashlib.sha256(b"previous").hexdigest()}
    after = {fixture.name: hashlib.sha256(b"reviewed").hexdigest()}
    receipt = {}

    def publish(name, stream, expected, **checks):
        return publish_file(workspace, name, stream, expected=expected, **checks)

    with pytest.raises(ValueError, match="未写回 1 项"):
        _publish_changes(export, before, after, publish, receipt, "")
    assert destination.read_bytes() == b"previous"
    assert list(workspace.iterdir()) == [destination]
    assert receipt == {"artifacts": [], "unpublished_artifacts": [destination.name]}


def test_selected_snapshot_copies_only_exact_requested_entries(tmp_path, monkeypatch):
    source, target = tmp_path / "source", tmp_path / "target"
    nested = source / "subdirectory"
    nested.mkdir(parents=True)
    target.mkdir()
    (nested / "Café.txt").write_bytes(b"selected")
    (nested / "noise.txt").write_bytes(b"unrelated")
    (source / ".env").write_bytes(b"hidden")
    (tmp_path / "outside").write_bytes(b"outside")
    selected = "subdirectory/Café.txt"
    candidates = {
        selected, "subdirectory/missing.txt", "subdirectory", "subdirectory/CAFE\u0301.txt",
        "SUBDIRECTORY/noise.txt", ".env", "../outside", str(tmp_path / "outside"),
    }
    with monkeypatch.context() as tracked:
        if sys.platform == "darwin":
            tracked.setattr(os, "listdir", lambda *_: pytest.fail("selected snapshot enumerated a directory"))
        hashes = copy_tree(source, target, relative_paths=candidates)
    assert hashes == {selected: hashlib.sha256(b"selected").hexdigest()}
    assert list((target / "subdirectory").iterdir()) == [target / selected]


@pytest.mark.parametrize("kind", ["link", "directory-link", "hard-link", "fifo"])
def test_selected_snapshot_refuses_links_and_special_files(tmp_path, kind):
    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    target.mkdir()
    path = source / "selected"
    relative = "selected"
    if kind == "link":
        path.symlink_to(tmp_path / "missing")
    elif kind == "directory-link":
        path.symlink_to(tmp_path, target_is_directory=True)
        relative = "selected/file"
    elif kind == "hard-link":
        original = source / "linked"
        original.write_bytes(b"original")
        os.link(original, path)
    else:
        os.mkfifo(path)
    with pytest.raises(ValueError, match="符号链接、硬链接或特殊文件"):
        copy_tree(source, target, relative_paths={relative})
    assert not list(target.iterdir())


def test_selected_snapshot_still_applies_copy_limits(tmp_path, monkeypatch):
    from tcode_agent.runtime.sandbox import macos_native

    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    target.mkdir()
    for name in ("a", "b"):
        (source / name).write_bytes(b"data")
    monkeypatch.setattr(macos_native, "MAX_BYTES", 7)
    with pytest.raises(ValueError, match="超过 2000 个文件或 64 MiB"):
        copy_tree(source, target, relative_paths={"a", "b"})
    assert sorted(path.name for path in target.iterdir()) == ["a"]


@pytest.mark.parametrize("selective", [False, True])
def test_snapshot_overflow_during_copy_leaves_original_destination(tmp_path, monkeypatch, selective):
    from tcode_agent.runtime.sandbox import macos_native

    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    target.mkdir()
    fixture, destination = source / "report.txt", target / "report.txt"
    fixture.write_bytes(b"file")
    destination.write_bytes(b"previous")
    original = macos_native._copy_and_hash

    def grow_then_copy(incoming, outgoing, limit):
        fixture.write_bytes(b"file grew during copy")
        return original(incoming, outgoing, limit)

    monkeypatch.setattr(macos_native, "MAX_BYTES", 8)
    monkeypatch.setattr(macos_native, "FILE_COPY_CHUNK", 3)
    monkeypatch.setattr(macos_native, "_copy_and_hash", grow_then_copy)
    with pytest.raises(ValueError, match="本地执行输入超过 64 MiB"):
        copy_tree(source, target, relative_paths={fixture.name} if selective else None)
    assert destination.read_bytes() == b"previous"
    assert list(target.iterdir()) == [destination]


def test_selected_snapshot_reuses_identical_destination_only(tmp_path):
    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    target.mkdir()
    fixture, destination = source / "report.txt", target / "report.txt"
    fixture.write_bytes(b"notes")
    destination.write_bytes(b"notes")

    assert copy_tree(source, target, relative_paths={fixture.name}) == {
        fixture.name: hashlib.sha256(b"notes").hexdigest(),
    }
    destination.write_bytes(b"editor saved new content")
    with pytest.raises(ValueError, match="保留原文件"):
        copy_tree(source, target, relative_paths={fixture.name})
    assert destination.read_bytes() == b"editor saved new content"
    assert list(target.iterdir()) == [destination]


@pytest.mark.skipif(sys.platform != "darwin", reason="requires macOS descriptor metadata")
def test_selected_snapshot_enumerates_once_if_descriptor_metadata_is_unavailable(tmp_path, monkeypatch):
    import errno
    import fcntl

    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    target.mkdir()
    for name in ("a", "b", "unrelated"):
        (source / name).write_bytes(b"fixture")
    calls = []
    listdir = os.listdir

    def unsupported(*_args):
        raise OSError(errno.ENOTSUP, "fixture descriptor metadata unavailable")

    def count_listing(*args):
        calls.append(1)
        return listdir(*args)

    monkeypatch.setattr(fcntl, "fcntl", unsupported)
    monkeypatch.setattr(os, "listdir", count_listing)
    assert set(copy_tree(source, target, relative_paths={"a", "b", "absent"})) == {"a", "b"}
    assert len(calls) == 1


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin checkout publication")
@pytest.mark.parametrize("change", [None, "cancel", "conflict", "revoked", "parent-replaced"])
def test_checkout_publication(tmp_path, monkeypatch, change):
    runtime = str(tmp_path / "runtime")
    monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1")
    monkeypatch.setenv("TCODE_WORKSPACE_STATE_DB", str(tmp_path / "state.sqlite"))
    monkeypatch.setenv("TCODE_USER_WORKDIRS_ROOT", str(tmp_path / "workdirs"))
    owner = workdirs.WorkspaceContext("tenant", "owner", "checkout")
    payload = tmp_path / "payload"
    (payload / ".git").mkdir(parents=True)
    (payload / ".git/HEAD").write_text("example")
    with tempfile.TemporaryDirectory(dir=os.getenv("TCODE_TEST_SECOND_VOLUME") or tmp_path) as dest:
        directory = Path(dest).resolve()
        info = directory.stat()
        if os.getenv("TCODE_TEST_SECOND_VOLUME"):
            assert payload.stat().st_dev != info.st_dev
        selection = SimpleNamespace(path=str(directory), identity=[str(info.st_dev), str(info.st_ino)], access="rw")
        project_roots.create_project(runtime, owner, "仓库导入测试", [selection])
        grant = project_roots.find_root(runtime, owner, "primary")
        parent = directory / "projects"
        displaced = directory / "old-projects"
        if change in {"conflict", "parent-replaced"}:
            parent.mkdir()
        if change == "conflict":
            (parent / "repo").mkdir()
            (parent / "repo/existing.txt").write_text("keep this checkout")

        def before_publish():
            if change == "cancel":
                raise ValueError("cancel")
            if change == "revoked":
                with closing(sqlite3.connect(workdirs.workspace_state_db_path(runtime))) as other, other:
                    other.execute("UPDATE desktop_roots SET access='ro' WHERE root_id='primary'")
            if change == "parent-replaced":
                parent.rename(displaced)
                parent.mkdir()

        arguments = (payload, runtime, owner, grant, "projects/repo", before_publish)
        if change is None:
            _publish_checkout(*arguments)
            assert (parent / "repo/.git/HEAD").read_text() == "example"
            assert parent.stat().st_mode & 0o777 == 0o700
        elif change == "cancel":
            with pytest.raises(ValueError, match="cancel"):
                _publish_checkout(*arguments)
            assert not list(directory.iterdir())
        elif change == "conflict":
            with pytest.raises(FileExistsError):
                _publish_checkout(*arguments)
            assert (parent / "repo/existing.txt").read_text() == "keep this checkout"
            assert not (parent / "repo/.git").exists()
        elif change == "revoked":
            with pytest.raises(HTTPException) as rejected:
                _publish_checkout(*arguments)
            assert rejected.value.status_code == 409
            assert project_roots.find_root(runtime, owner, "primary")["access"] == "ro"
            assert not list(directory.iterdir())
        else:
            with pytest.raises(ValueError, match="写回位置已变更"):
                _publish_checkout(*arguments)
            assert not list(parent.iterdir())
            assert not list(displaced.iterdir())
        assert not list(directory.rglob(".tcode-clone-*"))
        assert not list(tmp_path.glob(".tcode-clone-*"))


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
