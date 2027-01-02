"""Cross-process locking and crash-safe publication for local stores."""
from contextlib import contextmanager
import ctypes
import errno
import json
import os
from pathlib import Path
import sys
import tempfile
import uuid

from .file_lock import lock_state_file as lock_file, unlock_file


@contextmanager
def file_transaction(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(str(path) + ".lock", "a", encoding="utf-8") as lock:
        lock_file(lock)
        try:
            yield
        finally:
            unlock_file(lock)


@contextmanager
def publish_directory(staged: Path, destination: Path, *, replace=False):
    """Hold the prior tree until its caller has committed the registration file.

    Caller owns the install lock. Both paths must be on the same filesystem.
    """
    backup = staged.with_name("previous")
    # Windows rename already refuses existing destinations.
    move = os.rename if sys.platform == "win32" else rename_exclusive
    if replace:
        move(destination, backup)
    try:
        move(staged, destination)
        try:
            yield
        except BaseException:
            move(destination, staged)
            raise
    except BaseException:
        if replace:
            move(backup, destination)
        raise


@contextmanager
def atomic_output(path, *, binary=False, mode=None):
    """Stream a replacement beside its destination and publish after a successful write."""
    path = Path(path)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        options = {} if binary else {"encoding": "utf-8"}
        with os.fdopen(descriptor, "wb" if binary else "w", **options) as stream:
            if mode is not None:
                os.chmod(temporary, mode)
            yield stream
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def atomic_write_json(path, data, *, trailing_newline=False, sort_keys=False):
    with atomic_output(path) as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2, sort_keys=sort_keys)
        if trailing_newline:
            stream.write("\n")


def atomic_write_text(path, text, *, mode=None):
    with atomic_output(path, mode=mode) as stream:
        stream.write(text)


def apply_reviewed_file(path, matches, replacement=None, *, dir_fd=None):
    """Verify the displaced version and keep it if another save wins publication."""
    if not matches(path):
        raise ValueError("文件已变化，保留原文件")
    staged = Path(path).with_name(".tcode-recover-" + uuid.uuid4().hex)
    entry = {"dir_fd": dir_fd} if dir_fd is not None else {}
    transfer = {"src_dir_fd": dir_fd, "dst_dir_fd": dir_fd} if dir_fd is not None else {}
    os.close(os.open(staged, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, **entry))
    try:
        os.replace(path, staged, **transfer)
    except OSError:
        os.unlink(staged, **entry)
        raise
    try:
        accepted = matches(staged)
        if accepted and replacement is not None:
            os.link(replacement, path, **transfer)
            # A writer may still hold the displaced file open.
            accepted = matches(staged)
    except (OSError, ValueError):
        accepted = False
    if accepted:
        os.unlink(staged, **entry)
        return
    try:
        os.link(staged, path, follow_symlinks=False, **transfer)
    except OSError as exc:
        raise ValueError(f"原位置未再覆盖；已保留发生冲突的版本，请从 {staged.name} 找回") from exc
    os.unlink(staged, **entry)
    raise ValueError("文件已变化，已保留原文件")


def rename_exclusive(source, destination, *, src_dir_fd=None, dst_dir_fd=None):
    """Move one entry atomically, failing if the destination already exists."""
    if src_dir_fd is not None and src_dir_fd == dst_dir_fd:
        # Darwin accepts exact-name and case-only renames despite RENAME_EXCL.
        try:
            os.stat(destination, dir_fd=dst_dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), destination)

    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        rename = getattr(libc, "renameatx_np", None)
        cwd, flags = -2, 4  # AT_FDCWD, RENAME_EXCL
    elif sys.platform == "linux":
        rename = getattr(libc, "renameat2", None)
        cwd, flags = -100, 1  # AT_FDCWD, RENAME_NOREPLACE
    else:
        rename = None
    if rename is None:
        raise OSError(errno.ENOTSUP, os.strerror(errno.ENOTSUP), destination)
    if rename(
        cwd if src_dir_fd is None else src_dir_fd, os.fsencode(source),
        cwd if dst_dir_fd is None else dst_dir_fd, os.fsencode(destination), flags,
    ):
        code = ctypes.get_errno()
        if code in {errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP}:
            code = errno.ENOTSUP
        raise OSError(code, os.strerror(code), destination)
