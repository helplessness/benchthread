"""Descriptor-bound reads and replacements inside an authorized run directory."""
from contextlib import contextmanager
import hashlib
import os
import secrets
import stat
from pathlib import Path

from ..runtime.sandbox.workspace_snapshot import _parent_fd


@contextmanager
def _parent(root: Path, path: Path, *, create=False):
    if not root.is_absolute() or not path.is_relative_to(root):
        raise ValueError("File is outside this run")
    base = os.open(root.anchor, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        with _parent_fd(base, root.relative_to(root.anchor).as_posix() + "/_") as (fd, _):
            with _parent_fd(fd, path.relative_to(root).as_posix(), create=create) as location:
                yield location
    finally:
        os.close(base)


@contextmanager
def read_run_file(root, path):
    with _parent(root, path) as (directory, name):
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("Expected a regular run file with one owner")
            yield stream


def run_file_digest(root, path):
    with read_run_file(root, path) as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


@contextmanager
def replace_run_file(root, path):
    """Publish only complete writes. Do not follow links in any path component."""
    with _parent(root, path, create=True) as (directory, name):
        temporary = ".local-" + secrets.token_hex(16)
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "wb") as stream:
                yield stream
            os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
        except BaseException:
            try:
                os.unlink(temporary, dir_fd=directory)
            except FileNotFoundError:
                pass
            raise


def write_run_json(root, path, payload):
    import json
    data = json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n"
    with replace_run_file(root, path) as out:
        out.write(data.encode("utf-8"))
