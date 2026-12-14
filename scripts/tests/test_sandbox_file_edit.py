import base64
import json
import os
import stat
import subprocess
import sys

import pytest

from tcode_agent.tools.sandbox_file_io import _WORKER


BLOCK_SIZE = 256 * 1024


def _edit(root, name, old, new, *, worker=_WORKER):
    request = {"operation": "edit", "path": "/workspace/" + name, "oldString": old, "newString": new}
    result = subprocess.run(
        [sys.executable, "-I", "-c", worker],
        env={"TALL_WORKSPACE": str(root), "TCODE_FILE_IO_REQUEST": base64.b64encode(json.dumps(request).encode()).decode()},
        capture_output=True, text=True, check=True, timeout=15,
    )
    assert not list(root.rglob(".tcode-edit-*"))
    return json.loads(result.stdout)


@pytest.mark.parametrize(("contents", "old", "new", "expected"), [
    (b"x" * (BLOCK_SIZE - 1) + "你好".encode() + b"tail", "你好", "替换",
     b"x" * (BLOCK_SIZE - 1) + "替换".encode() + b"tail"),
    (b"x" * (BLOCK_SIZE - 1) + b"\r\nmatch\rtail\r", "\nmatch\n", "\r\nnew\r",
     b"x" * (BLOCK_SIZE - 1) + b"\r\nnew\rtail\n"),
    (b"ababa", "aba", "", b"ba"),
])
def test_sandbox_edit_keeps_matching_and_newline_semantics(tmp_path, contents, old, new, expected):
    target = tmp_path / "sample.txt"
    target.write_bytes(contents)
    target.chmod(0o751)
    assert _edit(tmp_path, target.name, old, new) == {"output": "File edited successfully"}
    assert target.read_bytes() == expected
    assert stat.S_IMODE(target.stat().st_mode) == 0o751


@pytest.mark.parametrize(("contents", "old", "error"), [
    (b"match" + b"x" * BLOCK_SIZE + b"match", "match", "oldString appears multiple times"),
    (b"x" * BLOCK_SIZE, "match", "oldString not found"),
    (b"matchmatch" + b"x" * BLOCK_SIZE + b"\xff", "match", f"byte offset {BLOCK_SIZE + 10}"),
    (b"x" * (BLOCK_SIZE - 1) + b"\xe4\xb8", "x", f"byte offset {BLOCK_SIZE - 1}"),
])
def test_sandbox_edit_leaves_original_on_invalid_input(tmp_path, contents, old, error):
    target = tmp_path / "sample.txt"
    target.write_bytes(contents)
    assert error in _edit(tmp_path, target.name, old, "changed")["error"]
    assert target.read_bytes() == contents


def test_failed_sandbox_edit_replace_leaves_original(tmp_path):
    target = tmp_path / "sample.txt"
    target.write_bytes(b"old")
    worker = _WORKER.replace("request = json.loads", """
def reject_replace(*args):
    raise OSError("fixture replace failed")
os.replace = reject_replace
request = json.loads""", 1)
    assert _edit(tmp_path, target.name, "old", "new", worker=worker) == {"error": "fixture replace failed"}
    assert target.read_bytes() == b"old"


def test_sandbox_edit_preserves_a_concurrent_save(tmp_path):
    target = tmp_path / "sample.txt"
    target.write_bytes(b"old")
    worker = _WORKER.replace("request = json.loads", """
real_fsync = os.fsync
def save_while_staging(fd):
    (Path(os.environ['TALL_WORKSPACE']) / 'sample.txt').write_bytes(b'editor save')
    real_fsync(fd)
os.fsync = save_while_staging
request = json.loads""", 1)
    assert _edit(tmp_path, target.name, "old", "new", worker=worker) == {"error": "file changed during edit"}
    assert target.read_bytes() == b"editor save"


def test_sandbox_edit_preserves_hardlinks_and_rolls_back_failed_write(tmp_path):
    target = tmp_path / "sample.txt"
    target.write_bytes(b"old file")
    link = tmp_path / "linked.txt"
    os.link(target, link)
    worker = _WORKER.replace("request = json.loads", """
real_write = os.write
position = 0
def interrupt_write(fd, chunk):
    global position
    position += 1
    if position == 1:
        return real_write(fd, chunk[:2])
    if position == 2:
        raise OSError("fixture interrupted write")
    return real_write(fd, chunk)
os.write = interrupt_write
request = json.loads""", 1)
    assert _edit(tmp_path, target.name, "old file", "new content", worker=worker) == {"error": "fixture interrupted write"}
    assert target.read_bytes() == link.read_bytes() == b"old file"
    assert _edit(tmp_path, target.name, "old file", "short") == {"output": "File edited successfully"}
    assert target.read_bytes() == link.read_bytes() == b"short"


def test_unrecoverable_sandbox_edit_failure_keeps_preimage_and_exits_unsuccessfully(tmp_path):
    target = tmp_path / "sample.txt"
    target.write_bytes(b"original file")
    os.link(target, tmp_path / "linked.txt")
    worker = _WORKER.replace("request = json.loads", """
def fail_write(*args):
    raise OSError('fixture persistent write failure')
os.write = fail_write
request = json.loads""", 1)
    with pytest.raises(subprocess.CalledProcessError) as failure:
        _edit(tmp_path, target.name, "original", "changed", worker=worker)
    [backup] = tmp_path.glob(".tcode-recover-*")
    assert backup.read_bytes() == b"original file"
    assert backup.name in failure.value.stderr
    assert not list(tmp_path.glob(".tcode-edit-*"))


@pytest.mark.skipif(os.geteuid() == 0, reason="requires ordinary filesystem permissions")
def test_sandbox_edit_respects_file_write_permissions(tmp_path):
    folder = tmp_path / "protected-folder"
    folder.mkdir()
    target = folder / "sample.txt"
    target.write_bytes(b"old file")
    target.chmod(0o444)
    assert "Permission denied" in _edit(tmp_path, str(target.relative_to(tmp_path)), "old", "new")["error"]
    assert target.read_bytes() == b"old file"

    target.chmod(0o644)
    folder.chmod(0o555)
    try:
        assert _edit(tmp_path, str(target.relative_to(tmp_path)), "old", "new") == {"output": "File edited successfully"}
        assert target.read_bytes() == b"new file"
    finally:
        folder.chmod(0o755)
